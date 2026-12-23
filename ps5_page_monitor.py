"""Watch the PS5 lab browser runner and recover a lost page through USB HID.

The lab server's browser heartbeat is the primary liveness signal. Camera
templates constrain recovery to the known PS5 browser and guide screens.
"""

import argparse
import ipaddress
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import cv2
import numpy as np

from rig import send


ROOT = Path(__file__).resolve().parent
DEFAULT_EVIDENCE = ROOT / "captures" / "monitor"
TEMPLATE_NAMES = ("runner", "guide", "certificate", "memory_error")


def utc_now():
    return datetime.now(timezone.utc)


def stamp():
    return utc_now().isoformat()


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def local_event_lines(path):
    """Read recent JSONL records backwards without loading the entire log."""
    with path.open("rb") as log:
        log.seek(0, os.SEEK_END)
        remaining = log.tell()
        partial = b""
        while remaining:
            size = min(65536, remaining)
            remaining -= size
            log.seek(remaining)
            lines = (log.read(size) + partial).split(b"\n")
            partial = lines.pop(0)
            for line in reversed(lines):
                if line:
                    yield line.decode("utf-8")
        if partial:
            yield partial.decode("utf-8")


def latest_heartbeat(ssh_key, host, source, events_path=None):
    if events_path is not None:
        lines = local_event_lines(events_path)
    else:
        remote = "tac /opt/ps5-guide-lab/lab-events.jsonl | grep -m 1 sequence_heartbeat"
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-i", str(ssh_key), host, remote],
            capture_output=True, text=True, timeout=9, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = reversed(result.stdout.splitlines())
    for line in lines:
        try:
            event = json.loads(line)
            body = json.loads(event["body"])
            if body.get("type") != "sequence_heartbeat":
                continue
            event_source = event.get("source")
            if "/" in source:
                if ipaddress.ip_address(event_source) not in ipaddress.ip_network(source, strict=False):
                    continue
            elif event_source != source:
                continue
            when = datetime.fromisoformat(event["time"])
            return {"at": when.isoformat(), "age_s": max(0, (utc_now() - when).total_seconds()),
                    "session": body.get("session"), "suite": body.get("suite"), "source": event_source}
        except (KeyError, ValueError, TypeError):
            continue
    return None


def camera_frame(controller_url):
    with urllib.request.urlopen(controller_url.rstrip("/") + "/camera/latest.jpg", timeout=5) as response:
        data = response.read()
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError("camera returned invalid JPEG")
    return image


def screen_scores(image, templates):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    scores = {}
    for name, template in templates.items():
        # The MacBook is fixed, but allow for slight framing shifts.
        x, y, width, height = template["search"]
        region = gray[y:y + height, x:x + width]
        scores[name] = float(cv2.matchTemplate(region, template["image"], cv2.TM_CCOEFF_NORMED).max())
    return scores


def screen_state(image, templates):
    scores = screen_scores(image, templates)
    name = max(scores, key=scores.get)
    return (name if scores[name] >= templates[name]["threshold"] else "unknown"), scores


def load_templates(directory):
    specs = {
        "runner": ((250, 240, 650, 170), 0.72),
        "guide": ((220, 200, 730, 170), 0.72),
        "certificate": ((370, 210, 730, 120), 0.69),
        # The live PS5 camera consistently scores the visible "There is not
        # enough free system memory" dialog around 0.67-0.69.  The prior 0.75
        # threshold mislabeled it as unknown while ordinary runner frames stay
        # around 0.37-0.40 for this template.
        "memory_error": ((350, 330, 650, 250), 0.64),
    }
    templates = {}
    for name in TEMPLATE_NAMES:
        image = cv2.imread(str(directory / f"{name}.png"), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise RuntimeError(f"missing monitor template: {name}.png")
        search, threshold = specs[name]
        if image.shape[1] > search[2] or image.shape[0] > search[3]:
            raise RuntimeError(f"monitor template too large: {name}")
        templates[name] = {"image": image, "search": search, "threshold": threshold}
    return templates


def hid_key(bridge_url, key):
    reply = send(bridge_url, f"K,{key},100")
    if reply != "OK":
        raise RuntimeError(f"ESP32 rejected {key}: {reply}")


def recover(args, templates, status, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    before = camera_frame(args.controller)
    cv2.imwrite(str(evidence / "before.jpg"), before)
    state, scores = screen_state(before, templates)
    actions = []
    status.update({"state": "recovering", "screen": state, "scores": scores, "recovery_started_at": stamp()})
    save_json(args.status, status)

    # Enter once on an unknown screen to acknowledge a browser error. Subsequent
    # keys are only sent after recognizing the runner, guide menu, or certificate.
    unknown_acknowledged = False
    prior_session = (status.get("heartbeat") or {}).get("session")
    for _ in range(5):
        if state == "runner":
            key = "ESC"  # Verified to close the browser to the User's Guide menu.
        elif state in {"guide", "certificate", "memory_error"}:
            key = "ENTER"
        elif state == "unknown" and not unknown_acknowledged:
            key = "ENTER"
            unknown_acknowledged = True
        else:
            break
        hid_key(args.bridge, key)
        actions.append({"at": stamp(), "screen": state, "key": key})
        time.sleep(1.5)
        frame = camera_frame(args.controller)
        cv2.imwrite(str(evidence / f"after-{len(actions)}.jpg"), frame)
        state, scores = screen_state(frame, templates)
        if key == "ENTER":
            # A new heartbeat alone is insufficient: the runner can reconnect
            # briefly while an OOM dialog is still visible or immediately
            # reappears. Require a new session plus three consecutive clear
            # camera samples before declaring recovery.
            deadline = time.monotonic() + 25
            candidate_session = None
            clear_samples = 0
            while time.monotonic() < deadline:
                heartbeat = latest_heartbeat(args.ssh_key, args.lab_ssh, args.ps5_source, args.events)
                confirm_frame = camera_frame(args.controller)
                state, scores = screen_state(confirm_frame, templates)
                cv2.imwrite(str(evidence / f"confirm-{len(actions)}-{clear_samples}.jpg"), confirm_frame)
                memory_error_visible = scores.get("memory_error", 0.0) >= templates["memory_error"]["threshold"]
                new_session = (heartbeat and heartbeat["age_s"] < 15 and
                               heartbeat["session"] != prior_session)
                if new_session and not memory_error_visible:
                    if candidate_session == heartbeat["session"]:
                        clear_samples += 1
                    else:
                        candidate_session = heartbeat["session"]
                        clear_samples = 1
                else:
                    candidate_session = None
                    clear_samples = 0
                if clear_samples >= 3:
                    status.update({"screen": state, "scores": scores, "actions": actions,
                                   "last_recovery_at": stamp(), "last_evidence": str(evidence),
                                   "heartbeat": heartbeat,
                                   "recovery_confirmation": {
                                       "new_session": heartbeat["session"],
                                       "clear_camera_samples": clear_samples,
                                       "memory_error_score": scores.get("memory_error"),
                                   }})
                    save_json(args.status, status)
                    return True
                time.sleep(2)
        if state == "runner" and actions[-1]["screen"] != "runner":
            break
    status.update({"screen": state, "scores": scores, "actions": actions,
                   "last_recovery_at": stamp(), "last_evidence": str(evidence)})
    save_json(args.status, status)
    return state == "runner"


def run(args):
    args.evidence.mkdir(parents=True, exist_ok=True)
    lock_file = (args.evidence / "monitor.lock").open("a+b")
    lock_file.seek(0)
    if not lock_file.read(1):
        lock_file.write(b"0")
        lock_file.flush()
    lock_file.seek(0)
    try:
        if os.name == "nt":
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise RuntimeError("PS5 page monitor is already running") from exc
    args.status = args.evidence / "status.json"
    templates = load_templates(args.evidence / "templates")
    previous = read_json(args.status, {})
    status = {"state": "starting", "armed": bool(previous.get("armed")),
              "recoveries": previous.get("recoveries", 0), "started_at": stamp()}
    for key in ("last_recovery_at", "last_evidence"):
        if key in previous:
            status[key] = previous[key]
    if "last_incident" in previous:
        status["last_incident"] = previous["last_incident"]
    save_json(args.status, status)
    armed = bool(previous.get("armed"))
    pending_session = None
    pending_since = 0.0
    cooldown_until = 0.0
    while True:
        try:
            heartbeat = latest_heartbeat(args.ssh_key, args.lab_ssh, args.ps5_source, args.events)
            try:
                image = camera_frame(args.controller)
                screen, scores = screen_state(image, templates)
                camera_error = None
            except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
                screen, scores, camera_error = "unavailable", {}, str(exc)
            status.update({"checked_at": stamp(), "heartbeat": heartbeat, "screen": screen,
                           "scores": {key: round(value, 3) for key, value in scores.items()},
                           "armed": armed, "error": None, "camera_error": camera_error})
            control = read_json(args.evidence / "control.json", {"auto_recover": True})
            auto_recover = control.get("auto_recover", True)
            status["auto_recover"] = auto_recover
            status["recovery_required"] = False
            current = time.monotonic()
            if pending_session and current - pending_since > args.pending_timeout:
                pending_session = None
            if camera_error:
                status["state"] = "camera_unavailable"
            elif pending_session and heartbeat and heartbeat["session"] != pending_session:
                pending_session = None
                armed = True
                cooldown_until = current + args.recovery_cooldown
                status["dispatch_not_before"] = (utc_now() + timedelta(seconds=args.recovery_cooldown)).isoformat()
                status["state"] = "recovered_cooldown"
            elif pending_session:
                status["state"] = "reloaded_pending_heartbeat"
            elif current < cooldown_until:
                status["state"] = "recovered_cooldown"
            elif armed and screen == "memory_error" and heartbeat:
                status["state"] = "crash_detected"
                status["recovery_required"] = not auto_recover
            elif heartbeat and heartbeat["age_s"] < args.stale_after:
                armed = True
                status["state"] = "healthy" if screen == "runner" else "healthy_camera_unrecognized"
            elif not armed:
                status["state"] = "waiting_for_runner"
            elif not heartbeat:
                status["state"] = "telemetry_unavailable"
            elif heartbeat["age_s"] < args.stale_after:
                status["state"] = "camera_state_unexpected"
            else:
                status["state"] = "heartbeat_stale" if auto_recover else "recovery_needed"
                status["recovery_required"] = not auto_recover
            incident_kind = ("memory_error" if status["state"] == "crash_detected" else
                             "heartbeat_stale" if status["state"] in {"heartbeat_stale", "recovery_needed"} else None)
            if incident_kind and heartbeat:
                prior = status.get("last_incident") or {}
                identity = (heartbeat["session"], heartbeat.get("suite"), incident_kind)
                if (prior.get("session"), prior.get("suite"), prior.get("kind")) != identity:
                    incident = {"at": stamp(), "kind": incident_kind, "session": heartbeat["session"],
                                "suite": heartbeat.get("suite"), "heartbeat_age_s": heartbeat["age_s"],
                                "screen": screen}
                    status["last_incident"] = incident
                    with (args.evidence / "incidents.jsonl").open("a", encoding="utf-8") as log:
                        log.write(json.dumps(incident) + "\n")
            request_path = args.evidence / "recover-request.json"
            should_recover = (auto_recover and status["state"] in {"heartbeat_stale", "crash_detected"}) or (
                not auto_recover and request_path.exists() and
                status["state"] in {"recovery_needed", "crash_detected"})
            if should_recover:
                request = read_json(request_path, {}) if not auto_recover else None
                if request is not None:
                    request_path.unlink(missing_ok=True)
                    if not heartbeat or request.get("session") != heartbeat["session"]:
                        status["recovery_request_error"] = "session changed before recovery request"
                        status["armed"] = armed
                        save_json(args.status, status)
                        time.sleep(args.interval)
                        continue
                    status["recovery_request"] = request
                save_json(args.status, status)
                folder = args.evidence / utc_now().strftime("%Y%m%d-%H%M%S")
                restored = recover(args, templates, status, folder)
                status["recoveries"] += 1
                status["state"] = "reloaded_pending_heartbeat" if restored else "recovery_failed"
                status["recovery_required"] = False
                pending_session = heartbeat["session"] if restored else None
                pending_since = time.monotonic() if restored else 0.0
            status["armed"] = armed
            save_json(args.status, status)
        except Exception as exc:
            status.update({"state": "monitor_error", "checked_at": stamp(), "error": str(exc)})
            save_json(args.status, status)
        time.sleep(args.interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", default="http://192.168.100.20:8765")
    parser.add_argument("--bridge", default="http://192.168.40.21")
    parser.add_argument("--lab-ssh", default="researcher@192.168.100.20")
    parser.add_argument("--ssh-key", type=Path, default=Path.home() / ".ssh" / "ps5-lab-agent_ed25519")
    parser.add_argument("--events", type=Path, help="local lab-events.jsonl on the test server")
    parser.add_argument("--ps5-source", default="192.168.250.0/24")
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--interval", type=float, default=10)
    parser.add_argument("--stale-after", type=float, default=45)
    parser.add_argument("--pending-timeout", type=float, default=30)
    parser.add_argument("--recovery-cooldown", type=float, default=30)
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()


