"""Asynchronous JSON API and screen-state classifier for the PS5 rig."""

import argparse
import copy
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import cv2

from rig import changed_fraction, command_line, frame, open_capture, send, template_score


def now():
    return datetime.now(timezone.utc).isoformat()


def load_config(path):
    location = Path(path).resolve()
    raw = json.loads(location.read_text(encoding="utf-8"))
    for name in ("transport", "camera_source", "states"):
        if name not in raw:
            raise ValueError(f"config missing {name}")
    transport = raw["transport"]
    if transport.get("type") != "esp32" or not transport.get("url"):
        raise ValueError("transport must be an esp32 URL")
    raw["evidence_dir"] = str((location.parent / raw.get("evidence_dir", "captures/jobs")).resolve())
    for name, spec in raw["states"].items():
        if not name or not isinstance(spec, dict) or "template" not in spec:
            raise ValueError(f"invalid state {name!r}")
        spec["template"] = str((location.parent / spec["template"]).resolve())
        if not 0 < float(spec.get("threshold", 0.85)) <= 1:
            raise ValueError(f"invalid threshold for {name}")
    return raw


class RigService:
    def __init__(self, config):
        self.config = config
        self.templates = {}
        for name, spec in config["states"].items():
            image = cv2.imread(spec["template"])
            if image is None:
                raise ValueError(f"missing template for {name}: {spec['template']}")
            if image.std() < 5:
                raise ValueError(f"template for {name} has too little detail")
            self.templates[name] = image
        self.jobs = {}
        self.lock = threading.Lock()
        self.camera_lock = threading.Lock()
        source = config["camera_source"]
        self.camera = None if source == "push" or (source.startswith(("http://", "https://")) and "/snapshot.jpg" in source) else open_capture(source)
        self.latest_frame = None
        self.latest_jpeg = None
        self.last_frame_at = 0.0
        self.last_frame_wall = None
        self.esp_lock = threading.Lock()
        self.esp_heartbeat = None
        self.esp_last_at = 0.0
        self.work = queue.Queue()
        self.worker = threading.Thread(target=self._worker, daemon=True)
        self.worker.start()

    def _capture(self):
        with self.camera_lock:
            if self.config["camera_source"] == "push":
                if self.latest_frame is None or time.monotonic() - self.last_frame_at > 10:
                    raise RuntimeError("MacBook camera stream is offline or stale")
                return self.latest_frame.copy()
            if self.camera is not None:
                return frame(self.camera)
            camera = open_capture(self.config["camera_source"])
            try:
                return frame(camera)
            finally:
                camera.release()

    def close(self):
        if self.camera is not None:
            self.camera.release()

    def ingest_frame(self, data):
        if len(data) < 4 or len(data) > 2_000_000 or not data.startswith(b"\xff\xd8"):
            raise ValueError("JPEG frame must be 4..2000000 bytes")
        import numpy as np
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None or image.shape[0] > 2160 or image.shape[1] > 3840:
            raise ValueError("invalid or oversized JPEG frame")
        with self.camera_lock:
            self.latest_frame = image
            self.latest_jpeg = data
            self.last_frame_at = time.monotonic()
            self.last_frame_wall = now()

    def camera_snapshot(self):
        with self.camera_lock:
            if self.latest_jpeg is None or time.monotonic() - self.last_frame_at > 10:
                return None
            return self.latest_jpeg

    def ingest_esp_heartbeat(self, payload):
        if not isinstance(payload, dict) or payload.get("bridge") != "online":
            raise ValueError("invalid ESP32 heartbeat")
        selected = {name: payload.get(name) for name in ("bridge", "rp2040", "usb_mounted", "hid_ready", "ip", "rssi")}
        with self.esp_lock:
            self.esp_heartbeat = selected
            self.esp_last_at = time.monotonic()

    def status(self):
        with self.camera_lock:
            mac_age = round(time.monotonic() - self.last_frame_at, 1) if self.last_frame_at else None
            mac_time = self.last_frame_wall
        with self.esp_lock:
            esp_age = round(time.monotonic() - self.esp_last_at, 1) if self.esp_last_at else None
            heartbeat = copy.deepcopy(self.esp_heartbeat)
        link = self.probe_link()
        mac_ok = mac_age is not None and mac_age < 10
        esp_reachable = link.get("bridge") == "online"
        uart_ok = link.get("uart_connected", False)
        hid_ok = link.get("ready_for_input", False)
        return {
            "timestamp": now(),
            "ready": bool(mac_ok and esp_reachable and hid_ok),
            "controller": {"state": "green", "detail": "Rig API running on lab VM"},
            "macbook": {"state": "green" if mac_ok else "red", "last_frame_age_s": mac_age, "last_frame_at": mac_time},
            "esp32": {"state": "green" if esp_reachable else "red", "last_checkin_age_s": esp_age,
                      "reported": heartbeat, "reachable": esp_reachable, "url": self.config["transport"]["url"]},
            "rp2040": {"state": "green" if uart_ok else "red", "reply": link.get("rp2040")},
            "usb_hid": {"state": "green" if hid_ok else "red", "usb_mounted": link.get("usb_mounted", False),
                        "hid_ready": link.get("hid_ready", False)},
        }

    def observe(self, image=None, save_to=None):
        image = self._capture() if image is None else image
        candidates = []
        for name, spec in self.config["states"].items():
            score = template_score(image, self.templates[name], spec.get("roi"))
            candidates.append({"state": name, "score": round(score, 4), "threshold": float(spec.get("threshold", 0.85))})
        candidates.sort(key=lambda item: item["score"], reverse=True)
        best = next((item for item in candidates if item["score"] >= item["threshold"]), None)
        observation = {
            "state": best["state"] if best else "unknown",
            "confidence": best["score"] if best else (candidates[0]["score"] if candidates else 0.0),
            "brightness": round(float(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY).mean()), 2),
            "candidates": candidates[:3],
            "timestamp": now(),
        }
        if save_to is not None:
            save_to.parent.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(str(save_to), image):
                raise RuntimeError(f"could not save {save_to}")
            observation["image_path"] = str(save_to)
        return observation, image

    def states(self):
        return sorted(self.templates)

    def probe_link(self):
        url = self.config["transport"]["url"].rstrip("/") + "/health"
        request = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                result = json.load(exc)
            except (ValueError, OSError):
                result = {"bridge": "error", "detail": f"HTTP {exc.code}"}
        except (urllib.error.URLError, TimeoutError) as exc:
            result = {"bridge": "offline", "detail": str(exc)}
        result["uart_connected"] = result.get("rp2040") == "responding"
        result["ready_for_input"] = bool(result["uart_connected"] and result.get("usb_mounted") and result.get("hid_ready"))
        result["timestamp"] = now()
        return result

    def _send(self, line):
        transport = self.config["transport"]
        return send(transport["url"], line)

    def submit(self, steps):
        if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
            raise ValueError("steps must contain 1..100 items")
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or "expect" not in step:
                raise ValueError(f"step {index} must include an expect object")
            if "action" in step:
                command_line(step["action"])
            repeat = int(step.get("repeat", 1))
            if not 1 <= repeat <= 30:
                raise ValueError(f"step {index}: repeat must be 1..30")
            expect = step["expect"]
            if not isinstance(expect, dict) or len(expect) != 1:
                raise ValueError(f"step {index}: expect must have exactly one condition")
            condition, target = next(iter(expect.items()))
            if condition == "state" and target not in self.templates:
                raise ValueError(f"step {index}: unknown state {target}")
            if condition == "sequence" and (not isinstance(target, list) or not target or any(name not in self.templates for name in target)):
                raise ValueError(f"step {index}: sequence must list configured states")
            if condition == "changed_fraction" and not 0 <= float(target) <= 1:
                raise ValueError(f"step {index}: changed_fraction must be 0..1")
            if condition not in {"state", "sequence", "changed_fraction"}:
                raise ValueError(f"step {index}: unsupported condition {condition}")
            if "require_state" in step and step["require_state"] not in self.templates:
                raise ValueError(f"step {index}: unknown required state")
            if not 0 <= float(step.get("timeout_s", 5)) <= 300:
                raise ValueError(f"step {index}: timeout_s must be 0..300")
            if not 0 <= float(step.get("settle_s", 0.3)) <= 30:
                raise ValueError(f"step {index}: settle_s must be 0..30")
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id, "status": "queued", "created_at": now(), "updated_at": now(),
            "current_step": None, "steps_total": len(steps), "completed_steps": 0,
            "observation": None, "events": [], "error": None,
            "evidence_dir": str(Path(self.config["evidence_dir"]) / job_id),
        }
        with self.lock:
            self.jobs[job_id] = job
        self.work.put((job_id, copy.deepcopy(steps)))
        return copy.deepcopy(job)

    def get(self, job_id):
        with self.lock:
            return copy.deepcopy(self.jobs.get(job_id))

    def _update(self, job_id, event=None, **changes):
        with self.lock:
            job = self.jobs[job_id]
            job.update(changes)
            job["updated_at"] = now()
            if event:
                job["events"].append({"at": now(), **event})
            snapshot = copy.deepcopy(job)
        folder = Path(snapshot["evidence_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / "status.tmp"
        temporary.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        temporary.replace(folder / "status.json")

    def _worker(self):
        while True:
            job_id, steps = self.work.get()
            try:
                self._run(job_id, steps)
            except Exception as exc:
                self._update(job_id, {"kind": "failed", "message": str(exc)}, status="failed", error=str(exc))
            finally:
                self.work.task_done()

    def _run(self, job_id, steps):
        self._update(job_id, {"kind": "started"}, status="running")
        evidence = Path(self.config["evidence_dir"]) / job_id
        for index, step in enumerate(steps, 1):
            name = str(step.get("name", f"step-{index}"))
            self._update(job_id, {"kind": "step_started", "step": index, "name": name}, current_step=index)
            before, before_image = self.observe(save_to=evidence / f"{index:02d}-before.jpg")
            self._update(job_id, observation=before)
            if "require_state" in step and before["state"] != step["require_state"]:
                raise RuntimeError(f"{name}: required {step['require_state']}, observed {before['state']}")
            line = command_line(step["action"]) if "action" in step else None
            if line:
                for _ in range(int(step.get("repeat", 1))):
                    reply = self._send(line)
                    if reply != "OK":
                        raise RuntimeError(f"{name}: bridge replied {reply!r}")
                    if int(step.get("repeat", 1)) > 1:
                        time.sleep(0.08)
                self._update(job_id, {"kind": "command_sent", "step": index, "command": line})
            time.sleep(float(step.get("settle_s", 0.3)))
            expect = step["expect"]
            condition, target = next(iter(expect.items()))
            sequence_index = 0
            deadline = time.monotonic() + float(step.get("timeout_s", 5))
            last_state = None
            while True:
                observation, image = self.observe()
                if observation["state"] != last_state:
                    self._update(job_id, {"kind": "screen_state", "step": index, "state": observation["state"], "confidence": observation["confidence"]}, observation=observation)
                    last_state = observation["state"]
                else:
                    self._update(job_id, observation=observation)
                if condition == "state":
                    passed = observation["state"] == target
                elif condition == "sequence":
                    if observation["state"] == target[sequence_index]:
                        sequence_index += 1
                        self._update(job_id, {"kind": "sequence_progress", "step": index, "matched": target[sequence_index - 1], "position": sequence_index})
                    passed = sequence_index == len(target)
                else:
                    fraction = changed_fraction(before_image, image, step.get("roi"), int(step.get("pixel_delta", 25)))
                    observation["changed_fraction"] = round(fraction, 5)
                    passed = fraction >= float(target)
                if passed or time.monotonic() >= deadline:
                    final, _ = self.observe(image=image, save_to=evidence / f"{index:02d}-after.jpg")
                    if condition == "changed_fraction":
                        final["changed_fraction"] = observation["changed_fraction"]
                    self._update(job_id, observation=final)
                    if not passed:
                        raise RuntimeError(f"{name}: expected {expect}, observed {observation['state']}")
                    self._update(job_id, {"kind": "step_passed", "step": index, "name": name}, completed_steps=index)
                    break
                time.sleep(0.4)
        self._update(job_id, {"kind": "succeeded"}, status="succeeded", current_step=None)


def browser_crash_status(monitor_dir, session, suite, since=None):
    status = json.loads((monitor_dir / "status.json").read_text(encoding="utf-8"))
    heartbeat = status.get("heartbeat") or {}
    result = {"session": session, "suite": suite, "result": "no_crash_detected",
              "monitor_state": status.get("state"), "screen": status.get("screen"),
              "heartbeat": heartbeat, "checked_at": status.get("checked_at"), "incident": None,
              "attribution": None}
    try:
        checked = datetime.fromisoformat(status["checked_at"])
        if (datetime.now(timezone.utc) - checked).total_seconds() > 30:
            result["result"] = "monitor_unavailable"
            return result
    except (KeyError, ValueError, TypeError):
        result["result"] = "monitor_unavailable"
        return result
    incidents_path = monitor_dir / "incidents.jsonl"
    if incidents_path.exists():
        incidents = []
        for line in incidents_path.read_text(encoding="utf-8").splitlines()[-256:]:
            try:
                event = json.loads(line)
                if event.get("session") != session:
                    continue
                if since and datetime.fromisoformat(event["at"]) < since:
                    continue
                incidents.append(event)
            except json.JSONDecodeError:
                continue
        confirmed = next((event for event in reversed(incidents) if event.get("kind") == "memory_error"), None)
        incident = confirmed or (incidents[-1] if incidents else None)
        if incident:
            result["incident"] = incident
            if since:
                result["attribution"] = "session_and_time_window"
                result["result"] = "crash_detected" if incident["kind"] == "memory_error" else "possible_crash"
            else:
                result["result"] = "session_crash_unattributed"
            return result
    if heartbeat.get("session") != session:
        result["result"] = "indeterminate_session_changed"
    elif (heartbeat.get("age_s") or 0) >= 45:
        result["result"] = "possible_crash" if since else "session_crash_unattributed"
    return result


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format_string, *args):
            pass

        def respond(self, status, value):
            data = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def respond_bytes(self, status, data, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def stream_events(self, job_id, after):
            job = service.get(job_id)
            if not job:
                self.respond(404, {"error": "job not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            cursor = after
            try:
                initial = {"kind": "snapshot", "job": job}
                self.wfile.write(b"event: snapshot\ndata: " + json.dumps(initial).encode() + b"\n\n")
                self.wfile.flush()
                while True:
                    job = service.get(job_id)
                    events = job["events"]
                    while cursor < len(events):
                        event = events[cursor]
                        cursor += 1
                        self.wfile.write(f"id: {cursor}\nevent: {event['kind']}\ndata: {json.dumps(event)}\n\n".encode())
                    if cursor >= len(events) and job["status"] in {"succeeded", "failed"}:
                        self.wfile.flush()
                        return
                    self.wfile.flush()
                    time.sleep(0.3)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            try:
                if path in ("/", "/setup/mac"):
                    filename = "dashboard.html" if path == "/" else "mac-setup.html"
                    data = Path(__file__).with_name(filename).read_bytes()
                    self.respond_bytes(200, data, "text/html; charset=utf-8")
                    return
                if path == "/download/mac_agent.py":
                    data = Path(__file__).with_name("mac_agent.py").read_bytes()
                    self.respond_bytes(200, data, "text/x-python; charset=utf-8")
                    return
                if path == "/status/summary":
                    status = service.status()
                    self.respond(200, {
                        "timestamp": status["timestamp"],
                        "ready": status["ready"],
                        "controller": status["controller"],
                        "macbook": status["macbook"],
                        "esp32": {name: status["esp32"][name] for name in ("state", "last_checkin_age_s", "reachable")},
                        "rp2040": status["rp2040"],
                        "usb_hid": status["usb_hid"],
                    })
                    return
                if path == "/health":
                    self.respond(200, {"status": "service_running", "time": now()})
                elif path == "/status":
                    self.respond(200, service.status())
                elif path == "/states":
                    self.respond(200, {"states": service.states()})
                elif path == "/link":
                    self.respond(200, service.probe_link())
                elif path == "/camera/latest.jpg":
                    image = service.camera_snapshot()
                    if image is None:
                        self.respond(503, {"error": "MacBook camera stream is offline or stale"})
                    else:
                        self.respond_bytes(200, image, "image/jpeg")
                elif path == "/screen":
                    observation, _ = service.observe()
                    self.respond(200, observation)
                elif path == "/monitor":
                    status_path = Path(__file__).with_name("captures") / "monitor" / "status.json"
                    if not status_path.exists():
                        self.respond(200, {"state": "not_started"})
                    else:
                        self.respond(200, json.loads(status_path.read_text(encoding="utf-8")))
                elif path == "/monitor/crash":
                    query = parse_qs(parsed.query)
                    session = query.get("session", [""])[0]
                    suite = query.get("suite", [""])[0]
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session) or not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", suite):
                        raise ValueError("session and suite are required")
                    wait_s = float(query.get("wait_s", ["0"])[0])
                    if not 0 <= wait_s <= 60:
                        raise ValueError("wait_s must be 0..60")
                    since_raw = query.get("since", [""])[0]
                    since = datetime.fromisoformat(since_raw.replace("Z", "+00:00")) if since_raw else None
                    if since and (since.tzinfo is None or not -5 <= (datetime.now(timezone.utc) - since).total_seconds() <= 3600):
                        raise ValueError("since must be a timezone-aware time within the last hour")
                    monitor_dir = Path(__file__).with_name("captures") / "monitor"
                    deadline = time.monotonic() + wait_s
                    while True:
                        result = browser_crash_status(monitor_dir, session, suite, since)
                        if result["result"] != "no_crash_detected" or time.monotonic() >= deadline:
                            self.respond(200, result)
                            break
                        time.sleep(min(1, max(0, deadline - time.monotonic())))
                elif path.startswith("/jobs/") and path.endswith("/events"):
                    job_id = path[len("/jobs/") : -len("/events")]
                    after = int(parse_qs(parsed.query).get("after", ["0"])[0])
                    if after < 0:
                        raise ValueError("after must be nonnegative")
                    self.stream_events(job_id, after)
                elif path.startswith("/jobs/"):
                    job = service.get(path.removeprefix("/jobs/"))
                    self.respond(200, job) if job else self.respond(404, {"error": "job not found"})
                else:
                    self.respond(404, {"error": "not found"})
            except ValueError as exc:
                self.respond(400, {"error": str(exc)})
            except (RuntimeError, OSError) as exc:
                self.respond(500, {"error": str(exc)})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == "/monitor/recover":
                monitor_dir = Path(__file__).with_name("captures") / "monitor"
                try:
                    status = json.loads((monitor_dir / "status.json").read_text(encoding="utf-8"))
                    checked_at = datetime.fromisoformat(status["checked_at"])
                    if (datetime.now(timezone.utc) - checked_at).total_seconds() > 30:
                        raise ValueError("monitor status is stale")
                    if status.get("auto_recover") is not False or status.get("state") not in {"recovery_needed", "crash_detected"}:
                        raise ValueError("browser recovery is not currently needed in manual mode")
                    session = (status.get("heartbeat") or {}).get("session")
                    if not session:
                        raise ValueError("missing browser session")
                    request = {"id": str(uuid.uuid4()), "at": now(), "session": session,
                               "suite": (status.get("heartbeat") or {}).get("suite")}
                    request_path = monitor_dir / "recover-request.json"
                    with request_path.open("x", encoding="utf-8") as output:
                        json.dump(request, output)
                    self.respond(202, {"status": "recovery_requested", "request": request})
                except FileExistsError:
                    self.respond(409, {"error": "a recovery request is already pending"})
                except (ValueError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
                    self.respond(409, {"error": str(exc)})
                return
            if path == "/agents/mac/frame":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 4 <= length <= 2_000_000:
                        raise ValueError("JPEG frame must be 4..2000000 bytes")
                    service.ingest_frame(self.rfile.read(length))
                    self.respond(200, {"status": "frame_received", "time": now()})
                except ValueError as exc:
                    self.respond(400, {"error": str(exc)})
                return
            if path == "/agents/esp/heartbeat":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 2 <= length <= 4096:
                        raise ValueError("heartbeat must be 2..4096 bytes")
                    service.ingest_esp_heartbeat(json.loads(self.rfile.read(length)))
                    self.respond(200, {"status": "checkin_received", "time": now()})
                except (ValueError, json.JSONDecodeError) as exc:
                    self.respond(400, {"error": str(exc)})
                return
            if path != "/jobs":
                self.respond(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 65536:
                    raise ValueError("request body must be 1..65536 bytes")
                body = json.loads(self.rfile.read(length))
                self.respond(202, service.submit(body["steps"]))
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                self.respond(400, {"error": str(exc)})

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="rig-config.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    config = load_config(args.config)
    service = RigService(config)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    print(f"PS5 rig API listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()

