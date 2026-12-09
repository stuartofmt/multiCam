"""
multi_camera.py

Background multi-camera capture manager using OpenCV.
USB cameras are opened with V4L2 on Linux and DirectShow on Windows (see camera_platform).
"""

import cv2
import time
import threading
import os

from typing import Dict, Optional

import logger_module
from camera_platform import IS_WINDOWS, OPENCV_CONTROLS, USB_BACKEND, usb_capture_source
from settings_config import redact_source


NETWORK_TIMEOUT_MSEC = 10000
# Accept a frame slightly early so source jitter doesn't halve the output rate.
FRAME_DUE_TOLERANCE = 0.25
# Seconds without a frame before a network source is reopened.
RECONNECT_AFTER_SEC = 5.0
# The only protocols ffmpeg may use for a stream. Leaves out file, pipe, concat, subfile, data and the like, so a
# stream (e.g. a playlist it returns) can't make ffmpeg read local files.
FFMPEG_PROTOCOLS = "http,https,tcp,tls,crypto,httpproxy,rtsp,rtsps,rtp,srtp,udp"

# How long stop() waits for a capture thread to end. A network read can block for NETWORK_TIMEOUT_MSEC.
STOP_WAIT_SEC = 2.0
NETWORK_STOP_WAIT_SEC = NETWORK_TIMEOUT_MSEC / 1000 + 2.0
# Seconds to wait after a capture error before trying again
CAPTURE_RETRY_SEC = 1.0


def normalize_rotation(rotate) -> int:
    """Round to the nearest quarter turn, returned as 0, 90, 180 or 270 (clockwise)."""
    return (int((float(rotate) + 45) // 90) * 90) % 360


def _is_jpeg(data) -> bool:
    return data is not None and data.size > 4 and data.flat[0] == 0xFF and data.flat[1] == 0xD8


def _dht_table(table_class_id, bits, values):
    return bytes([table_class_id]) + bytes(bits) + bytes(values)


# Standard Huffman tables (JPEG spec Annex K.3). Many webcams omit these from their
# MJPEG frames; desktop browsers assume them, but Safari / iOS refuse to decode the frame.
_STANDARD_DHT_TABLES = (
        _dht_table(0x00, [0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0], range(12)),
        _dht_table(0x01, [0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0], range(12)),
        _dht_table(0x10, [0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d], [
                0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07,
                0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xa1, 0x08, 0x23, 0x42, 0xb1, 0xc1, 0x15, 0x52, 0xd1, 0xf0,
                0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0a, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x25, 0x26, 0x27, 0x28,
                0x29, 0x2a, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49,
                0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
                0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
                0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7,
                0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5,
                0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe1, 0xe2,
                0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8,
                0xf9, 0xfa,
        ]),
        _dht_table(0x11, [0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77], [
                0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41, 0x51, 0x07, 0x61, 0x71,
                0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xa1, 0xb1, 0xc1, 0x09, 0x23, 0x33, 0x52, 0xf0,
                0x15, 0x62, 0x72, 0xd1, 0x0a, 0x16, 0x24, 0x34, 0xe1, 0x25, 0xf1, 0x17, 0x18, 0x19, 0x1a, 0x26,
                0x27, 0x28, 0x29, 0x2a, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48,
                0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68,
                0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87,
                0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2, 0xa3, 0xa4, 0xa5,
                0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3,
                0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda,
                0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8,
                0xf9, 0xfa,
        ]),
)
_STANDARD_DHT_BODY = b"".join(_STANDARD_DHT_TABLES)
STANDARD_DHT_SEGMENT = b"\xff\xc4" + (len(_STANDARD_DHT_BODY) + 2).to_bytes(2, "big") + _STANDARD_DHT_BODY


def ensure_huffman_tables(jpg_bytes: bytes) -> bytes:
    """Insert the standard Huffman tables if the JPEG header has none (webcam MJPEG)."""

    # Walk the header segments up to the start of scan (SOS) looking for a DHT.
    pos = 2
    while pos + 4 <= len(jpg_bytes) and jpg_bytes[pos] == 0xFF:
        marker = jpg_bytes[pos + 1]
        if marker == 0xC4:
            return jpg_bytes
        if marker == 0xDA:
            return jpg_bytes[:pos] + STANDARD_DHT_SEGMENT + jpg_bytes[pos:]
        pos += 2 + int.from_bytes(jpg_bytes[pos + 2:pos + 4], "big")

    return jpg_bytes


class FrameSource:
    """
    What every camera stream has: the latest JPEG with the time it was made, rotation in software, and a count of
    the clients watching, so capture threads only encode when someone is.
    """

    def _init_frames(self, rotate, jpegresolution):
        self.rotate = normalize_rotation(rotate)
        self.jpegresolution = jpegresolution
        self.thread: Optional[threading.Thread] = None
        self.running = False
        self.lock = threading.Lock()
        self.cached_jpeg: Optional[bytes] = None
        self.timestamp = 0.0
        # Called (from the capture thread) after each new frame is stored; set by the web server
        self.frame_listener = None
        self._clients = 0
        self._clients_lock = threading.Lock()
        self._has_clients = threading.Event()

    def _apply_rotation(self, frame, rotate):
        """Rotate a frame clockwise by rotate (0, 90, 180 or 270)."""
        if rotate == 90:
            return cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        if rotate == 270:
            return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
        if rotate == 180:
            return cv2.rotate(frame, cv2.ROTATE_180)
        return frame

    def _encode(self, frame):
        """JPEG bytes of a frame, or None if it could not be encoded."""
        success, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(self.jpegresolution)])
        return encoded.tobytes() if success else None

    def _store(self, jpg_bytes):
        with self.lock:
            self.cached_jpeg = jpg_bytes
            self.timestamp = time.time()
        listener = self.frame_listener
        if listener is not None:
            try:
                listener()
            except Exception:
                pass   # e.g. the web server is shutting down: capture carries on

    def get_jpeg_with_timestamp(self):
        """Return cached JPEG bytes and the time they were captured."""
        with self.lock:
            return self.cached_jpeg, self.timestamp

    def add_client(self):
        with self._clients_lock:
            self._clients += 1
            self._has_clients.set()

    def remove_client(self):
        with self._clients_lock:
            self._clients = max(0, self._clients - 1)
            if self._clients == 0:
                self._has_clients.clear()


class CameraStream(FrameSource):
    """
    Single background camera stream.
    """

    # Guards the brief window where OPENCV_FFMPEG_CAPTURE_OPTIONS is set,
    # a VideoCapture is opened, and the env var is restored. This env var
    # is process-wide, not per-capture, and capture threads reopen network
    # sources (_reopen) while others are running, so this lock keeps opens
    # from stepping on each other.
    _ffmpeg_env_lock = threading.Lock()

    def __init__(
            self,
            source,
            cameratype: Optional[str],
            fps: float,
            width: Optional[int],
            height: Optional[int],
            rotate: int,
            jpegresolution: int,
            format: Optional[str] = None,
            capturefps: Optional[float] = None,
            controls: Optional[dict] = None,
    ):

        self.source = source
        # The source as logged: a stream URL without its password
        self.label = redact_source(source)
        self.cameratype = cameratype
        # What OpenCV opens: a USB camera's number on Windows, else the source as given
        self.capture_source = usb_capture_source(source) if cameratype == "USB" else source
        # Camera controls set through OpenCV once the camera is open ({option name: value}). Only used on Windows:
        # on Linux they are set with v4l2-ctl before the camera starts.
        self.controls = controls or {}

        # fps is the rate served; the device can run faster (capturefps) and
        # the capture loop drops frames to match fps.
        self.fps = fps
        self.capturefps = capturefps if capturefps is not None else fps
        self.frame_interval = 1.0 / fps

        self.width = width
        self.height = height

        self.format = format

        self.capture: Optional[cv2.VideoCapture] = None
        self._is_network = cameratype == "STREAM"

        # True when the source already delivers JPEG and it can be served unchanged.
        self.passthrough = False

        self._init_frames(rotate, jpegresolution)

    def _open_capture(self, backend, ffmpeg_opts, params):
        """Open a VideoCapture with per-camera ffmpeg options (see comment in start)."""

        with CameraStream._ffmpeg_env_lock:

            old_ffmpeg_opts = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS")

            if ffmpeg_opts is not None:
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = ffmpeg_opts
            else:
                os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)

            try:
                return cv2.VideoCapture(self.capture_source, backend, params)
            finally:
                if old_ffmpeg_opts is not None:
                    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = old_ffmpeg_opts
                else:
                    os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)

    def start(self):
        """
        Start background capture thread.
        """

        if self.running:
            return
        if self.thread is not None and self.thread.is_alive():
            # The last capture thread is still in a read: it releases its capture when that ends
            raise RuntimeError(f"{self.label} is still stopping")

        is_network_source = self._is_network
        is_rtsp_source = self._is_network and self.source.startswith("rtsp://")
        is_http_source = self._is_network and self.source.startswith(("http://", "https://"))

        logger_module.logger.debug(
                f"Opening {self.label} "
                f"using {'network backend' if is_network_source else 'DirectShow' if IS_WINDOWS else 'V4L2'}"
        )

        #
        # Open webcam
        #
        if self.cameratype == "STREAM":
            backend = cv2.CAP_ANY
        else:
            backend = USB_BACKEND

        #
        # FFmpeg capture options differ by source type:
        # - RTSP: force TCP transport to avoid incomplete/corrupt packets
        #   that UDP can produce.
        # - HTTP/HTTPS: enable reconnect behavior, since IP cameras over
        #   HTTP MJPEG drop connections more readily than RTSP.
        #
        # OPENCV_FFMPEG_CAPTURE_OPTIONS is a process-wide environment
        # variable, not a per-VideoCapture setting. It's read once, at
        # VideoCapture construction time, so we set it immediately before
        # opening this camera and restore whatever was there immediately
        # after. This keeps one camera's ffmpeg options from leaking into
        # another camera opened later in the same process. The lock only
        # needs to cover this narrow window; already-open captures are
        # unaffected by later env var changes.
        #
        if is_rtsp_source:
            ffmpeg_opts = f"rtsp_transport;tcp|protocol_whitelist;{FFMPEG_PROTOCOLS}"
        elif is_http_source:
            ffmpeg_opts = f"reconnect;1|reconnect_streamed;1|reconnect_delay_max;2|protocol_whitelist;{FFMPEG_PROTOCOLS}"
        else:
            ffmpeg_opts = None

        # Timeouts only take effect when passed at open time.
        if is_network_source:
            params = [
                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, NETWORK_TIMEOUT_MSEC,
                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, NETWORK_TIMEOUT_MSEC,
            ]
        else:
            params = []

        self._open_args = (backend, ffmpeg_opts, params)
        self._is_http = is_http_source

        self.capture = self._open_capture(backend, ffmpeg_opts, params)

        if not self.capture.isOpened():

            self.capture.release()
            raise RuntimeError(
                    f"Unable to open camera source: "
                    f"{self.label}"
            )

        if not is_network_source:
            # MJPG and frame-size negotiation apply to local V4L2 devices.
            # Sending these properties to an RTSP/FFmpeg capture can interfere
            # with the codec selected by the network source.
            fourcc_str = self.format if self.format else 'MJPG'
            self.capture.set(
                    cv2.CAP_PROP_FOURCC,
                    cv2.VideoWriter.fourcc(*fourcc_str)
            )

            if self.width is not None:
                self.capture.set(
                        cv2.CAP_PROP_FRAME_WIDTH,
                        int(self.width)
                )

            if self.height is not None:
                self.capture.set(
                        cv2.CAP_PROP_FRAME_HEIGHT,
                        int(self.height)
                )

            if self.capturefps is not None:
                self.capture.set(
                        cv2.CAP_PROP_FPS,
                        float(self.capturefps)
                )

            if IS_WINDOWS:
                self._apply_opencv_controls()

        #
        # JPEG passthrough: serve the source's own JPEG without decoding
        # or re-encoding. Only possible without rotation, which needs pixels.
        # USB: CONVERT_RGB=0 returns the raw MJPG buffer.
        # HTTP: CAP_PROP_FORMAT=-1 returns raw demuxed packets (JPEG for MJPEG streams).
        #
        try_passthrough = self.rotate == 0 and (is_http_source or not is_network_source)

        if try_passthrough:
            if is_http_source:
                self.capture.set(cv2.CAP_PROP_FORMAT, -1)
            else:
                self.capture.set(cv2.CAP_PROP_CONVERT_RGB, 0)

        #
        # Test frame capture
        #
        ok, frame = self.capture.read()

        if try_passthrough and ok:
            self.passthrough = _is_jpeg(frame)

            if not self.passthrough:
                logger_module.logger.debug(
                        f"{self.label} does not deliver JPEG; using decode/encode"
                )
                if is_http_source:
                    # Raw mode can't be switched off on an open capture.
                    self.capture.release()
                    self.capture = self._open_capture(backend, ffmpeg_opts, params)
                else:
                    self.capture.set(cv2.CAP_PROP_CONVERT_RGB, 1)
                ok, frame = self.capture.read()

        if not ok or frame is None:

            self.capture.release()

            raise RuntimeError(
                    f"Camera opened but "
                    f"frame capture failed: "
                    f"{self.label}"
            )

        try:
            backend_name = self.capture.getBackendName()
        except Exception:
            backend_name = "unknown"
        logger_module.logger.debug(
                f"Camera opened successfully using backend {backend_name}"
                f"{' (JPEG passthrough)' if self.passthrough else ''}"
        )
        if IS_WINDOWS and not is_network_source:
            # Windows does not report a camera's formats beforehand, so say what it actually agreed to
            logger_module.logger.info(
                    f"Camera {self.label} is running at "
                    f"{int(self.capture.get(cv2.CAP_PROP_FRAME_WIDTH))}x{int(self.capture.get(cv2.CAP_PROP_FRAME_HEIGHT))}, "
                    f"{self.capture.get(cv2.CAP_PROP_FPS):g} fps (requested {self.width}x{self.height}, {self.capturefps:g} fps)"
            )

        self.running = True

        self.thread = threading.Thread(
                target=self._update,
                daemon=True
        )

        self.thread.start()

    def _apply_opencv_controls(self):
        """Set the camera controls through OpenCV (Windows). A control the camera does not take is logged and skipped."""

        for name, value in self.controls.items():
            prop = OPENCV_CONTROLS.get(name)
            if prop is None:
                continue
            try:
                accepted = self.capture.set(prop, float(value))
            except Exception:
                accepted = False
            if accepted:
                logger_module.logger.debug(f"[{self.label}] {name} set to {value}")
            else:
                logger_module.logger.info(f"[{self.label}] {name}: the camera did not accept {value}")

    def _reopen(self):
        """Reopen a network source after it stops delivering frames."""

        logger_module.logger.warning(f"No frames from {self.label}; reconnecting")

        self.capture.release()
        self.capture = self._open_capture(*self._open_args)

        if not self.capture.isOpened():
            logger_module.logger.warning(f"Reconnect to {self.label} failed; will retry")
            return

        if self.passthrough and self._is_http:
            self.capture.set(cv2.CAP_PROP_FORMAT, -1)

        logger_module.logger.info(f"Reconnected to {self.label}")

    def _update(self):
        """
        Background frame capture loop. It owns the capture once started, and releases it when it ends, so the
        capture is never released while a grab() is still running.
        """
        try:
            while self.running:
                try:
                    self._capture_loop()
                except Exception as e:
                    # e.g. an OpenCV error in grab, retrieve or a reconnect: log it and carry on, so the camera does
                    # not stop silently while it is still listed
                    logger_module.logger.error(f"[{self.label}] capture failed - retrying: {e}")
                    time.sleep(CAPTURE_RETRY_SEC)
        finally:
            self.capture.release()

    def _capture_loop(self):
        next_due = 0.0
        last_frame_at = time.monotonic()
        encode_failing = False

        while self.running:
            # Always grab so device/network buffers are drained and frames stay current.
            # grab() only dequeues; decoding happens in retrieve().
            if not self.capture.grab():
                # Failed/disconnected sources return immediately; avoid spinning.
                if self._is_network and time.monotonic() - last_frame_at >= RECONNECT_AFTER_SEC:
                    self._reopen()
                    last_frame_at = time.monotonic()
                time.sleep(0.1)
                continue

            last_frame_at = time.monotonic()

            if not self._has_clients.is_set():
                continue

            now = time.monotonic()
            if now < next_due - FRAME_DUE_TOLERANCE * self.frame_interval:
                continue
            next_due = max(next_due + self.frame_interval, now)

            ok, frame = self.capture.retrieve()

            if not ok or frame is None:
                continue

            # Encoding failures should not stop the capture loop; they are logged once until a frame works again.
            try:
                if self.passthrough:
                    jpg_bytes = ensure_huffman_tables(frame.tobytes())
                else:
                    jpg_bytes = self._encode(self._apply_rotation(frame, self.rotate))
                    if jpg_bytes is None:
                        raise RuntimeError("the frame could not be encoded as JPEG")
            except Exception as e:
                if not encode_failing:
                    logger_module.logger.warning(f"[{self.label}] {e}")
                encode_failing = True
                continue
            encode_failing = False
            self._store(jpg_bytes)

    def stop(self):
        """
        Stop background capture. The capture thread releases the camera as it ends; if it is still blocked in a
        read after the wait, it releases it once the read returns.
        """

        self.running = False

        if self.thread is not None:
            self.thread.join(timeout=NETWORK_STOP_WAIT_SEC if self._is_network else STOP_WAIT_SEC)
            if self.thread.is_alive():
                logger_module.logger.warning(f"{self.label} did not stop in time; it is released when its read ends")
        elif self.capture is not None:
            self.capture.release()


class MultiCameraManager:
    """
    Multi-camera manager.
    """

    def __init__(self):

        self.cameras: Dict[
                str,
                CameraStream
        ] = {}

    def add_camera(
            self,
            name: str,
            source,
            fps: float,
            width: Optional[int],
            height: Optional[int],
            rotate: int,
            jpegresolution: int,
            cameratype: Optional[str],
            format: Optional[str] = None,
            controls: Optional[dict] = None,
            capturefps: Optional[float] = None,
    ):

        if name in self.cameras:

            raise ValueError(
                    f"Camera '{name}' already exists"
            )

        if str(cameratype).lower() == "picamera":
            from picam import Picamera2Stream
            self.cameras[name] = Picamera2Stream(
                    camera_index=int(source),
                    fps=fps,
                    width=width,
                    height=height,
                    rotate=rotate,
                    jpegresolution=jpegresolution,
                    controls=controls,
            )
        else:
            self.cameras[name] = CameraStream(
                    source=source,
                    cameratype=cameratype,
                    fps=fps,
                    width=width,
                    height=height,
                    rotate=rotate,
                    jpegresolution=jpegresolution,
                    format=format,
                    capturefps=capturefps,
                    controls=controls,
            )

    def start(self):
        """
        Start all cameras. A camera that can not start is removed, so only running cameras are listed and served.
        Returns the names of the cameras that were removed.
        """

        failed = []
        for name, cam in list(self.cameras.items()):
            try:
                cam.start()
            except Exception as exc:
                logger_module.logger.warning(
                        f"Skipping camera '{name}' because it could not start: {exc}"
                )
                del self.cameras[name]
                failed.append(name)
        return failed

    def get_jpeg_with_timestamp(self, name: str):
        """
        Retrieve latest cached JPEG bytes + capture timestamp.
        """

        if name not in self.cameras:

            raise KeyError(
                    f"Unknown camera '{name}'"
            )

        return self.cameras[name].get_jpeg_with_timestamp()

    def add_client(self, name: str):
        self.cameras[name].add_client()

    def remove_client(self, name: str):
        self.cameras[name].remove_client()

    def stop(self):
        """
        Stop all cameras.
        """

        for cam in self.cameras.values():

            cam.stop()
