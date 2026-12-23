"""Host-side PS5 input and visual verification CLI."""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path


def send(base_url: str, line: str) -> str:
    data = urllib.parse.urlencode({"line": line}).encode("ascii")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/command",
        data=data,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"bridge rejected {line!r}: HTTP {exc.code}: {exc.read().decode().strip()}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"bridge unavailable: {exc.reason}") from exc


def command_line(action: dict) -> str:
    kind = action["type"]
    if kind in {"confirm", "continue"}:
        return "K,ENTER,100"
    if kind == "back":
        return "K,BACKSPACE,100"
    if kind == "key":
        key = str(action["key"]).upper()
        hold = int(action.get("hold_ms", 100))
        if key not in {"ENTER", "ESC", "TAB", "SPACE", "BACKSPACE", "UP", "DOWN", "LEFT", "RIGHT"} and not (
            len(key) == 1 and key.isascii() and key.isalnum()
        ):
            raise ValueError(f"unsupported key: {key}")
        if not 20 <= hold <= 2000:
            raise ValueError("hold_ms must be 20..2000")
        return f"K,{key},{hold}"
    if kind == "move":
        dx, dy = int(action["dx"]), int(action["dy"])
        if not (-127 <= dx <= 127 and -127 <= dy <= 127):
            raise ValueError("mouse movement must be -127..127 per axis")
        return f"M,{dx},{dy}"
    if kind == "click":
        button = str(action.get("button", "LEFT")).upper()
        hold = int(action.get("hold_ms", 100))
        if button not in {"LEFT", "RIGHT", "MIDDLE"} or not 20 <= hold <= 2000:
            raise ValueError("invalid mouse click")
        return f"C,{button},{hold}"
    if kind == "release":
        return "R"
    raise ValueError(f"unsupported action type: {kind}")


def open_capture(source: str):
    import cv2
    import numpy as np

    if source.startswith(("http://", "https://")) and "/snapshot.jpg" in source:
        class SnapshotCapture:
            def read(self):
                with urllib.request.urlopen(source, timeout=5) as response:
                    data = response.read()
                image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
                return image is not None, image

            def release(self):
                pass

        capture = SnapshotCapture()
        frame(capture)
        return capture

    capture = cv2.VideoCapture(int(source) if source.isdecimal() else source)
    if not capture.isOpened():
        raise RuntimeError(f"could not open video source {source!r}")
    return capture


def frame(capture):
    ok, image = capture.read()
    if not ok or image is None:
        raise RuntimeError("video source stopped returning frames")
    return image


def changed_fraction(before, after, roi=None, pixel_delta=25):
    import cv2
    import numpy as np

    if before.shape != after.shape:
        raise ValueError("capture resolution changed")
    if roi is not None:
        x, y, w, h = map(int, roi)
        height, width = before.shape[:2]
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
            raise ValueError(f"ROI {roi} is outside {width}x{height} video")
        before = before[y : y + h, x : x + w]
        after = after[y : y + h, x : x + w]
    left = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY)
    right = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
    return float(np.count_nonzero(cv2.absdiff(left, right) >= pixel_delta) / left.size)


def template_score(image, template, roi=None):
    import cv2

    if roi is not None:
        x, y, w, h = map(int, roi)
        height, width = image.shape[:2]
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
            raise ValueError(f"ROI {roi} is outside {width}x{height} video")
        image = image[y : y + h, x : x + w]
    if template.shape[0] > image.shape[0] or template.shape[1] > image.shape[1]:
        raise ValueError("template is larger than search image")
    return float(cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED).max())


def verify(capture, before, check, scenario_dir):
    import cv2

    kind = check.get("type", "change")
    timeout = float(check.get("timeout_s", 0))
    deadline = time.monotonic() + timeout
    if kind == "template_cycle":
        phase = "absent"
    else:
        phase = "single"
    if kind in ("template", "template_cycle"):
        template_path = scenario_dir / check["path"]
        template = cv2.imread(str(template_path))
        if template is None:
            raise ValueError(f"cannot read template {template_path}")
        threshold = float(check.get("min_score", 0.85))
    while True:
        after = frame(capture)
        if kind == "change":
            value = changed_fraction(before, after, check.get("roi"), int(check.get("pixel_delta", 25)))
            threshold = float(check.get("min_changed_fraction", 0.02))
            passed = value >= threshold
            metric = "changed_fraction"
        elif kind in ("template", "template_cycle"):
            value = template_score(after, template, check.get("roi"))
            metric = "template_score"
            if kind == "template_cycle":
                if phase == "absent" and value < threshold:
                    phase = "present"
                passed = phase == "present" and value >= threshold
            else:
                passed = value >= threshold if check.get("state", "present") == "present" else value < threshold
        else:
            raise ValueError(f"unsupported check type: {kind}")
        if passed or time.monotonic() >= deadline:
            return passed, metric, value, threshold, after
        time.sleep(0.3)


def run(args):
    import cv2

    scenario = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    if not isinstance(scenario, dict) or not isinstance(scenario.get("steps"), list):
        raise ValueError("scenario must contain a steps array")
    output = Path(args.output) / datetime.now().strftime("%Y%m%d-%H%M%S")
    output.mkdir(parents=True, exist_ok=True)
    capture = open_capture(args.source)
    results = []
    try:
        for index, step in enumerate(scenario["steps"], 1):
            name = step.get("name", f"step-{index}")
            before = frame(capture)
            cv2.imwrite(str(output / f"{index:02d}-before.jpg"), before)
            line = command_line(step["action"]) if "action" in step else None
            if line:
                repeat = int(step.get("repeat", 1))
                if not 1 <= repeat <= 30:
                    raise ValueError("repeat must be 1..30")
                for _ in range(repeat):
                    response = send(args.bridge, line)
                    if response != "OK":
                        raise RuntimeError(f"unexpected bridge response: {response}")
                    if repeat > 1:
                        time.sleep(0.08)
            time.sleep(float(step.get("settle_s", 0.6)))
            check = step.get("check", {"type": "change", "roi": step.get("roi"), "pixel_delta": step.get("pixel_delta", 25), "min_changed_fraction": step.get("min_changed_fraction", 0.02)})
            passed, metric, value, minimum, after = verify(capture, before, check, Path(args.scenario).resolve().parent)
            cv2.imwrite(str(output / f"{index:02d}-after.jpg"), after)
            result = {"name": name, "command": line, metric: round(value, 5), "threshold": minimum, "passed": passed}
            results.append(result)
            print(f"{'PASS' if passed else 'FAIL'} {name}: {metric}={value:.3f}, threshold={minimum:.3f}")
            if not passed and not args.keep_going:
                break
    finally:
        capture.release()
        (output / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Evidence: {output.resolve()}")
    return 0 if all(item["passed"] for item in results) and len(results) == len(scenario["steps"]) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    command = sub.add_parser("command", help="send one action without video")
    command.add_argument("--bridge", required=True, help="ESP32 base URL, e.g. http://192.168.1.50")
    command.add_argument("action", choices=["key", "move", "click", "release", "confirm", "continue", "back"])
    command.add_argument("values", nargs="*")
    test = sub.add_parser("run", help="run a JSON scenario with video checks")
    test.add_argument("scenario")
    test.add_argument("--bridge", required=True)
    test.add_argument("--source", required=True, help="camera index (0) or stream URL")
    test.add_argument("--output", default="captures")
    test.add_argument("--keep-going", action="store_true", help="continue after a failed visual check")
    snap = sub.add_parser("snapshot", help="save one frame from a camera or stream")
    snap.add_argument("--source", required=True)
    snap.add_argument("--output", default="snapshot.jpg")
    crop = sub.add_parser("crop", help="crop a template from a saved frame")
    crop.add_argument("image")
    crop.add_argument("output")
    crop.add_argument("x", type=int)
    crop.add_argument("y", type=int)
    crop.add_argument("width", type=int)
    crop.add_argument("height", type=int)
    args = parser.parse_args()
    try:
        if args.mode == "run":
            return run(args)
        if args.mode == "snapshot":
            import cv2

            capture = open_capture(args.source)
            try:
                image = frame(capture)
                Path(args.output).parent.mkdir(parents=True, exist_ok=True)
                if not cv2.imwrite(args.output, image):
                    raise RuntimeError(f"could not write {args.output}")
            finally:
                capture.release()
            print(Path(args.output).resolve())
            return 0
        if args.mode == "crop":
            import cv2

            image = cv2.imread(args.image)
            if image is None:
                raise ValueError(f"cannot read {args.image}")
            x, y, w, h = args.x, args.y, args.width, args.height
            height, width = image.shape[:2]
            if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
                raise ValueError(f"crop is outside {width}x{height} image")
            Path(args.output).parent.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(args.output, image[y : y + h, x : x + w]):
                raise RuntimeError(f"could not write {args.output}")
            print(Path(args.output).resolve())
            return 0
        values = args.values
        if args.action == "key" and len(values) in (1, 2):
            action = {"type": "key", "key": values[0], "hold_ms": values[1] if len(values) == 2 else 100}
        elif args.action == "move" and len(values) == 2:
            action = {"type": "move", "dx": values[0], "dy": values[1]}
        elif args.action == "click" and len(values) <= 2:
            action = {"type": "click", "button": values[0] if values else "LEFT", "hold_ms": values[1] if len(values) == 2 else 100}
        elif args.action == "release" and not values:
            action = {"type": "release"}
        elif args.action in {"confirm", "continue", "back"} and not values:
            action = {"type": args.action}
        else:
            raise ValueError("invalid action arguments")
        print(send(args.bridge, command_line(action)))
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

