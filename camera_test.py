#!/usr/bin/env python3
"""
Quick test to verify USB camera works and find the correct device index.
Shows feed on Pi screen only (if GUI available) — does NOT send to the app.
Use pi_camera_stream.py to send the feed to the app.

Works with opencv-python-headless: saves a test frame to disk instead of
showing a window (e.g. when SSH'd into the Pi or using headless OpenCV).
"""
import cv2
import sys


def _gui_available():
    """Check if cv2.imshow is available (requires GUI backend)."""
    try:
        cv2.namedWindow("_test", cv2.WINDOW_NORMAL)
        cv2.destroyWindow("_test")
        return True
    except cv2.error:
        return False


def main():
    device = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    print(f"Opening USB camera (device {device})...")
    cap = cv2.VideoCapture(device, cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)

    if not cap.isOpened():
        print(f"Cannot open camera device {device}. Try: python3 camera_test.py 0")
        return 1

    use_gui = _gui_available()

    if use_gui:
        print("Camera OK. Press 'q' to quit. Use this device number with pi_camera_stream.py --device N")
        while True:
            ret, frame = cap.read()
            if not ret:
                print("Failed to grab frame")
                break
            cv2.imshow("Camera Test (local only)", frame)
            if cv2.waitKey(1) & 0xFF == ord('q'):
                break
        cv2.destroyAllWindows()
    else:
        # Headless: grab a few frames and save one to disk
        print("Camera OK (headless mode — no display). Grabbing test frame...")
        for _ in range(5):  # Discard a few to let camera stabilize
            cap.read()
        ret, frame = cap.read()
        if ret:
            outfile = "camera_test_frame.jpg"
            cv2.imwrite(outfile, frame)
            print(f"Saved test frame to {outfile}. Use device {device} with pi_camera_stream.py --device {device}")
        else:
            print("Failed to grab frame")

    cap.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
