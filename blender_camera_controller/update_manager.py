###############################################################################
# Camera Controller - Add-on Update Manager
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Installs the add-on updates the Camera Controller app sends over the local network.

Packages come only from the public GitHub releases (``github_updates``, SHA-256 verified). This
module holds a package until the user clicks Install, stops the add-on's server and native engine, installs the package with
Blender's own extension command in a separate process, reloads only this add-on and starts the
server again: Blender keeps running.
Blender's Python API is not thread-safe, so the foreground instance only polls with bpy.app.timers.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


WORKSPACE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

PHASE_IDLE = "IDLE"
PHASE_INSTALLING = "INSTALLING"
PHASE_RELOADING = "RELOADING"
PHASE_UPDATE_COMPLETED = "UPDATE_COMPLETED"
PHASE_PACKAGE_RECEIVED = "PACKAGE_RECEIVED"
PHASE_ERROR = "ERROR"


@dataclass
class UpdateJob:
    kind: str
    process: subprocess.Popen
    workspace: Path
    log_path: Path | None = None


@dataclass(frozen=True)
class ReceivedPackage:
    """A package the Android app sent over the local network, waiting for the user's confirmation."""

    package_path: Path
    workspace: Path
    version: str
    source: str


@dataclass
class RuntimeState:
    phase: str = PHASE_IDLE
    message: str = "Updates come from GitHub (Allow Online Access)."
    progress: float = 0.0
    job: UpdateJob | None = None
    received: ReceivedPackage | None = None


_runtime = RuntimeState()
_current_version: tuple[int, ...] = ()
_poll_timer_registered = False
_reload_timer_registered = False

# Set by the add-on: stops its server, streaming and native engine before installing (a running
# engine keeps its executable locked on Windows) and says whether the server was running; the
# server is started again with ``_restart_operator`` once the new version is loaded.
_stop_services = None
_restart_operator = ""
_restart_after_reload = False
_restart_streaming = False


def set_service_hooks(stop_services, restart_operator: str) -> None:
    global _stop_services, _restart_operator
    _stop_services = stop_services
    _restart_operator = restart_operator


_restart_attempts = 0


def _restart_streaming_after_reload():
    """Timer: camera streaming was on before the update, so turn it on again."""
    import sys

    package = __package__ or __name__.rpartition(".")[0]
    manager = sys.modules.get(f"{package}.streaming_manager")
    try:
        if manager is not None and not manager.is_streaming_running():
            manager.start_streaming()
            print("Camera Controller: Camera streaming started again after the update.")
    except Exception as error:
        print(f"Camera Controller: Could not start camera streaming again after the update: {error}")
    return None


def _restart_services_after_reload():
    """Timer: start the server again in the freshly loaded add-on.

    The old server may need a moment to release its port, so this retries for a few seconds;
    the operator reports a busy port instead of raising, hence the check of ``server_running``.
    """
    global _restart_attempts
    import sys

    import bpy

    _restart_attempts += 1
    package = __package__ or __name__.rpartition(".")[0]
    try:
        category, _, name = _restart_operator.partition(".")
        operator = getattr(getattr(bpy.ops, category), name)
        window_manager = bpy.context.window_manager
        window = window_manager.windows[0] if window_manager.windows else None
        from .utils import safe_temp_override
        with safe_temp_override(window=window):
            operator()
    except Exception as error:
        print(f"Camera Controller: Start Server after the update failed (attempt {_restart_attempts}): {error}")
    if getattr(sys.modules.get(package), "server_running", False):
        print("Camera Controller: Server started again after the update.")
        if _restart_streaming:
            bpy.app.timers.register(_restart_streaming_after_reload, first_interval=1.0)
        return None
    if _restart_attempts >= 10:
        print("Camera Controller: Could not start the server again after the update; click Start Server.")
        return None
    return 1.0


def parse_numeric_version(version: str) -> tuple[int, ...]:
    """Mirror the Android comparison: numeric components only, padded by caller."""
    if not isinstance(version, str):
        raise ValueError("Version must be a string.")
    parts: list[int] = []
    for token in version.split(":", 1)[0].split("."):
        if token.isdigit():
            parts.append(int(token))
    if not parts:
        raise ValueError(f"Version has no numeric component: {version!r}")
    return tuple(parts)


def compare_versions(left: str | tuple[int, ...], right: str | tuple[int, ...]) -> int:
    left_parts = parse_numeric_version(left) if isinstance(left, str) else left
    right_parts = parse_numeric_version(right) if isinstance(right, str) else right
    max_length = max(len(left_parts), len(right_parts))
    for index in range(max_length):
        left_value = left_parts[index] if index < len(left_parts) else 0
        right_value = right_parts[index] if index < len(right_parts) else 0
        if left_value != right_value:
            return 1 if left_value > right_value else -1
    return 0


def is_newer_version(candidate: str, installed: str | tuple[int, ...]) -> bool:
    """Accept every numerically newer add-on release, including patch updates."""
    return compare_versions(candidate, installed) > 0


UPDATE_KIND_OPTIONAL = "optional"
UPDATE_KIND_REQUIRED = "required"


def update_kind(candidate: str, installed: str | tuple[int, ...]) -> str:
    """The app connects to any add-on of its own X.Y, so a newer patch is optional; a new X.Y is required."""
    candidate_parts = parse_numeric_version(candidate) + (0, 0)
    installed_parts = (parse_numeric_version(installed) if isinstance(installed, str) else tuple(installed)) + (0, 0)
    return UPDATE_KIND_OPTIONAL if candidate_parts[:2] == installed_parts[:2] else UPDATE_KIND_REQUIRED


def _safe_error_message(error: Exception | str) -> str:
    message = str(error).replace("\n", " ").replace("\r", " ").strip()
    return message[:500] or "An unknown error occurred."


def _blender_subprocess_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


def _cleanup_old_workspaces() -> None:
    # github_updates.WORKSPACE_ROOT: downloaded packages live under the same temp folder.
    root = Path(tempfile.gettempdir()) / "blender-camera-controller-updates"
    if not root.is_dir():
        return
    cutoff = time.time() - WORKSPACE_MAX_AGE_SECONDS
    for child in root.iterdir():
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _refresh_update_ui() -> None:
    """Redraw every visible update surface safely."""
    try:
        import bpy

        for window in bpy.context.window_manager.windows:
            screen = getattr(window, "screen", None)
            if screen is None:
                continue
            for area in screen.areas:
                if area.type in {"VIEW_3D", "PROPERTIES"}:
                    area.tag_redraw()
    except Exception:
        # A timer can outlive a window while Blender is shutting down.
        pass


def _set_error(message: str) -> None:
    _runtime.phase = PHASE_ERROR
    _runtime.message = message
    _runtime.progress = 0.0
    _runtime.job = None
    _refresh_update_ui()


def _ensure_poll_timer() -> None:
    global _poll_timer_registered
    if _poll_timer_registered:
        return
    import bpy

    bpy.app.timers.register(_poll_active_job, first_interval=0.2, persistent=True)
    _poll_timer_registered = True


def _read_log_tail(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        clean = line.strip()
        if clean and not clean.startswith("Blender "):
            return clean[:300]
    return ""


# Two short lines that fit the sidebar: the panel and the popup both show them.
RESTART_LINES = ("Update installed.", "Restart Blender to finish.")
RESTART_MESSAGE = " ".join(RESTART_LINES)


def _show_restart_popup() -> None:
    """Ask for a restart in a popup: the panel may be gone if the add-on could not register again."""
    try:
        import bpy

        def draw(menu, _context):
            menu.layout.label(text=RESTART_LINES[0], icon='CHECKMARK')
            menu.layout.label(text=RESTART_LINES[1], icon='FILE_REFRESH')

        window_manager = bpy.context.window_manager
        window = window_manager.windows[0] if window_manager.windows else None
        from .utils import safe_temp_override
        with safe_temp_override(window=window):
            window_manager.popup_menu(draw, title="Restart Blender", icon='INFO')
    except Exception as error:
        print(f"Camera Controller: Could not show the restart message: {error}")


def _reload_addon_package() -> None:
    """Reload only this add-on with the code the installer just wrote.

    ``bpy.ops.script.reload()`` reloads every script and Blender refuses it while any modal
    operator runs, including other add-ons' long-running ones. Disabling and enabling this
    package is not blocked by them.
    """
    import sys

    import addon_utils

    package = __package__ or __name__.rpartition(".")[0]
    addon_utils.disable(package, default_set=False)
    for name in [name for name in sys.modules if name == package or name.startswith(package + ".")]:
        sys.modules.pop(name, None)
    if addon_utils.enable(package, default_set=True, persistent=True) is None:
        raise RuntimeError(f"Blender could not enable {package} again")


def _reload_scripts_after_install():
    """Load the installed update after the CLI installer has completed."""
    global _reload_timer_registered, _restart_attempts
    _reload_timer_registered = False
    try:
        import bpy

        bpy.utils.refresh_script_paths()
        _reload_addon_package()
    except Exception as error:
        print(f"Camera Controller: The update was installed but could not be loaded: {_safe_error_message(error)}")
        _set_error(RESTART_MESSAGE)
        _show_restart_popup()
    else:
        _runtime.phase = PHASE_UPDATE_COMPLETED
        _runtime.progress = 1.0
        _runtime.message = "Update installed and add-on reloaded."
        _refresh_update_ui()
        print(f"Camera Controller: Update loaded; restart server: {_restart_after_reload and bool(_restart_operator)}.")
        if _restart_after_reload and _restart_operator:
            _restart_attempts = 0
            bpy.app.timers.register(_restart_services_after_reload, first_interval=0.5)
    return None


def _start_script_reload() -> None:
    global _reload_timer_registered
    import bpy

    _runtime.phase = PHASE_RELOADING
    _runtime.progress = 1.0
    _runtime.message = "Reloading the add-on scripts…"
    _refresh_update_ui()
    if not _reload_timer_registered:
        bpy.app.timers.register(_reload_scripts_after_install, first_interval=0.1)
        _reload_timer_registered = True


def _poll_active_job():
    global _poll_timer_registered
    job = _runtime.job
    if job is None:
        _poll_timer_registered = False
        return None

    if job.process.poll() is None:
        return 0.2

    _runtime.job = None
    if job.kind == "install":
        if job.process.returncode == 0:
            try:
                _start_script_reload()
            except Exception as error:
                _set_error(
                    "The update was installed, but Blender could not start the script reload: "
                    f"{_safe_error_message(error)}"
                )
        else:
            detail = _read_log_tail(job.log_path)
            _set_error(
                "Blender could not install the update"
                + (f": {detail}" if detail else f" (exit code {job.process.returncode}).")
            )

    _poll_timer_registered = False
    return None


def _addon_repository_id() -> str:
    import bpy

    package_path = Path(__file__).resolve()
    user_repositories = []
    for repository in bpy.context.preferences.extensions.repos:
        if getattr(repository, "source", None) != "USER":
            continue
        module = getattr(repository, "module", "")
        directory = getattr(repository, "directory", "")
        if not module:
            continue
        user_repositories.append(module)
        try:
            package_path.relative_to(Path(directory).resolve())
            return module
        except (OSError, ValueError):
            continue

    if "user_default" in user_repositories:
        return "user_default"
    if user_repositories:
        return user_repositories[0]
    raise RuntimeError("No writable Blender user extension repository is configured.")


def _start_cli_install(package_path: Path, workspace: Path) -> None:
    import bpy

    blender_binary = Path(bpy.app.binary_path)
    if not blender_binary.is_file():
        raise RuntimeError("Could not find the Blender executable for installation.")

    repository_id = _addon_repository_id()
    log_path = workspace / "install.log"
    command = [
        str(blender_binary),
        "--background",
        "--command",
        "extension",
        "install-file",
        str(package_path),
        "--repo",
        repository_id,
        "--enable",
    ]
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            command,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            **_blender_subprocess_kwargs(),
        )
    _runtime.phase = PHASE_INSTALLING
    _runtime.message = "Installing the update with Blender's extension command…"
    _runtime.job = UpdateJob(
        kind="install",
        process=process,
        workspace=workspace,
        log_path=log_path,
    )
    _refresh_update_ui()


def accept_received_package(package_path: str, workspace: str, version: str, source: str) -> bool:
    """Hold a package the app sent until the user installs or discards it. Main thread only."""
    received = ReceivedPackage(Path(package_path), Path(workspace), version, source)
    if _runtime.job is not None or _current_version and not is_newer_version(version, _current_version):
        shutil.rmtree(received.workspace, ignore_errors=True)
        return False
    discard_received_package(refresh=False)
    _runtime.received = received
    _runtime.phase = PHASE_PACKAGE_RECEIVED
    _runtime.progress = 0.0
    _runtime.message = (f"Version {version} downloaded from GitHub." if source == "GitHub"
                        else f"The Camera Controller app sent version {version}.")
    _refresh_update_ui()
    return True


def discard_received_package(*, refresh: bool = True) -> None:
    received, _runtime.received = _runtime.received, None
    if received is None:
        return
    shutil.rmtree(received.workspace, ignore_errors=True)
    if _runtime.phase == PHASE_PACKAGE_RECEIVED:
        _runtime.phase = PHASE_IDLE
        _runtime.message = "The add-on update sent by the app was discarded."
    if refresh:
        _refresh_update_ui()


def install_received_package() -> tuple[bool, str]:
    """Install the package the app sent with Blender's extension command, then reload scripts."""
    received = _runtime.received
    if received is None or not received.package_path.is_file():
        _runtime.received = None
        return False, "There is no add-on update from the app waiting to be installed."
    if _runtime.job is not None:
        return False, "An update operation is already running."
    _runtime.received = None
    global _restart_after_reload, _restart_streaming
    _restart_after_reload = _restart_streaming = False
    if _stop_services is not None:
        try:
            # The hook returns whether the server ran, or {"server": bool, "streaming": bool}.
            state = _stop_services()
            state = state if isinstance(state, dict) else {"server": bool(state)}
            _restart_after_reload = bool(state.get("server"))
            _restart_streaming = _restart_after_reload and bool(state.get("streaming"))
            print(f"Camera Controller: Stopped the server for the update (it was running: {_restart_after_reload}).")
        except Exception as error:
            print(f"Camera Controller: Could not stop the server before updating: {_safe_error_message(error)}")
    try:
        _start_cli_install(received.package_path, received.workspace)
        _ensure_poll_timer()
        return True, f"Installing version {received.version}."
    except Exception as error:
        shutil.rmtree(received.workspace, ignore_errors=True)
        _set_error(f"Could not start the update installation: {_safe_error_message(error)}")
        return False, _runtime.message


def initialize(current_version: tuple[int, ...]) -> None:
    """Called when the add-on registers."""
    global _current_version
    _current_version = tuple(int(value) for value in current_version)
    _cleanup_old_workspaces()
    _refresh_update_ui()


def shutdown() -> None:
    global _poll_timer_registered, _reload_timer_registered
    try:
        import bpy

        if _poll_timer_registered and bpy.app.timers.is_registered(_poll_active_job):
            bpy.app.timers.unregister(_poll_active_job)
        if _reload_timer_registered and bpy.app.timers.is_registered(_reload_scripts_after_install):
            bpy.app.timers.unregister(_reload_scripts_after_install)
    except Exception:
        pass
    _poll_timer_registered = False
    _reload_timer_registered = False

    if _runtime.job and _runtime.job.process.poll() is None:
        try:
            _runtime.job.process.terminate()
        except OSError:
            pass
    _runtime.job = None
    discard_received_package(refresh=False)


def get_ui_state() -> dict[str, Any]:
    received = _runtime.received
    return {
        "received_version": received.version if received else "",
        "received_source": received.source if received else "",
        "received_kind": update_kind(received.version, _current_version) if received else "",
        "phase": _runtime.phase,
        "message": _runtime.message,
        "progress": _runtime.progress,
    }


def is_busy_for_app_update() -> bool:
    """Whether a new package from the app must be refused. Read by the UDP receiver."""
    return _runtime.job is not None or _runtime.received is not None
