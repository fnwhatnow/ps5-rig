#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include "config.h"

WebServer server(80);
HardwareSerial pico(2);
constexpr int PICO_RX = 16; // ESP32 RX2 <- RP2040 GP0 TX
constexpr int PICO_TX = 17; // ESP32 TX2 -> RP2040 GP1 RX

void reply(int status, const String &message) {
  server.send(status, "text/plain", message + "\n");
}

bool exchange(const String &line, String &response) {
  while (pico.available()) pico.read();
  pico.println(line);
  unsigned long start = millis();
  while (millis() - start < 3500) {
    while (pico.available()) {
      char c = pico.read();
      if (c == '\n') {
        response.trim();
        return response.length() > 0;
      }
      if (response.length() < 80 && c != '\r') response += c;
    }
    delay(1);
  }
  return false;
}

void command() {
  if (!server.hasArg("line")) { reply(400, "missing line"); return; }
  String line = server.arg("line");
  if (line.length() < 1 || line.length() > 64 || line.indexOf('\n') >= 0 || line.indexOf('\r') >= 0) {
    reply(400, "invalid line"); return;
  }
  String response;
  if (!exchange(line, response)) { reply(504, "RP2040 timeout"); return; }
  if (response == "OK") { reply(200, response); return; }
  reply(502, response);
}

String healthJson(int &status) {
  String response;
  if (!exchange("PING", response)) {
    status = 503;
    return "{\"bridge\":\"online\",\"rp2040\":\"timeout\"}";
  }
  if (response.length() != 10 || !response.startsWith("PONG,1,") || response[8] != ',' ||
      (response[7] != '0' && response[7] != '1') || (response[9] != '0' && response[9] != '1')) {
    status = 502;
    return "{\"bridge\":\"online\",\"rp2040\":\"unexpected_reply\"}";
  }
  status = 200;
  return String("{\"bridge\":\"online\",\"rp2040\":\"responding\",\"protocol\":1,\"usb_mounted\":") +
                (response[7] == '1' ? "true" : "false") + ",\"hid_ready\":" +
                (response[9] == '1' ? "true" : "false") + "}";
}

void health() {
  int status = 200;
  String body = healthJson(status);
  server.send(status, "application/json", body);
}

void setup() {
  Serial.begin(115200);
  pico.begin(115200, SERIAL_8N1, PICO_RX, PICO_TX);
  if (strlen(WIFI_SSID) > 0) {
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) delay(250);
    if (WiFi.status() != WL_CONNECTED) {
      Serial.print("Rig STA failed, status: "); Serial.println(static_cast<int>(WiFi.status()));
    }
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("Rig STA IP: "); Serial.println(WiFi.localIP());
  } else {
    WiFi.mode(WIFI_AP);
    bool apStarted = WiFi.softAP("PS5-Rig", AP_PASSWORD);
    Serial.print("Rig AP started: "); Serial.println(apStarted ? "yes" : "no");
    Serial.print("Rig AP IP: "); Serial.println(WiFi.softAPIP());
  }
  server.on("/health", HTTP_GET, health);
  server.on("/command", HTTP_POST, command);
  server.begin();
}

String serialInput;
unsigned long lastHeartbeat = 0;
int lastHeartbeatStatus = -999;

void controllerHeartbeat() {
  if (!strlen(CONTROLLER_URL) || WiFi.status() != WL_CONNECTED || millis() - lastHeartbeat < 5000) return;
  lastHeartbeat = millis();
  int rpStatus = 0;
  String body = healthJson(rpStatus);
  body.remove(body.length() - 1);
  body += ",\"ip\":\"" + WiFi.localIP().toString() + "\",\"rssi\":" + String(WiFi.RSSI()) + "}";
  HTTPClient http;
  http.setTimeout(3000);
  int result = -1;
  if (http.begin(String(CONTROLLER_URL) + "/agents/esp/heartbeat")) {
    http.addHeader("Content-Type", "application/json");
    result = http.POST(body);
    http.end();
  }
  if (result != lastHeartbeatStatus) {
    Serial.print("Rig controller heartbeat HTTP: "); Serial.println(result);
    lastHeartbeatStatus = result;
  }
}

void loop() {
  server.handleClient();
  controllerHeartbeat();
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      serialInput.trim();
      if (serialInput == "PING") {
        int status;
        Serial.println(healthJson(status));
      }
      serialInput = "";
    } else if (c != '\r' && serialInput.length() < 16) serialInput += c;
    else if (serialInput.length() >= 16) serialInput = "";
  }
}

