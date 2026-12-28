###############################################################################
# Camera Controller - Low-latency H.264 streaming (native engine)
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Runs the native Rust streaming engine ``bcc-streamer`` for the app's H.264 player.

The engine captures the camera area on the GPU, encodes it with the hardware H.264
encoder and sends ``bcc-udp-h264-v2`` datagrams (AES-256-GCM) to subscribed phones.
Everything is automatic: output size from the area and the phone's view, bitrate
from the size, encoder from the GPU. This module only finds the engine for this
system, starts it, forwards the capture area and the phones' subscriptions, and
reads its stats. When no engine exists for this system, H.264 is not offered and
the app plays MJPEG.

Engines ship inside the add-on as ``bin/<platform>/bcc-streamer[.exe]`` with
``<platform>`` one of windows-x64, windows-arm64, linux-x64, linux-arm64,
macos-x64, macos-arm64. This module never touches ``bpy``.
"""

from __future__ import annotations

import os
import platform
import select
import stat
import subprocess
import threading
import time

try:
    from . import quiet_threads, video_crypto
except ImportError:  # loaded by path in tests
    import importlib.util as _util
    _spec = _util.spec_from_file_location(
        "bcc_video_crypto", os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_crypto.py"))
    video_crypto = _util.module_from_spec(_spec)
    _spec.loader.exec_module(video_crypto)
    _spec = _util.spec_from_file_location(
        "bcc_quiet_threads", os.path.join(os.path.dirname(os.path.abspath(__file__)), "quiet_threads.py"))
    quiet_threads = _util.module_from_spec(_spec)
    _spec.loader.exec_module(quiet_threads)

PROTOCOL_ID = "bcc-udp-h264-v2"
SUBSCRIBER_TIMEOUT_S = 3.0


def _popen_flags():
    if platform.system() == "Windows":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


NATIVE_STREAMER_ENV = "BCC_STREAMER"


PLATFORMS = ("windows-x64", "windows-arm64", "linux-x64", "linux-arm64", "macos-x64", "macos-arm64")


def platform_tag(system: str | None = None, machine: str | None = None) -> str:
    """This computer's engine folder name, e.g. ``windows-x64`` or ``macos-arm64``."""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    arch = "arm64" if machine in ("arm64", "aarch64", "armv8", "armv8l") else "x64"
    if system.startswith("win"):
        return f"windows-{arch}"
    if system == "darwin":
        return f"macos-{arch}"
    return f"linux-{arch}"


def engine_path(platform_name: str | None = None, addon_dir: str | None = None) -> str:
    """Where the engine for ``platform_name`` lives inside the add-on (it may not exist)."""
    platform_name = platform_name or platform_tag()
    name = "bcc-streamer.exe" if platform_name.startswith("windows") else "bcc-streamer"
    addon_dir = addon_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(addon_dir, "bin", platform_name, name)


def find_native_streamer() -> str | None:
    """The engine for this system and architecture, ready to run, or None."""
    override = os.environ.get(NATIVE_STREAMER_ENV)
    if override and os.path.isfile(override):
        return override
    candidate = engine_path()
    if not os.path.isfile(candidate):
        return None
    if os.name != "nt":
        # Blender's extension installer extracts ZIPs without Unix permission bits.
        mode = os.stat(candidate).st_mode
        if not mode & stat.S_IXUSR:
            try:
                os.chmod(candidate, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                return None
    return candidate


def _has_output(pipe) -> bool:
    """Whether reading the pipe returns at once (data, or the end of the output)."""
    if os.name != "nt":
        return bool(select.select([pipe], [], [], 0)[0])
    import ctypes
    from ctypes import wintypes
    import msvcrt
    waiting = wintypes.DWORD(0)
    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                     ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    ok = peek(msvcrt.get_osfhandle(pipe.fileno()), None, 0, None, ctypes.byref(waiting), None)
    return not ok or waiting.value > 0


def _lines(pipe):
    """Lines of the engine's output. Never blocks in a read where that can close Blender."""
    if not quiet_threads.NEEDED:
        yield from pipe
        return
    pending = b""
    while True:
        while not _has_output(pipe):
            quiet_threads.sleep(0.5)  # the engine reports once a second
        quiet_threads.checkpoint()
        data = os.read(pipe.fileno(), 65536)
        if not data:
            return
        *lines, pending = (pending + data).split(b"\n")
        for line in lines:
            yield line.decode("utf-8", "replace")


class NativeStreamerProcess:
    """Same interface as :class:`H264UdpPublisher`, backed by the Rust process.

    The process captures the area itself (DXGI → GPU crop/scale/NV12 → Media
    Foundation hardware H.264), so frames never reach Python. This object only
    forwards the capture area and the phone's subscriptions, and reads stats.
    """

    is_native = True

    def __init__(self, executable: str, key: bytes, fps: int = 60, bitrate_kbps: int = 0, on_error=None):
        self.executable = executable
        self._key = key
        self.key_id = video_crypto.key_id(key)
        self.fps = max(1, int(fps))
        self.bitrate_kbps = int(bitrate_kbps or 0)
        self.encoder = "native"
        self.on_error = on_error
        self._proc = None
        self._lock = threading.Lock()
        self._area = None
        self._subscribers = {}
        self.stats = {"encoder": "native", "fps": 0.0, "encode_ms": 0.0, "kbps": 0.0, "width": 0, "height": 0,
                      "bitrate_kbps": 0, "restarts": 0, "to_screen_ms": 0.0, "to_screen_p95_ms": 0.0,
                      "phone_receive_to_render_ms": 0.0, "last_error": None, "events": []}
        self._client = {}

    def start(self):
        self._proc = subprocess.Popen(
            [self.executable], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, creationflags=_popen_flags(),
        )
        threading.Thread(target=self._read_loop, name="BCCNativeStreamer", daemon=True).start()
        # The key goes through the local pipe only, never over the network.
        self._send({"cmd": "configure", "fps": self.fps, "bitrate_kbps": self.bitrate_kbps, "max_long_edge": 1920,
                    "key": self._key.hex()})

    def stop(self):
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.stdin.write('{"cmd":"stop"}\n')
            proc.stdin.flush()
            proc.stdin.close()
        except Exception:
            pass
        try:
            if quiet_threads.NEEDED:
                deadline = time.monotonic() + 2.0
                while proc.poll() is None and time.monotonic() < deadline:
                    quiet_threads.sleep(0.02)
            proc.wait(timeout=0.0 if quiet_threads.NEEDED else 2.0)
        except Exception:
            proc.kill()

    def _send(self, obj: dict):
        import json
        proc = self._proc
        if proc is None:
            return
        with self._lock:
            try:
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
            except Exception as exc:
                self.stats["last_error"] = f"bcc-streamer input: {exc}"

    def _read_loop(self):
        with quiet_threads.worker():
            self._read_events()

    def _read_events(self):
        import json
        proc = self._proc
        if proc is None:
            return
        for line in _lines(proc.stdout):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("event")
            if kind == "ready":
                self.encoder = event.get("encoder") or "native"
            elif kind == "stats":
                client = event.pop("client", None)
                self._client = client if isinstance(client, dict) else {}
                event.pop("event", None)
                self.stats.update(event)
            elif kind == "error":
                self.stats["last_error"] = event.get("message")
                if self.on_error is not None:
                    try:
                        self.on_error(event.get("message"))
                    except Exception:
                        pass
        if self._proc is not None:  # exited on its own
            self.stats["last_error"] = self.stats.get("last_error") or f"bcc-streamer exited ({proc.poll()})"
            if self.on_error is not None:
                try:
                    self.on_error(self.stats["last_error"])
                except Exception:
                    pass

    def update_area(self, area: dict):
        try:
            area = {k: int(area[k]) for k in ("left", "top", "width", "height")}
        except (KeyError, TypeError, ValueError):
            return
        if area != self._area:
            self._area = area
            self._send({"cmd": "configure", "area": area})

    def handle_subscribe(self, client_ip: str, data: dict):
        try:
            port = int(data.get("port", 0))
        except (TypeError, ValueError):
            return
        if not 0 < port < 65536:
            return
        self._subscribers[(client_ip, port)] = time.monotonic()
        message = {"cmd": "subscribe", "ip": client_ip, "port": port}
        for key in ("w", "h", "fit", "need_keyframe", "stats"):
            if key in data:
                message[key] = data[key]
        self._send(message)

    def handle_unsubscribe(self, client_ip: str, data: dict):
        try:
            port = int(data.get("port", 0))
        except (TypeError, ValueError):
            return
        self._subscribers.pop((client_ip, port), None)
        self._send({"cmd": "unsubscribe", "ip": client_ip, "port": port})

    def has_subscribers(self) -> bool:
        now = time.monotonic()
        for addr in [a for a, seen in self._subscribers.items() if now - seen > SUBSCRIBER_TIMEOUT_S]:
            self._subscribers.pop(addr, None)
        return bool(self._subscribers)

    def client_geometry(self):
        return None  # the process applies the crop policy itself

    def subscriber_stats(self) -> dict:
        return dict(self._client)

    def submit_frame(self, frame, colorspace: str):
        pass  # the process captures by itself

    def capability(self) -> dict:
        return {"protocol": PROTOCOL_ID, "codec": "h264", "encoder": f"native: {self.encoder}",
                "key_id": self.key_id}
