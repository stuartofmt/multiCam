# multiCam 1.7 – change notes

What has changed since multiCam 1.6.0. Version 1.7 is in development: the current pre-release is 1.7.0-beta.2.

## At a glance

- **Newer OpenCV where the system allows it.** The Python packages are now chosen per Python version. On Raspberry Pi OS Trixie (Python 3.13) and other systems with Python 3.12 or later, multiCam installs OpenCV 5.
- **Bookworm is unchanged.** On Python 3.10 and 3.11, OpenCV stays below 4.12, so Bookworm keeps the numpy 1 that its Pi camera packages are built for.
- **Safer on the network** (beta.2). Viewing stays open to every machine, but only multiCam's own pages can change its settings, restart it or stop it, and stream passwords are hidden in the log and on the settings page. See [Access and security](README.md#access-and-security).

### What you need to do

- **Use DSF 3.7.1 or later.** multiCam 1.7 needs the Python package installer that comes with DSF 3.7.1. DWC also lets you install it on DSF 3.7.0 (the plugin is marked for DSF 3.7), but there the Python packages are likely to fail to install. On DSF 3.7.0, stay on multiCam 1.6.0.
- Otherwise nothing: install it over 1.6. The settings are kept.

## Python packages

- **One section per Python version.** The DWC plugin installs from a new `requirements1.txt`, which has one section each for Python 3.10, 3.11, 3.12, 3.13, and 3.14 and later. Only one section applies on a given system. Each section has its own version ranges, starting from the oldest release that works on that Python. pip and pipInstall2 both read the file.
- **OpenCV and numpy.**

  | Python | Typical system | OpenCV | numpy |
  | --- | --- | --- | --- |
  | 3.10 | – | 4.10.0.84 to below 4.12 | 1 or 2 |
  | 3.11 | Raspberry Pi OS Bookworm | 4.10.0.84 to below 4.12 | Raspberry Pi OS's numpy 1.24 is kept |
  | 3.12 and later | Raspberry Pi OS Trixie (3.13) | 4.10.0.84 to OpenCV 5 | Raspberry Pi OS's numpy 2 is kept |

- **Python version check at install.** `plugin.json` asks the installer for Python 3.10 or later (`--python>=3.10`), so an older Python is reported when the plugin is installed, not only when it starts.
- **Standalone.** The standalone launchers still install from `requirements.txt` for now.

## Security (beta.2)

- **Changes only from multiCam's own pages.** Saving settings, Restart and Terminate are refused when the request comes from a page at another address (another website, or a script on another page such as DWC). Viewing - the streams page, streams, snapshots, the settings and log pages - still works from any machine. See [Access and security](README.md#access-and-security).
- **No CORS header.** Other sites' scripts can no longer read multiCam's JSON (`/api/settings`, `/api/log`, ...) in a browser. Showing streams and snapshots in an `<img>` is not affected.
- **No more add-camera / start-camera API.** `POST /api/add-camera` and `POST /api/start-camera` are removed: they accepted any source, including files on the SBC, without the checks the settings page makes. Cameras are set up only from the settings.
- **Stream passwords are hidden.** A password in a STREAM URL (`user:password@`, or a query parameter such as `pwd=` or `token=`) is shown as `***` in the log and on the settings page. Saving the page with `***` keeps the saved password.
- **Streams can only use network protocols.** FFmpeg is limited to HTTP, HTTPS, RTSP, RTP, TCP, UDP and TLS, so a stream can't make it read files on the SBC.
- **Limits.** At most 32 streams are served at once, and the settings request is limited in size (32 cameras).

## Fixes (beta.2)

- A Pi camera that is configured but not connected is skipped with a warning; multiCam no longer stops at startup.
- A camera that can't start is no longer listed on the camera streams page.
- Cameras are set up directly at startup, instead of through multiCam's own web server after a fixed 2-second wait, which could fail on a slow SBC.
- Stopping or restarting no longer risks a crash while a network camera is waiting for a frame.
- A Pi camera recovers from a failed capture instead of freezing, and keeps a 180° rotation after its stream is restarted.
- If a restart fails, the cameras are started again.
- Shutting down with a signal (e.g. from DWC's plugin manager) releases the cameras.
- The settings page refuses camera names `api`, `static` and `streaming`, decimal `width`, `height` and `jpegresolution`, and `jpegresolution` above 100.
- Unknown camera or stream URLs now answer "404 Not Found".
- The log shows multiCam's version (read from `plugin.json`, which the standalone download now includes).
