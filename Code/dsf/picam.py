import threading
import time

import logger_module
from multi_camera import FrameSource

# Seconds to wait after a failed capture before trying again
CAPTURE_RETRY_SEC = 1.0
# How long stop() waits for the capture thread to end, on top of one frame interval
STOP_WAIT_SEC = 2.0


class Picamera2Stream(FrameSource):
    def __init__(
        self,
        camera_index=0,
        fps=30.0,
        width=640,
        height=480,
        rotate=0,
        jpegresolution=95,
        controls=None,
    ):
        self.camera_index = camera_index
        self.fps = fps
        self.width = width
        self.height = height
        # libcamera control values ({real_name: value}); they only last for one camera session.
        self.controls = controls or {}
        self.picam2 = None
        self._init_frames(rotate, jpegresolution)
        # 180 degrees is done by the ISP at no CPU cost; 90/270 are not supported there and are done in software.
        self._software_rotate = 0 if self.rotate == 180 else self.rotate

    def start(self):
        if self.running:
            return
        if self.thread is not None and self.thread.is_alive():
            # The last capture thread is still waiting for a frame: it closes the camera when that ends
            raise RuntimeError(f"Pi camera {self.camera_index} is still stopping")

        try:
            from picamera2 import Picamera2
            from libcamera import Transform

            width = int(self.width)
            height = int(self.height)
            self.fps = float(self.fps)
            frame_duration_us = int(1_000_000 / self.fps)

            transform = Transform(hflip=1, vflip=1) if self.rotate == 180 else Transform()

            self.picam2 = Picamera2(camera_num=self.camera_index)
            # Picamera2 "RGB888" is stored B,G,R - already OpenCV's native order.
            configuration = self.picam2.create_video_configuration(
                main={"size": (width, height), "format": "RGB888"},
                transform=transform,
                controls={
                    **self.controls,
                    "FrameDurationLimits": (frame_duration_us, frame_duration_us),
                },
            )
            self.picam2.configure(configuration)

            self.picam2.start()
            self.running = True
            self.thread = threading.Thread(target=self._update, daemon=True)
            self.thread.start()
        except Exception as exc:
            self._close()
            self.running = False
            raise RuntimeError(f"Unable to open picamera source {self.camera_index}: {exc}") from exc

    def _update(self):
        """Capture loop. It owns the camera once started, and closes it when it ends, so the camera is never closed
        while capture_array() is still waiting for a frame."""
        try:
            self._capture_loop()
        finally:
            try:
                self._close()
            except Exception as e:
                logger_module.logger.warning(f"[Pi camera {self.camera_index}] could not close it cleanly: {e}")

    def _capture_loop(self):
        failing = False
        while self.running:
            # Picamera2 recycles unrequested buffers itself, so idling needs no draining.
            if not self._has_clients.wait(timeout=0.5):
                continue

            try:
                # Blocks until the sensor delivers the next frame at the configured rate.
                frame = self.picam2.capture_array()
                jpg_bytes = self._encode(self._apply_rotation(frame, self._software_rotate))
            except Exception as e:
                # A failed capture should not end the thread: logged once until a frame works again.
                if not failing:
                    logger_module.logger.warning(f"[Pi camera {self.camera_index}] capture failed - retrying: {e}")
                failing = True
                time.sleep(CAPTURE_RETRY_SEC)
                continue
            failing = False
            if jpg_bytes is not None:
                self._store(jpg_bytes)

    def _close(self):
        """Stop and close the camera, if it is open; close it even if stopping fails."""
        picam2, self.picam2 = self.picam2, None
        if picam2 is None:
            return
        try:
            picam2.stop()
        finally:
            picam2.close()

    def stop(self):
        """Stop capturing. The capture thread closes the camera as it ends; if it is still waiting for a frame after
        the wait, it closes it once the frame arrives."""
        self.running = False
        if self.thread is not None:
            # A capture waits up to one frame interval (long at a low fps)
            self.thread.join(timeout=STOP_WAIT_SEC + 1.0 / self.fps)
            if self.thread.is_alive():
                logger_module.logger.warning(f"Pi camera {self.camera_index} did not stop in time; it is closed when "
                                             f"its capture ends")
        else:
            self._close()
