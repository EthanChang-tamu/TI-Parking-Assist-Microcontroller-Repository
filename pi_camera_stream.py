#!/usr/bin/env python3
"""
TI Parking Assist – Raspberry Pi MJPEG camera stream server.

Captures from USB camera and serves MJPEG over HTTP for the iOS app's reverse view.
Run this alongside raspberry_pi_real_sensors.py (sensors on 8080, camera on 8081).

Requirements:
    pip install flask opencv-python-headless

Usage:
    python3 pi_camera_stream.py [--device 2] [--port 8081]
    # Then in app: video stream at http://ti-parking-assist.local:8081/video

Note: If camera shows as device 0 or 1, use --device 0 or --device 1.
"""

import argparse
import sys
import threading
import time

from flask import Response

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    CV2_AVAILABLE = False

try:
    from flask import Flask
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False

# Defaults – match camera.py (USB camera often on index 2)
DEFAULT_DEVICE = 2
DEFAULT_PORT = 8081
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_FPS = 15  # Balance smoothness vs lag; use --fps 24 if WiFi is strong

app = Flask(__name__)

# Shared state for camera
_camera = None
_camera_lock = threading.Lock()
_camera_ready = False
_latest_frame = None
_frame_lock = threading.Lock()


def get_camera(device: int, width: int, height: int):
    """Open or return existing camera. Thread-safe."""
    global _camera, _camera_ready
    with _camera_lock:
        if _camera is not None and _camera.isOpened():
            return _camera
        if not CV2_AVAILABLE:
            return None
        cap = cv2.VideoCapture(device, cv2.CAP_V4L2)
        if not cap.isOpened():
            return None
        fourcc = cv2.VideoWriter_fourcc(*"MJPG")
        cap.set(cv2.CAP_PROP_FOURCC, fourcc)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        _camera = cap
        _camera_ready = True
        return cap


def _reopen_camera(device: int, width: int, height: int):
    """Release and re-open the camera to recover from a stale/black feed."""
    global _camera, _camera_ready
    with _camera_lock:
        if _camera is not None:
            try:
                _camera.release()
            except Exception:
                pass
            _camera = None
            _camera_ready = False
    time.sleep(1.0)
    return get_camera(device, width, height)


def _capture_loop(device: int, width: int, height: int):
    """Background thread that continuously grabs the latest frame."""
    global _latest_frame
    cap = get_camera(device, width, height)
    if cap is None:
        return
    encode_params = [cv2.IMWRITE_JPEG_QUALITY, 70]
    consecutive_failures = 0
    max_failures = 30
    while True:
        if cap is None:
            time.sleep(1.0)
            cap = get_camera(device, width, height)
            continue
        cap.grab()
        ret, frame = cap.retrieve()
        if not ret:
            consecutive_failures += 1
            if consecutive_failures >= max_failures:
                print(f"[CAMERA] {consecutive_failures} consecutive failures — reopening camera...")
                cap = _reopen_camera(device, width, height)
                consecutive_failures = 0
                if cap is None:
                    print("[CAMERA] Reopen failed, retrying in 3s...")
                    time.sleep(3.0)
                    cap = _reopen_camera(device, width, height)
                    if cap is None:
                        print("[CAMERA] Still no camera, will keep retrying...")
                        continue
                print("[CAMERA] Camera reopened successfully.")
            else:
                time.sleep(0.01)
            continue
        consecutive_failures = 0
        frame = cv2.flip(frame, 1)
        _, jpeg = cv2.imencode(".jpg", frame, encode_params)
        if jpeg is None:
            continue
        data = jpeg.tobytes()
        with _frame_lock:
            _latest_frame = data


def generate_frames(fps: float):
    """Generator that yields MJPEG frames from the latest captured frame."""
    frame_interval = 1.0 / fps if fps > 0 else 1.0 / 15
    while True:
        with _frame_lock:
            data = _latest_frame
        if data is None:
            time.sleep(0.01)
            continue
        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n"
            b"Content-Length: " + str(len(data)).encode() + b"\r\n"
            b"\r\n" + data + b"\r\n"
        )
        time.sleep(frame_interval)


@app.route("/video")
def video_feed():
    """MJPEG stream endpoint."""
    fps = app.config.get("camera_fps", DEFAULT_FPS)
    return Response(
        generate_frames(fps),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.route("/health")
def health():
    """Health check for connection testing."""
    return {"status": "ok", "camera": _camera_ready}


def main():
    if not CV2_AVAILABLE:
        print("Error: opencv-python-headless required. Run: pip install opencv-python-headless", file=sys.stderr)
        sys.exit(1)
    if not FLASK_AVAILABLE:
        print("Error: flask required. Run: pip install flask", file=sys.stderr)
        sys.exit(1)

    parser = argparse.ArgumentParser(description="TI Parking Assist – MJPEG camera stream")
    parser.add_argument("--device", type=int, default=DEFAULT_DEVICE, help="OpenCV camera device index (often 0, 1, or 2 for USB)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP port for stream")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    parser.add_argument("--fps", type=float, default=DEFAULT_FPS, help="Frame rate for smoother video (default 24; try 30)")
    args = parser.parse_args()

    app.config["camera_device"] = args.device
    app.config["camera_width"] = args.width
    app.config["camera_height"] = args.height
    app.config["camera_fps"] = args.fps

    cap = get_camera(args.device, args.width, args.height)
    if cap is None:
        print(f"Cannot open camera device {args.device}. Try --device 0 or --device 1.", file=sys.stderr)
        sys.exit(1)

    capture_thread = threading.Thread(
        target=_capture_loop,
        args=(args.device, args.width, args.height),
        daemon=True,
    )
    capture_thread.start()

    # Wait for first frame so the stream is instant on connect
    deadline = time.time() + 3.0
    while _latest_frame is None and time.time() < deadline:
        time.sleep(0.02)

    print(f"MJPEG camera stream on http://0.0.0.0:{args.port}/video")
    print(f"App connects at http://ti-parking-assist.local:{args.port}/video (when on same WiFi)")
    print("Press Ctrl+C to stop.")
    print("-" * 50)

    # Run without debug/reload (those break the camera in a thread)
    app.run(host="0.0.0.0", port=args.port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
