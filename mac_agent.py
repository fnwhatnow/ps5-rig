"""Capture the MacBook webcam and push JPEG frames to the PS5 rig controller."""

import argparse
import os
import time
import urllib.error
import urllib.request

import cv2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between frames")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    args = parser.parse_args()
    if not 0.2 <= args.interval <= 10:
        parser.error("--interval must be between 0.2 and 10 seconds")
    controller = os.environ.get("PS5_CONTROLLER_URL", "").rstrip("/")
    if not controller.startswith(("http://", "https://")):
        parser.error("set PS5_CONTROLLER_URL")
    camera = cv2.VideoCapture(args.camera)
    if not camera.isOpened():
        parser.error(f"could not open camera {args.camera}; check macOS Camera permission")
    camera.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    camera.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    print(f"Sending camera {args.camera} to {controller}", flush=True)
    last_state = None
    try:
        while True:
            started = time.monotonic()
            ok, image = camera.read()
            if not ok:
                state = "camera read failed"
            else:
                encoded_ok, jpg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 75])
                if not encoded_ok:
                    state = "JPEG encoding failed"
                else:
                    request = urllib.request.Request(
                        controller + "/agents/mac/frame", data=jpg.tobytes(), method="POST",
                        headers={"Content-Type": "image/jpeg"},
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=5) as response:
                            state = "streaming" if response.status == 200 else f"HTTP {response.status}"
                    except (urllib.error.URLError, TimeoutError) as exc:
                        state = f"controller unavailable: {exc}"
            if state != last_state:
                print(state, flush=True)
                last_state = state
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass
    finally:
        camera.release()


if __name__ == "__main__":
    main()
