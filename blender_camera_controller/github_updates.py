###############################################################################
# Camera Controller - Updates from the public GitHub releases
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Check https://github.com/Wanderson-Magalhaes/camera-controller-addon for a newer release.

From 2.8.0 the add-on finds its own updates again, only when Blender's
"Allow Online Access" is on (Preferences > System > Network):

* once per Blender session, a few seconds after the add-on starts, and
* when the user clicks Check for Updates.

A newer release is downloaded to a temporary folder, its SHA-256 is checked
against the release's ``SHA256SUMS.txt``, and it is handed to update_manager,
which shows the usual Install / Discard box. Nothing is installed without a click.

Release assets (made by the public repository's release workflow):
``blender_camera_controller-<version>-<platform>.zip`` (full add-on with the native
streaming engine for that platform: Windows, macOS),
``blender_camera_controller-<version>-linux-mjpeg-only.zip`` (full add-on without an engine, for
Linux, where H.264 is not offered), ``blender_camera_controller_light-<version>.zip``.

Network and disk work runs in a worker thread; bpy is touched only from the
main-thread timer. This file is identical in both editions.
"""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

GITHUB_REPOSITORY = "Wanderson-Magalhaes/camera-controller-addon"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPOSITORY}/releases"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases/latest"
CHECKSUMS_ASSET = "SHA256SUMS.txt"
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
REQUEST_TIMEOUT_S = 15
STARTUP_DELAY_S = 12.0
# In Blender 4.2 to 5.0 (Python 3.11), Python work in a second thread can close Blender when any
# add-on runs an operator under ``temp_override``, so the check runs in its own process there.
CHECK_IN_PROCESS = sys.version_info < (3, 12)

STATE_IDLE = "IDLE"
STATE_DISABLED = "DISABLED"
STATE_CHECKING = "CHECKING"
STATE_UP_TO_DATE = "UP_TO_DATE"
STATE_AVAILABLE = "AVAILABLE"
STATE_ERROR = "ERROR"

_PACKAGE = __package__ or "blender_camera_controller"
if __name__ == "__main__":  # the check process, see _start_process
    _PACKAGE = sys.argv[1]
EDITION_ID = "blender_camera_controller_light" if _PACKAGE.endswith("_light") else "blender_camera_controller"
WORKSPACE_ROOT = Path(tempfile.gettempdir()) / (
    "blender-camera-controller-light-updates" if EDITION_ID.endswith("_light") else "blender-camera-controller-updates"
)

_state = {"state": STATE_IDLE, "message": "", "checked_at": 0.0, "latest": ""}
_lock = threading.Lock()
_worker = None
_result = None
_startup_scheduled = False
_current_version = ()
_on_downloaded = None
_done_listeners = []  # called once with (state, message, latest) when the running check ends


# --------------------------------------------------------------------------- pure helpers

def parse_version(text: str) -> tuple[int, ...]:
    text = text.strip().lstrip("vV")
    parts = []
    for piece in text.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def platform_tag(system: str | None = None, machine: str | None = None) -> str:
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    arch = "arm64" if machine in ("arm64", "aarch64", "armv8", "armv8l") else "x64"
    if system.startswith("win"):
        return f"windows-{arch}"
    if system == "darwin":
        return f"macos-{arch}"
    return f"linux-{arch}"


LINUX_MJPEG_ONLY = "linux-mjpeg-only"


def candidate_asset_names(edition_id: str, version: str, platform_name: str) -> list[str]:
    """Preferred asset first: the full add-on with this platform's engine, then without one."""
    if edition_id.endswith("_light"):
        return [f"{edition_id}-{version}.zip"]
    # This system's package first. On Linux there is none: the MJPEG-only package is the one.
    # It also stands in on any system whose package is missing from a release, and the bare name
    # is what releases before the MJPEG-only name used.
    return [
        f"{edition_id}-{version}-{platform_name}.zip",
        f"{edition_id}-{version}-{LINUX_MJPEG_ONLY}.zip",
        f"{edition_id}-{version}.zip",
    ]


def pick_asset(release: dict, edition_id: str, platform_name: str):
    """``(version, package_asset, checksums_asset)`` from a GitHub release JSON, or None."""
    version = ".".join(str(n) for n in parse_version(str(release.get("tag_name", ""))))
    if not version:
        return None
    assets = {a.get("name"): a for a in release.get("assets", []) if isinstance(a, dict)}
    for name in candidate_asset_names(edition_id, version, platform_name):
        if name in assets:
            return version, assets[name], assets.get(CHECKSUMS_ASSET)
    return None


def parse_checksums(text: str) -> dict[str, str]:
    """``sha256sum`` format: ``<64 hex>  <file name>``."""
    sums = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and len(parts[0]) == 64:
            sums[parts[-1].lstrip("*")] = parts[0].lower()
    return sums


# --------------------------------------------------------------------------- network (worker thread)

def _request(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={
        "Accept": accept,
        "User-Agent": "camera-controller-addon-updater",
    })


def _download(url: str, limit: int) -> bytes:
    with urllib.request.urlopen(_request(url, "application/octet-stream"), timeout=REQUEST_TIMEOUT_S) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("download is larger than expected")
    return data


def check_and_download(current_version: tuple[int, ...]) -> dict:
    """Runs in the worker thread. Never touches bpy."""
    try:
        with urllib.request.urlopen(_request(LATEST_RELEASE_API, "application/vnd.github+json"),
                                    timeout=REQUEST_TIMEOUT_S) as response:
            release = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {"state": STATE_UP_TO_DATE, "message": "No release published yet.", "latest": ""}
        return {"state": STATE_ERROR, "message": f"GitHub answered {error.code}."}
    except Exception as error:
        return {"state": STATE_ERROR, "message": f"Could not reach GitHub: {error.__class__.__name__}."}

    picked = pick_asset(release, EDITION_ID, platform_tag())
    if picked is None:
        return {"state": STATE_ERROR, "message": "The latest release has no package for this add-on."}
    version, asset, checksums_asset = picked
    if parse_version(version) <= tuple(current_version):
        return {"state": STATE_UP_TO_DATE, "message": f"Up to date (v{'.'.join(map(str, current_version))}).",
                "latest": version}
    if checksums_asset is None:
        return {"state": STATE_ERROR, "message": "The release has no SHA256SUMS.txt; not downloading it."}
    try:
        expected = parse_checksums(_download(checksums_asset["browser_download_url"], 1024 * 1024).decode("utf-8"))
        name = asset["name"]
        if name not in expected:
            return {"state": STATE_ERROR, "message": f"{name} is missing from SHA256SUMS.txt."}
        package = _download(asset["browser_download_url"], MAX_PACKAGE_BYTES)
        if hashlib.sha256(package).hexdigest() != expected[name]:
            return {"state": STATE_ERROR, "message": "The downloaded package does not match its checksum."}
        WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix="github-", dir=WORKSPACE_ROOT))
        path = workspace / name
        path.write_bytes(package)
    except Exception as error:
        return {"state": STATE_ERROR, "message": f"Download failed: {error.__class__.__name__}."}
    return {"state": STATE_AVAILABLE, "message": f"Version {version} is ready to install.",
            "latest": version, "path": str(path), "workspace": str(workspace)}


# --------------------------------------------------------------------------- main thread

def online_access_allowed() -> bool:
    try:
        import bpy
        return bool(getattr(bpy.app, "online_access", False))
    except Exception:
        return False


def initialize(current_version: tuple[int, ...], on_downloaded) -> None:
    """``on_downloaded(path, workspace, version)`` hands the package to update_manager."""
    global _current_version, _on_downloaded
    _current_version = tuple(int(v) for v in current_version)
    _on_downloaded = on_downloaded


def schedule_startup_check() -> None:
    """Once per Blender session, shortly after the add-on starts."""
    global _startup_scheduled
    if _startup_scheduled:
        return
    _startup_scheduled = True
    try:
        import bpy
        bpy.app.timers.register(_startup_check, first_interval=STARTUP_DELAY_S)
    except Exception:
        pass


def _startup_check():
    # Skip when the user already checked by hand this session (an install may be running).
    if get_state()["state"] == STATE_IDLE:
        start_check(manual=False)
    return None


def start_check(manual: bool = True, on_done=None) -> bool:
    """Start a check in the background. False if online access is off.

    ``on_done(state, message, latest)`` runs on the main thread when the check ends; asking while
    a check is already running joins that check instead of starting another one.
    """
    global _worker, _result
    if not online_access_allowed():
        _set(STATE_DISABLED, "Turn on Allow Online Access (Preferences > System) to check GitHub.")
        return False
    if on_done is not None:
        _done_listeners.append(on_done)
    if _worker is not None and _worker.is_alive():
        return on_done is not None
    _set(STATE_CHECKING, "Checking GitHub for updates...")
    _result = None
    version = _current_version

    _worker = _start_process(version) if CHECK_IN_PROCESS else None
    if _worker is None:
        def run():
            global _result
            _result = check_and_download(version)

        _worker = threading.Thread(target=run, name="BCCGitHubUpdate", daemon=True)
        _worker.start()
    try:
        import bpy
        if not bpy.app.timers.is_registered(_poll):
            bpy.app.timers.register(_poll, first_interval=0.5)
    except Exception:
        pass
    return True


class _CheckProcess:
    """``check_and_download`` in Blender's own Python, outside Blender. Same use as a thread."""

    def __init__(self, process):
        self._process = process

    def is_alive(self) -> bool:
        global _result
        if self._process is None:
            return False
        if self._process.poll() is None:
            return True
        output = self._process.communicate()[0]
        self._process = None
        try:
            _result = json.loads(output.decode("utf-8").splitlines()[-1])
        except (ValueError, IndexError):
            _result = None
        return False


def _start_process(version):
    folder = Path(sys.prefix)
    if sys.platform == "win32":
        python = folder / "bin" / "python.exe"
    else:
        python = folder / "bin" / f"python{sys.version_info[0]}.{sys.version_info[1]}"
    if not python.is_file():
        return None
    command = [str(python), "-I", "-B", str(Path(__file__).resolve()), EDITION_ID,
               ".".join(map(str, version)), LATEST_RELEASE_API]
    try:
        return _CheckProcess(subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    except OSError:
        return None


def _poll():
    if _worker is not None and _worker.is_alive():
        return 0.5
    result = _result or {"state": STATE_ERROR, "message": "The update check stopped unexpectedly."}
    if result["state"] == STATE_AVAILABLE and _on_downloaded is not None:
        try:
            accepted = _on_downloaded(result["path"], result["workspace"], result["latest"])
        except Exception:
            accepted = False
        if not accepted:
            result = {"state": STATE_ERROR, "message": "Another update is in progress; try again later.",
                      "latest": result.get("latest", "")}
    _set(result["state"], result.get("message", ""), result.get("latest", ""))
    _redraw()
    listeners = list(_done_listeners)
    _done_listeners.clear()
    for listener in listeners:
        try:
            listener(result["state"], result.get("message", ""), result.get("latest", ""))
        except Exception:
            pass
    return None


def _set(state: str, message: str, latest: str = "") -> None:
    with _lock:
        _state.update(state=state, message=message, checked_at=time.time())
        if latest:
            _state["latest"] = latest
    _redraw()


def _redraw() -> None:
    try:
        import bpy
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
    except Exception:
        pass


def get_state() -> dict:
    with _lock:
        return dict(_state)


if __name__ == "__main__":
    LATEST_RELEASE_API = sys.argv[3]
    print(json.dumps(check_and_download(parse_version(sys.argv[2]))))
