import asyncio
import functools
import ipaddress
import logging
import os
import threading
import time
from typing import Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from defaults import (
    STATIC_DIR,
    DefaultCameraSettings,
    SETTING_LIMITS,
)
from multi_camera import MultiCameraManager
import logger_module
from settings_config import (
    LOG_LEVELS,
    load_settings,
    read_camera_config,
    read_log_level,
    read_port,
    redact_source,
    restore_sources,
    validate_port,
    settings_schema,
    validate_cameras,
    write_camera_config,
)


# ============================================================
# Pydantic Models
# ============================================================


class CameraConfig(BaseModel):
    name: str
    source: str | int
    cameratype: str
    fps: Optional[float] = None
    # USB only: rate requested from the device, when it differs from the served fps.
    capturefps: Optional[float] = None
    width: Optional[int] = None
    height: Optional[int] = None
    # Any angle: it is rounded to a quarter turn
    rotate: float = 0
    jpegresolution: int = 95
    format: Optional[str] = None
    # URL path segments: /<camera name>/<streamname> and /<camera name>/<snapshotname>
    streamname: str = DefaultCameraSettings.streamname.value
    snapshotname: str = DefaultCameraSettings.snapshotname.value
    # Controls applied when the camera starts: libcamera ones for a Pi camera, OpenCV ones for a USB camera on Windows.
    controls: Optional[dict] = None

    @model_validator(mode="after")
    def validate_camera_type_settings(self):
        camera_type = self.cameratype.upper()
        if camera_type in {"USB", "PICAMERA"}:
            missing = [
                field for field in ("fps", "width", "height")
                if getattr(self, field) is None
            ]
            if missing:
                raise ValueError(
                    f"{camera_type} cameras require: {', '.join(missing)}"
                )
        elif camera_type == "STREAM":
            self.fps = self.fps or DefaultCameraSettings.fps.value
            self.width = None
            self.height = None
        else:
            raise ValueError(f"Unsupported camera type: {self.cameratype}")
        return self


# ============================================================
# Streaming Settings
# ============================================================

SNAPSHOT_TIMEOUT_SEC = 3.0
# How long a stream waits for a new frame before checking whether its client is still connected
FRAME_WAIT_SEC = 0.5
# Most streams served at once (all cameras together): each holds a connection and sends every frame
MAX_STREAM_CLIENTS = 32

# Limits of what POST requests may send (the settings page sends far less)
MAX_BODY_BYTES = 64 * 1024
MAX_CAMERAS = 32
MAX_NAME_LENGTH = 64
MAX_SOURCE_LENGTH = 2048
MAX_VALUES = 32

# ============================================================
# FastAPI App
# ============================================================

# No API documentation pages (/docs, /redoc, /openapi.json): the settings page is the way to use the API
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# ------------------------------------------------------------
# Who can use what
#
# Viewing is open to every machine: the camera streams page, the streams and snapshots (/<camera>/<streamname>,
# /<camera>/<snapshotname>, /streaming/<camera>), and the settings and log pages. Other pages - DWC, a dashboard -
# can show the streams and snapshots in an <img>: that needs no CORS.
#
# There is deliberately no CORS (Cross-Origin Resource Sharing) header, so a script on a page from another address
# can't read multiCam's JSON (/api/settings, /api/log, ...) in a visitor's browser.
#
# Requests that change something (POST: save settings, restart, terminate) are only accepted from multiCam's own
# pages: a browser names the page a request comes from in its Origin header, and that must be the address the
# request was sent to (Host - or X-Forwarded-Host, behind a reverse proxy). This stops another website, opened in a
# browser on the network, from changing multiCam. A request with no Origin header (curl, scripts) is accepted.
#
# The address must also be a local one (see local_host): an IP address, or a name only the local network knows.
# Otherwise a website could point its own public name at multiCam's address (DNS rebinding) - its pages would then
# be at the address the request was sent to, and pass the check above.
# ------------------------------------------------------------

# Methods that only read
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _address(netloc, scheme="http"):
    """host:port in lower case, without the scheme's default port, for comparing addresses."""
    netloc = netloc.strip().lower()
    default_port = {"http": ":80", "https": ":443"}.get(scheme, "")
    if default_port and netloc.endswith(default_port):
        netloc = netloc[:-len(default_port)]
    return netloc


# Name endings that only a local network uses (no public website can have them): mDNS (.local), home routers and
# private DNS. A name with no dot at all (e.g. "raspberrypi") is local too.
LOCAL_NAME_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".intranet", ".private",
                       ".corp")


def local_host(netloc):
    """True if a Host header names this machine as only the local network can: an IP address, localhost, a name
    with no dot, or one ending in a LOCAL_NAME_SUFFIXES ending."""
    try:
        host = urlsplit("//" + netloc.strip()).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return "." not in host or host == "localhost" or host.endswith(LOCAL_NAME_SUFFIXES)


def same_origin(request: Request):
    """True if the request has no Origin header, or comes from a page at the address it was sent to."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if not parts.netloc:   # "null": a sandboxed page or a local file
        return False
    if not local_host(request.headers.get("host", "")):
        return False
    origin_address = _address(parts.netloc, parts.scheme)
    targets = [request.headers.get("host", "")]
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        targets.append(forwarded.split(",")[0])
    return any(origin_address == _address(target, parts.scheme) for target in targets if target)


@app.middleware("http")
async def only_own_pages_change(request: Request, call_next):
    """Refuse a request that changes something (not GET) if it comes from a page at another address."""
    if request.method not in SAFE_METHODS and not same_origin(request):
        logger_module.logger.warning(
            f"Refused {request.method} {request.url.path} from a page at {request.headers.get('origin')}"
            f" (to {request.headers.get('host')}) - only multiCam's own pages, opened at its IP address or a local"
            f" network name, can change it"
        )
        return JSONResponse(
            {"status": "error", "message": "Only multiCam's own pages can do this - open it at its IP address or a"
                                           " local network name"}, status_code=403
        )
    return await call_next(request)



@app.middleware("http")
async def limit_body_size(request: Request, call_next):
    """Refuse a request body larger than MAX_BODY_BYTES (by its Content-Length) before it is read."""
    try:
        length = int(request.headers.get("content-length", 0))
    except ValueError:
        return JSONResponse({"status": "error", "message": "Invalid Content-Length"}, status_code=400)
    if length > MAX_BODY_BYTES:
        return JSONResponse({"status": "error", "message": "Request too large"}, status_code=413)
    return await call_next(request)


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    response = await call_next(request)

    if request.url.path.startswith("/static/assets/"):
        # Built UI files have a content hash in their name, so they never change.
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.url.path in ("/", "/index", "/settings", "/log") or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"

    return response


# ============================================================
# Camera Manager
# ============================================================

manager = MultiCameraManager()

# camera name -> {"stream": streamname, "snapshot": snapshotname}
camera_urls = {}


def add_camera(settings):
    """
    Register a camera from its settings (as configure_cameras makes them); start_cameras starts it.
    Raises ValueError if the settings are not valid.
    """
    config = CameraConfig(**settings)
    manager.add_camera(
        name=config.name,
        source=config.source,
        fps=config.fps,
        capturefps=config.capturefps,
        width=config.width,
        height=config.height,
        rotate=config.rotate,
        jpegresolution=config.jpegresolution,
        cameratype=config.cameratype,
        format=config.format,
        controls=config.controls,
    )
    camera_urls[config.name] = {
        "stream": config.streamname,
        "snapshot": config.snapshotname,
    }


def start_cameras():
    """Start the cameras. One that can not start is dropped: it is not listed or served."""
    for name in manager.start():
        camera_urls.pop(name, None)
    # The cameras are running: the settings page waits for this after a restart
    settings_state["cameras_started"] = True


def stop_cameras():
    """Stop every camera, releasing its device (e.g. before multiCam restarts itself)."""
    manager.stop()


# When this run of multiCam started: the settings page sees it change once a restart has finished.
STARTED_AT = time.time()
# Restarts multiCam (set by multiCam.py, see set_restart_handler); None until then.
_restart_handler = None
# Set once a restart or terminate has been asked for: a second request does not start another one.
_exit_requested = threading.Event()


def _run_exit_handler(handler, action):
    """
    Run the restart or terminate handler (in a timer thread). They stop the cameras and do not return; if one
    fails, the cameras are started again and another request is allowed.
    """
    try:
        handler()
    except BaseException as e:
        logger_module.logger.error(f"Could not {action} multiCam: {e} - starting the cameras again")
        try:
            start_cameras()
        finally:
            _exit_requested.clear()
# Seconds between answering /api/restart and restarting, so the answer reaches the page first.
RESTART_DELAY_SEC = 0.5


def set_restart_handler(handler):
    global _restart_handler
    _restart_handler = handler


# Ends multiCam (set by multiCam.py, see set_terminate_handler); None until then.
_terminate_handler = None
# DSF installs plugins here: as the plugin, DWC's plugin manager starts and stops multiCam - no Terminate button
DSF_PLUGIN_DIR = "/opt/dsf/plugins/"


def set_terminate_handler(handler):
    global _terminate_handler
    _terminate_handler = handler


def running_as_plugin():
    """True if DSF installed this copy of multiCam as its plugin."""
    return os.path.realpath(__file__).startswith(DSF_PLUGIN_DIR)


# Filled in by set_settings_state once the cameras are configured at startup.
settings_state = {
    "config_file": None,
    # What each detected camera supports (see get_config.get_device_capabilities)
    "capabilities": {"USB": {}, "PICAMERA": {}},
    # Values each camera runs with (see get_config.get_effective_settings)
    "effective": {},
    # Port the web interface is running on
    "port": None,
    # The config file was saved since startup, so the running cameras don't match it.
    "restart_required": False,
    # start_cameras has run: the cameras are added and started (the web server answers a little before that)
    "cameras_started": False,
    # Linux: {"/dev/videoN": stable name} of the detected USB cameras (see get_config.usb_stable_names)
    "usb_stable_names": {},
}


def set_settings_state(config_file, capabilities, effective, port, usb_stable_names=None):
    settings_state["config_file"] = config_file
    settings_state["usb_stable_names"] = usb_stable_names or {}
    settings_state["port"] = port
    settings_state["capabilities"] = capabilities
    settings_state["effective"] = effective


app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static",
)

# ============================================================
# Routes
# ============================================================


@app.get("/")
@app.get("/index")
async def root():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/settings")
async def settings_page():
    return FileResponse(STATIC_DIR / "settings.html")


@app.get("/log")
async def log_page():
    return FileResponse(STATIC_DIR / "log.html")


# The most of the logfile sent at once: the log page starts with the end of a long log, then follows it
LOG_CHUNK_BYTES = 512 * 1024


def current_logfile():
    """The file the log is being written to: the logfile, or the startup log until multiCam has switched to it
    (or if it could not). None if there is neither."""
    logger = getattr(logger_module, "logger", None)
    files = [h.baseFilename for h in getattr(logger, "handlers", []) if isinstance(h, logging.FileHandler)]
    return files[-1] if files else None


@app.get("/api/log")
async def get_log(offset: Optional[int] = None):
    """
    The log's text from byte offset on (at most LOG_CHUNK_BYTES), with the offset to ask for next time. With no
    offset, the end of the log. An offset past the end means the log was started again (multiCam restarted): it
    is then sent from the beginning, with "restarted": true.
    """
    path = current_logfile()
    if path is None or not os.path.isfile(path):
        return JSONResponse({"status": "error", "message": "There is no logfile yet"}, status_code=404)
    size = os.path.getsize(path)
    restarted = offset is not None and offset > size
    if offset is None:
        start = max(0, size - LOG_CHUNK_BYTES)
    elif restarted:
        start = 0
    else:
        start = max(0, offset)
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(LOG_CHUNK_BYTES)
    if len(data) == LOG_CHUNK_BYTES and b"\n" in data:
        # A full chunk: up to its last whole line, the rest next time
        data = data[:data.rfind(b"\n") + 1]
    end = start + len(data)   # where the next request carries on
    if offset is None and start > 0:
        # Started part way through: from the next whole line
        newline = data.find(b"\n")
        data = data[newline + 1:] if newline >= 0 else b""
    return {
        "status": "success",
        "path": path,
        "size": size,
        "offset": end,
        "truncated": offset is None and start > 0,   # the beginning of the log is not shown
        "restarted": restarted,
        "text": data.decode("utf-8", errors="replace"),
    }


@app.get("/api/log/download")
async def download_log():
    """The whole logfile, as a file to save."""
    path = current_logfile()
    if path is None or not os.path.isfile(path):
        return JSONResponse({"status": "error", "message": "There is no logfile yet"}, status_code=404)
    return FileResponse(path, media_type="text/plain", filename=os.path.basename(path))


@app.get("/api/settings")
async def get_settings():
    config_file = settings_state["config_file"]
    if config_file is None:
        return JSONResponse({"status": "error", "message": "Settings are not available yet"}, status_code=503)
    try:
        cameras = read_camera_config(config_file)
        # A stream URL's password is not sent to the page; save_settings puts it back
        for camera in cameras:
            camera["source"] = redact_source(camera["source"])
            # A USB camera saved as /dev/videoN is shown by its stable name, which the page then saves: from then on
            # it is found wherever it is plugged in (or, by its USB port, whatever order the cameras are found in)
            if camera["cameratype"] == "USB":
                camera["source"] = settings_state["usb_stable_names"].get(camera["source"], camera["source"])
        log_level = read_log_level(config_file)
        port = read_port(config_file)
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"Could not read {config_file}: {e}"}, status_code=500)
    return {
        "status": "success",
        "config_file": str(config_file),
        "cameras": cameras,
        "log_level": log_level,
        # port as set in the file (0 = pick a free port) and the port actually in use
        "port": port,
        "port_in_use": settings_state["port"],
        "capabilities": settings_state["capabilities"],
        # Only running cameras have effective values (ones that could not start are removed from the manager).
        "effective": {
            name: values for name, values in settings_state["effective"].items()
            if name in manager.cameras
        },
        "schema": settings_schema(),
        "setting_limits": SETTING_LIMITS,
        "restart_required": settings_state["restart_required"],
        "started_at": STARTED_AT,
        "cameras_started": settings_state["cameras_started"],
        # As the plugin there is no Terminate button - DWC's plugin manager stops it
        "plugin": running_as_plugin(),
    }


class SettingsCamera(BaseModel):
    name: str = Field(max_length=MAX_NAME_LENGTH)
    cameratype: str = Field(max_length=MAX_NAME_LENGTH)
    source: str = Field(max_length=MAX_SOURCE_LENGTH)
    values: dict[str, str | int | float | None] = Field(default={}, max_length=MAX_VALUES)


class SettingsRequest(BaseModel):
    cameras: list[SettingsCamera] = Field(max_length=MAX_CAMERAS)
    # None leaves the log level unchanged.
    log_level: Optional[str] = None
    # None leaves the port unchanged; 0 picks a free port.
    port: Optional[int] = None


@app.post("/api/settings")
async def save_settings(request: SettingsRequest):
    config_file = settings_state["config_file"]
    if config_file is None:
        return JSONResponse({"status": "error", "message": "Settings are not available yet"}, status_code=503)

    cameras = [camera.model_dump() for camera in request.cameras]
    try:
        # The page shows stream URLs without their secrets (see get_settings): put the saved ones back
        restore_errors = restore_sources(cameras, load_settings(config_file)["cameras"])
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"Could not read {config_file}: {e}"}, status_code=500)
    cameras, errors = validate_cameras(cameras)
    errors = restore_errors + errors
    log_level = request.log_level.upper() if request.log_level else None
    if log_level is not None and log_level not in LOG_LEVELS:
        errors.append(f"Log level must be one of {', '.join(LOG_LEVELS)}")
    if request.port is not None:
        port_error = validate_port(request.port)
        if port_error:
            errors.append(port_error)
    if errors:
        return JSONResponse({"status": "error", "errors": errors}, status_code=400)

    try:
        write_camera_config(config_file, cameras, log_level, request.port)
    except Exception as e:
        logger_module.logger.error(f"Could not save {config_file}: {e}")
        return JSONResponse({"status": "error", "message": f"Could not save {config_file}: {e}"}, status_code=500)

    settings_state["restart_required"] = True
    logger_module.logger.info(f"Camera settings saved to {config_file}")
    return {"status": "success"}


@app.post("/api/restart")
async def restart():
    """
    Restart multiCam to apply saved settings. Answers first, with the port the new run will listen on (the
    configured one, else the one in use now - with port 0 a free one is picked again, normally the same), then
    restarts.
    """
    if _restart_handler is None:
        return JSONResponse({"status": "error", "message": "Restarting is not available yet"}, status_code=503)
    port = settings_state["port"]
    try:
        port = read_port(settings_state["config_file"]) or port
    except Exception:
        pass
    if not _exit_requested.is_set():
        _exit_requested.set()
        logger_module.logger.info("Restart requested from the settings page")
        threading.Timer(RESTART_DELAY_SEC, _run_exit_handler, args=(_restart_handler, "restart")).start()
    return {"status": "success", "port": port}


@app.post("/api/terminate")
async def terminate():
    """End multiCam (the Terminate button) - not as the plugin, which DWC's plugin manager starts and stops."""
    if running_as_plugin():
        return JSONResponse({"status": "error", "message": "Running as a plugin - stop it from DWC's plugin manager"},
                            status_code=403)
    if _terminate_handler is None:
        return JSONResponse({"status": "error", "message": "Terminating is not available yet"}, status_code=503)
    if not _exit_requested.is_set():
        _exit_requested.set()
        logger_module.logger.info("Terminate requested from the settings page")
        # after this answer reaches the page
        threading.Timer(RESTART_DELAY_SEC, _run_exit_handler, args=(_terminate_handler, "terminate")).start()
    return {"status": "success", "message": "multiCam is stopping"}


@app.get("/api/cameras")
async def list_cameras():
    return {
        # Changes when multiCam restarts: the camera streams page then reconnects
        "started_at": STARTED_AT,
        "cameras": [
            {"name": name, **camera_urls[name]}
            for name in manager.cameras
        ]
    }


# ============================================================
# MJPEG Streaming
# ============================================================

# camera name -> asyncio.Event set when the camera stores its next frame (a new one is made for the frame after)
_frame_events = {}
# Streams being served now (see MAX_STREAM_CLIENTS)
_stream_clients = 0


def _frame_stored(camera_name):
    """Runs in the event loop after a camera stored a frame: wake whoever waits for it."""
    event = _frame_events.pop(camera_name, None)
    if event is not None:
        event.set()


def _frame_event(camera_name):
    """The event set when this camera's next frame is stored. Get it before reading the current frame, so a frame
    stored in between is not missed."""
    camera = manager.cameras[camera_name]
    if camera.frame_listener is None:
        loop = asyncio.get_running_loop()
        camera.frame_listener = functools.partial(loop.call_soon_threadsafe, _frame_stored, camera_name)
    return _frame_events.setdefault(camera_name, asyncio.Event())


async def _wait(event, timeout):
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except asyncio.TimeoutError:
        pass


async def mjpeg_generator(request: Request, camera_name: str):
    global _stream_clients
    if camera_name not in manager.cameras:
        return

    frame_count = 0
    last_timestamp = None

    # Capture threads only encode while at least one client is registered.
    manager.add_client(camera_name)
    _stream_clients += 1
    logger_module.logger.debug(f"Client connected: {camera_name}")
    try:
        while True:
            if await request.is_disconnected():
                logger_module.logger.debug(f"Client disconnected: {camera_name}")
                break

            try:
                # Capture threads already limit output to the camera fps; only send new frames.
                next_frame = _frame_event(camera_name)
                jpg_bytes, timestamp = manager.get_jpeg_with_timestamp(camera_name)

                if jpg_bytes is None or timestamp == last_timestamp:
                    await _wait(next_frame, FRAME_WAIT_SEC)
                    continue
                last_timestamp = timestamp

                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(jpg_bytes)).encode() + b"\r\n\r\n" +
                    jpg_bytes +
                    b"\r\n"
                )

                frame_count += 1
                if frame_count % 10000 == 0:  # periodic output
                    logger_module.logger.debug(f"[{camera_name}] Streamed {frame_count} frames")
            except Exception as e:
                logger_module.logger.error(f"Error in mjpeg_generator for {camera_name}: {e}")
                break
    finally:
        _stream_clients -= 1
        manager.remove_client(camera_name)


def not_found(message):
    return JSONResponse({"error": message}, status_code=404)


@app.get("/streaming/{camera_name}")
async def stream_camera(request: Request, camera_name: str):
    if camera_name not in manager.cameras:
        return not_found(f"Unknown camera '{camera_name}'")
    if _stream_clients >= MAX_STREAM_CLIENTS:
        return JSONResponse({"error": f"Too many streams open (at most {MAX_STREAM_CLIENTS})"}, status_code=503)

    return StreamingResponse(
        mjpeg_generator(request, camera_name),
        media_type=(
            "multipart/x-mixed-replace;"
            " boundary=frame"
        ),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


async def camera_snapshot(camera_name: str):
    # The cached JPEG may be stale if nobody is streaming, so request a fresh one.
    requested_at = time.time()
    deadline = time.monotonic() + SNAPSHOT_TIMEOUT_SEC
    manager.add_client(camera_name)
    try:
        while True:
            next_frame = _frame_event(camera_name)
            jpg_bytes, timestamp = manager.get_jpeg_with_timestamp(camera_name)
            if jpg_bytes is not None and timestamp >= requested_at:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await _wait(next_frame, remaining)
    finally:
        manager.remove_client(camera_name)

    if jpg_bytes is None:
        return JSONResponse({"error": f"Camera '{camera_name}' has no valid captured frame"}, status_code=503)

    return Response(content=jpg_bytes, media_type="image/jpeg")


# Declared last so fixed paths such as /api/cameras and /streaming/<camera> match first.
@app.get("/{camera_name}/{endpoint}")
async def camera_endpoint(request: Request, camera_name: str, endpoint: str):
    if camera_name not in manager.cameras:
        return not_found(f"Unknown camera '{camera_name}'")

    urls = camera_urls[camera_name]
    if endpoint == urls["stream"]:
        return await stream_camera(request, camera_name)
    if endpoint == urls["snapshot"]:
        return await camera_snapshot(camera_name)
    return not_found(f"Unknown endpoint '{endpoint}' for camera '{camera_name}'")
