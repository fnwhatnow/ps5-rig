#include <Arduino.h>
#include <Keyboard.h>
#include <Mouse.h>
#include <USB.h>

// Earle Philhower Arduino-Pico core, USB Stack: Pico SDK.
// Protocol: PING | K,<key>,<hold_ms> | M,<dx>,<dy> | C,<LEFT|RIGHT|MIDDLE>,<hold_ms> | R
// PONG,<protocol_version>,<usb_mounted>,<hid_ready>
String input;
String usbInput;

String pingReply() {
  return String("PONG,1,") + (tud_mounted() ? "1" : "0") + "," + (tud_hid_ready() ? "1" : "0");
}

int keyCode(const String &name) {
  if (name.length() == 1) {
    char c = name[0];
    if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return c + (c >= 'A' && c <= 'Z' ? 32 : 0);
  }
  if (name == "ENTER") return KEY_RETURN;
  if (name == "ESC") return KEY_ESC;
  if (name == "TAB") return KEY_TAB;
  if (name == "SPACE") return ' ';
  if (name == "BACKSPACE") return KEY_BACKSPACE;
  if (name == "UP") return KEY_UP_ARROW;
  if (name == "DOWN") return KEY_DOWN_ARROW;
  if (name == "LEFT") return KEY_LEFT_ARROW;
  if (name == "RIGHT") return KEY_RIGHT_ARROW;
  return -1;
}

bool parseInt(const String &value, int low, int high, int &out) {
  if (!value.length() || value == "-") return false;
  for (unsigned i = 0; i < value.length(); ++i) {
    if (!isDigit(value[i]) && !(i == 0 && value[i] == '-')) return false;
  }
  long n = value.toInt();
  if (n < low || n > high) return false;
  out = static_cast<int>(n);
  return true;
}

void execute(const String &line) {
  if (line == "PING") { Serial1.println(pingReply()); return; }
  if (line == "R") { Keyboard.releaseAll(); Mouse.release(MOUSE_LEFT); Mouse.release(MOUSE_RIGHT); Mouse.release(MOUSE_MIDDLE); Serial1.println("OK"); return; }
  int a = line.indexOf(',');
  int b = line.indexOf(',', a + 1);
  if (a != 1) { Serial1.println("ERR format"); return; }
  String op = line.substring(0, a);
  String first = line.substring(a + 1, b < 0 ? line.length() : b);
  String second = b < 0 ? "" : line.substring(b + 1);
  int value;
  if (op == "K" && b > a && keyCode(first) >= 0 && parseInt(second, 20, 2000, value)) {
    Keyboard.press(keyCode(first)); delay(value); Keyboard.releaseAll(); Serial1.println("OK"); return;
  }
  int dx;
  if (op == "M" && b > a && parseInt(first, -127, 127, dx) && parseInt(second, -127, 127, value)) {
    Mouse.move(dx, value); Serial1.println("OK"); return;
  }
  int button = first == "LEFT" ? MOUSE_LEFT : first == "RIGHT" ? MOUSE_RIGHT : first == "MIDDLE" ? MOUSE_MIDDLE : 0;
  if (op == "C" && b > a && button && parseInt(second, 20, 2000, value)) {
    Mouse.press(button); delay(value); Mouse.release(button); Serial1.println("OK"); return;
  }
  Serial1.println("ERR invalid command");
}

void setup() {
  Serial.begin(115200);
  Serial1.setTX(0);
  Serial1.setRX(1);
  Serial1.begin(115200);
  Keyboard.begin();
  Mouse.begin();
  Keyboard.releaseAll();
  Mouse.release(MOUSE_LEFT);
  Mouse.release(MOUSE_RIGHT);
  Mouse.release(MOUSE_MIDDLE);
}

void loop() {
  // USB serial is a bench-only diagnostic while the RP2040 is plugged into a PC.
  // It accepts PING only; HID actions arrive over UART from the ESP32.
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      usbInput.trim();
      if (usbInput == "PING") Serial.println(pingReply());
      usbInput = "";
    } else if (c != '\r' && usbInput.length() < 16) usbInput += c;
    else if (usbInput.length() >= 16) usbInput = "";
  }
  while (Serial1.available()) {
    char c = Serial1.read();
    if (c == '\n') { input.trim(); execute(input); input = ""; }
    else if (c != '\r' && input.length() < 64) input += c;
    else if (input.length() >= 64) { input = ""; Serial1.println("ERR too long"); }
  }
}

