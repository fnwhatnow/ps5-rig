# PS5 Control Rig

Physical automation rig for testing a jailbroken PS5. A PC drives the console's USB HID
input through a Wi-Fi → UART → HID bridge, watches the screen with a MacBook camera, and
scripts everything as one-shot commands or as jobs with visual expect-checks. Built for
the ElNino / webkit-autoloader jailbreak test campaign; usable for any PS5 UI automation.

## Signal flow

Input path (PC → PS5):

```
rig.py / rig_service.py / ps5_page_monitor.py
        │  HTTP  POST http://<esp32>/command   line=<wire line>
        ▼
ESP32 Wi-Fi bridge            firmware/esp32_bridge
        │  UART2 @ 115200 8N1
        │  ESP32 GPIO16 (RX2) ← RP2040 GP0 (TX)
        │  ESP32 GPIO17 (TX2) → RP2040 GP1 (RX)
        ▼
RP2040 Zero                   firmware/rp2040_hid
        │  USB HID keyboard + mouse
        ▼
PS5 (USB port)
```

Camera path (screen → PC):

```
MacBook camera ── mac_agent.py ── POST /agents/mac/frame ──▶ rig_service.py (lab VM :8765)
                                                                  │  GET /camera/latest.jpg
                                                                  ▼
                                                        screen-state templates (rig-config.json)
```

The controller service also receives a heartbeat from the ESP32 every 5 s, so bridge and
RP2040 health are visible in `/status` without polling.

## Components

| File | Role |
|---|---|
| `rig.py` | Host-side CLI: one-shot HID commands, scenario runs with visual checks, camera snapshots, template cropping |
| `rig_service.py` | Controller service (runs on the lab VM): HTTP API, job runner with visual expect-checks, camera frame store, screen-state classifier, monitor endpoints |
| `ps5_page_monitor.py` | Autonomous page monitor: watches the lab browser heartbeat + camera state, recovers lost pages over HID |
| `dashboard.html` | Web dashboard served at `/` |
| `mac-setup.html` | Step-by-step MacBook camera-agent setup page (`/setup/mac`) |
| `mac_agent.py` | Camera agent for the MacBook: captures frames, pushes JPEGs to the controller |
| `firmware/esp32_bridge/` | ESP32 sketch: HTTP server + UART bridge + controller heartbeat |
| `firmware/rp2040_hid/` | RP2040 Zero sketch: UART command parser → USB HID keyboard/mouse |
| `rig-config.json` | Runtime config: transport URL, camera source, evidence dir, screen-state templates |
| `example-scenario.json` | Example scenario for `rig.py run` |

## Wire protocol (ESP32 ⇄ RP2040 over UART)

Both ends run 115200 8N1. Commands are newline-terminated lines, max 64 chars, no CR/LF.

| Line | Meaning | RP2040 reply |
|---|---|---|
| `PING` | link health probe | `PONG,1,<usb_mounted>,<hid_ready>` |
| `K,<key>,<hold_ms>` | press key, hold 20–2000 ms, release | `OK` |
| `M,<dx>,<dy>` | relative mouse move, each axis −127..127 | `OK` |
| `C,<LEFT\|RIGHT\|MIDDLE>,<hold_ms>` | mouse click, hold 20–2000 ms | `OK` |
| `R` | release all keys/buttons | `OK` |

Keys: `ENTER`, `ESC`, `TAB`, `SPACE`, `BACKSPACE`, `UP`, `DOWN`, `LEFT`, `RIGHT`, or a
single ASCII alphanumeric character. Anything else gets `ERR ...`; the ESP32 maps `OK` →
HTTP 200, `ERR` → 502, and no reply within 3.5 s → 504.

Tool-level aliases: `confirm` / `continue` send `K,ENTER,100`; `back` sends
`K,BACKSPACE,100`.

## ESP32 bridge HTTP API (port 80)

- `POST /command` — form field `line=<wire line>`; forwarded over UART; response body
  echoes the RP2040 reply.
- `GET /health` — PINGs the RP2040 and returns
  `{"bridge":"online","rp2040":"responding","protocol":1,"usb_mounted":true,"hid_ready":true}`;
  503 on UART timeout, 502 on an unexpected reply.
- Heartbeat — every 5 s POSTs the health JSON plus `ip` and `rssi` to
  `CONTROLLER_URL/agents/esp/heartbeat` (skipped when `CONTROLLER_URL` is empty).
- Wi-Fi — STA credentials from `config.h`; if not connected within 20 s the board falls
  back to access-point mode, SSID `PS5-Rig`.
- USB serial (115200) — bench diagnostics only, accepts `PING`.

## Controller service (`rig_service.py`)

Runs on the lab VM (systemd unit `ps5-rig-controller.service`):

```
python rig_service.py --config rig-config.json --host 0.0.0.0 --port 8765
```

| Method | Route | Purpose |
|---|---|---|
| GET | `/` | dashboard |
| GET | `/setup/mac` | Mac camera-agent setup page |
| GET | `/download/mac_agent.py` | camera-agent script |
| GET | `/health`, `/status`, `/status/summary` | service, bridge, and camera health |
| GET | `/states` | configured screen states |
| GET | `/link` | live bridge link probe |
| GET | `/camera/latest.jpg` | newest camera frame (503 when offline/stale) |
| GET | `/screen` | current observation: state + per-template scores |
| GET | `/monitor`, `/monitor/crash?session=&suite=&wait_s=` | page-monitor status / crash watch |
| POST | `/monitor/recover` | force a recovery attempt |
| POST | `/agents/mac/frame` | ingest a JPEG frame from the Mac agent (≤2 MB, JPEG magic) |
| POST | `/agents/esp/heartbeat` | ingest the ESP32 heartbeat |
| POST | `/jobs` | submit a job (`{"steps": [...]}`, 1–100 steps) → 202 |
| GET | `/jobs/<id>`, `/jobs/<id>/events` | job status / SSE event stream |

### Jobs

Each step runs observe → (optional action) → settle/wait → observe → expect:

```json
{
  "steps": [
    {
      "name": "confirm autoloader prompt",
      "action": { "type": "confirm" },
      "repeat": 1,
      "settle_s": 0.8,
      "timeout_s": 5,
      "require_state": "guide",
      "expect": { "state": "runner" }
    }
  ]
}
```

- `action` — same vocabulary as the CLI: `key` (`key`, `hold_ms`), `move` (`dx`, `dy`),
  `click` (`button`, `hold_ms`), `confirm`, `continue`, `back`, `release`. Omit the field
  for observe-only steps.
- `expect` — exactly one condition: `state` (named template), `sequence` (ordered list of
  states, matched progressively), or `changed_fraction` (0..1, screen-change ratio versus
  the before-frame).
- `require_state` — optional gate checked before the action runs.
- `repeat` 1–30, `settle_s` 0–30, `timeout_s` 0–300.
- Evidence per step: `NN-before.jpg` / `NN-after.jpg` plus `status.json` under
  `evidence_dir/<job_id>` (default `captures/jobs/<id>`).
- SSE events: `snapshot`, `started`, `step_started`, `command_sent`, `screen_state`,
  `sequence_progress`, `step_passed`, and terminal `succeeded` / `failed`.

### Screen states (`rig-config.json`)

```json
{
  "transport": { "type": "esp32", "url": "http://192.168.40.16" },
  "camera_source": "push",
  "evidence_dir": "captures/jobs",
  "states": {
    "runner": { "template": "templates/runner.jpg", "threshold": 0.85, "roi": [0, 0, 640, 360] }
  }
}
```

- `template` — image path relative to the config file; `threshold` 0–1 (default 0.85);
  optional `roi` `[x, y, w, h]` crop.
- Matching scores every state with `cv2.matchTemplate` (TM_CCOEFF_NORMED); the first state
  at or above its threshold wins, otherwise the observation is `unknown`.
- `camera_source: "push"` consumes frames pushed by the Mac agent. Alternatively use a cv2
  device index (e.g. `"0"`) or a stream URL containing `/snapshot.jpg`.

## CLI (`rig.py`)

```
# one-shot commands, sent straight to the ESP32 bridge
python rig.py command --bridge http://192.168.40.16 key ENTER 100
python rig.py command --bridge http://192.168.40.16 move 12 0
python rig.py command --bridge http://192.168.40.16 click LEFT 100
python rig.py command --bridge http://192.168.40.16 confirm
python rig.py command --bridge http://192.168.40.16 back
python rig.py command --bridge http://192.168.40.16 release

# scripted scenario with visual verification + evidence
python rig.py run example-scenario.json --bridge http://192.168.40.16 --source 0 --output captures

# camera helpers
python rig.py snapshot --source http://192.168.100.20:8765/camera/latest.jpg --output shot.jpg
python rig.py crop shot.jpg template.jpg 100 200 300 80
```

Scenario steps carry an `action` (same vocabulary), optional `repeat` / `settle_s`, and one
visual check:

- `{"type": "change", "roi": [...], "pixel_delta": 25, "min_changed_fraction": 0.02, "timeout_s": 5}` —
  the screen actually changed;
- `{"type": "template", "path": "templates/x.jpg", "min_score": 0.85}` — template present;
- `{"type": "template_cycle", "path": "...", "min_score": 0.85}` — template absent, then appears.

`--source` accepts any cv2-readable source: a camera index, a file path, or a
`/snapshot.jpg` URL. `--keep-going` continues after a failed check. Results land in
`--output` as per-step evidence plus `results.json`.

## Page monitor (`ps5_page_monitor.py`)

Watches the lab browser's `sequence_heartbeat` entries (over SSH to the lab VM, or a local
`lab-events.jsonl` via `--events`), classifies the camera screen against templates, and
drives HID recovery (back/confirm sequences) when the expected page is lost. Writes
evidence to `captures/monitor`.

```
python ps5_page_monitor.py --controller http://192.168.100.20:8765 --bridge http://192.168.40.16 \
  --lab-ssh researcher@192.168.100.20 --ssh-key ~/.ssh/ps5-lab-agent_ed25519
```

Tunables: `--interval` (poll seconds, default 10), `--stale-after` (45),
`--pending-timeout` (30), `--recovery-cooldown` (30), `--ps5-source` (network for PS5
discovery). Note the built-in default `--bridge` is `http://192.168.40.21`; always pass the
bridge URL from `rig-config.json` explicitly.

## Mac camera agent (`mac_agent.py`)

Runs on the MacBook aimed at the PS5 screen. Pushes JPEG frames to the controller:

```
python mac_agent.py --controller http://192.168.100.20:8765 --camera 0 --interval 1.0 --width 1280 --height 720
```

Setup instructions live at `/setup/mac` on the controller; the script itself is served at
`/download/mac_agent.py`.

## Firmware: build and flash

### ESP32 bridge (`firmware/esp32_bridge`)

1. Arduino IDE with an ESP32 board package (WiFi / WebServer / HTTPClient ship with it).
2. Copy `config.example.h` → `config.h` and fill in `WIFI_SSID`, `WIFI_PASSWORD`,
   `CONTROLLER_URL` (e.g. `http://192.168.100.20:8765`), and `AP_PASSWORD`. An empty SSID
   makes the board start the `PS5-Rig` access point instead of joining a network.
3. **`config.h` holds Wi-Fi secrets — it is git-ignored and must never be committed.**
   The compiled image bakes the credentials in, so build artifacts (`firmware/**/build/`)
   are git-ignored too; the live load stays on the device.
4. Flash, then wire: ESP32 GPIO16 ← RP2040 GP0 (TX), ESP32 GPIO17 → RP2040 GP1 (RX),
   common GND.

### RP2040 Zero (`firmware/rp2040_hid`)

1. Arduino IDE with the Earle Philhower **Arduino-Pico** core (USB stack: Pico SDK) plus
   the Keyboard and Mouse libraries.
2. Flash to the RP2040 Zero; connect GP0/GP1 to the ESP32 as above; USB-C to the PS5.
3. Bench check: `GET http://<esp32>/health` should report `"rp2040": "responding"`,
   `"usb_mounted": true`, `"hid_ready": true`.

## Security notes

- Everything is LAN-only with **no authentication** — keep the rig, the ESP32, and the
  controller on an isolated lab network/VLAN.
- The ESP32's LAN IP/URL is fine to publish; Wi-Fi credentials (`config.h`) are not.