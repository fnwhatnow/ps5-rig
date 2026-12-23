# ps5-rig

PS5 control-rig tooling: ESP32 (Wi-Fi) → UART → RP2040 Zero → USB HID bridge.

- `rig.py` — host-side CLI: key presses, back/confirm, relative moves, clicks; visual servoing helpers.
- `rig_service.py` — bridge service (`--host/--port`): accepts `{"type":"key"|"back"|"confirm"|"move"|"click"|"release"}` commands, serves camera frames at `/camera/latest.jpg`, job evidence capture.
- `ps5_page_monitor.py` — page-state monitor for the rig.
- `rig-config.json` — rig configuration.

Transport target: ESP32 at `http://192.168.40.16` (LAN IP, no secrets).