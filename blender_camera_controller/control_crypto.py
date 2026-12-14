###############################################################################
# Camera Controller - Encrypted control channel
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""AES-256-GCM envelope for the JSON control/motion datagrams.

Datagram: ``"BC" | version u8 (1) | direction u8 | epoch u32 | counter u64`` (16
bytes, authenticated) followed by the sealed JSON and its 16-byte tag.

* Key: ``derive(session_key, "bcc-control-v1")``. The session key reaches the
  phone only through the QR code; the video uses the key itself, so the two
  channels never share a key.
* Nonce: ``epoch | counter``. ``epoch`` is random per sender (app connection or
  add-on server session), ``counter`` grows by one per datagram.
* Replay: each (epoch, counter) is accepted once; a 64-wide window per epoch
  tolerates UDP reordering. A captured command sent again is dropped.

No ``bpy`` here: used from the UDP thread and from senders on any thread.
"""

from __future__ import annotations

import os
import struct
import threading
import time
from collections import OrderedDict

try:
    from . import video_crypto
except ImportError:  # loaded by path in tests
    import importlib.util as _util
    _spec = _util.spec_from_file_location(
        "bcc_video_crypto_for_control", os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_crypto.py"))
    video_crypto = _util.module_from_spec(_spec)
    _spec.loader.exec_module(video_crypto)

MAGIC = b"BC"
VERSION = 1
DIRECTION_APP_TO_ADDON = 1
DIRECTION_ADDON_TO_APP = 2
HEADER = struct.Struct("!2sBBIQ")
REPLAY_WINDOW = 64
SECURE_CLIENT_HOLD_S = 10.0


def is_sealed(data: bytes) -> bool:
    return len(data) >= HEADER.size + video_crypto.TAG_SIZE and data[:2] == MAGIC


class ReplayGuard:
    """Accept each (epoch, counter) once; per-epoch sliding window."""

    def __init__(self, window: int = REPLAY_WINDOW, max_epochs: int = 16):
        self.window = window
        self.max_epochs = max_epochs
        self._epochs: OrderedDict[int, list] = OrderedDict()  # epoch -> [highest, bitmap]

    def check_and_mark(self, epoch: int, counter: int) -> bool:
        state = self._epochs.get(epoch)
        if state is None:
            self._epochs[epoch] = [counter, 1]
            while len(self._epochs) > self.max_epochs:
                self._epochs.popitem(last=False)
            return True
        self._epochs.move_to_end(epoch)
        highest, bitmap = state
        if counter > highest:
            shift = counter - highest
            bitmap = ((bitmap << shift) | 1) & ((1 << self.window) - 1) if shift < self.window else 1
            state[0], state[1] = counter, bitmap
            return True
        offset = highest - counter
        if offset >= self.window:
            return False
        if bitmap & (1 << offset):
            return False
        state[1] = bitmap | (1 << offset)
        return True


class ControlCipher:
    """One direction pair: seals what this side sends, opens what the peer sends."""

    def __init__(self, session_key: bytes, send_direction: int):
        self._cipher = video_crypto.AesGcm(video_crypto.derive(session_key, "bcc-control-v1"))
        self.send_direction = send_direction
        self.receive_direction = DIRECTION_ADDON_TO_APP if send_direction == DIRECTION_APP_TO_ADDON else DIRECTION_APP_TO_ADDON
        self.epoch = int.from_bytes(os.urandom(4), "big")
        self._counter = 0
        self._lock = threading.Lock()
        self._replay = ReplayGuard()

    @staticmethod
    def _nonce(epoch: int, counter: int) -> bytes:
        return epoch.to_bytes(4, "big") + counter.to_bytes(8, "big")

    def seal(self, plaintext: bytes, epoch: int | None = None, counter: int | None = None) -> bytes:
        """``epoch``/``counter`` are for test vectors only."""
        with self._lock:
            if counter is None:
                self._counter += 1
                counter = self._counter
            epoch = self.epoch if epoch is None else epoch
            header = HEADER.pack(MAGIC, VERSION, self.send_direction, epoch, counter)
            return header + self._cipher.seal(self._nonce(epoch, counter), plaintext, header)

    def open(self, datagram: bytes) -> bytes | None:
        """Plaintext, or None if the datagram is forged, altered, replayed or from our own direction."""
        if not is_sealed(datagram):
            return None
        magic, version, direction, epoch, counter = HEADER.unpack_from(datagram)
        if version != VERSION or direction != self.receive_direction:
            return None
        header = datagram[:HEADER.size]
        with self._lock:
            plaintext = self._cipher.open(self._nonce(epoch, counter), datagram[HEADER.size:], header)
            if plaintext is None or not self._replay.check_and_mark(epoch, counter):
                return None
        return plaintext


class AddonControlSession:
    """Add-on side policy for one UDP server session.

    * A sealed datagram that opens marks its sender as a secure client. Several paired
      phones can be connected at once: each one is remembered by its address.
    * Plaintext is refused while any secure client was seen in the last 10 s, or
      always when ``require_secure`` is set.
    * Replies to a secure client are sealed; replies to a plaintext (older) app stay
      plaintext.
    """

    def __init__(self, session_key: bytes, require_secure: bool = False):
        self.cipher = ControlCipher(session_key, DIRECTION_ADDON_TO_APP)
        self.require_secure = bool(require_secure)
        self.secure_peers: dict = {}  # address -> time it last sent a sealed datagram
        self.secure_addr = None  # the most recent secure client (shown in the panel)
        self.rejected = 0
        self._lock = threading.Lock()

    def _recent_peers(self) -> dict:
        now = time.monotonic()
        with self._lock:
            for addr in [a for a, seen in self.secure_peers.items() if now - seen >= SECURE_CLIENT_HOLD_S]:
                del self.secure_peers[addr]
            return dict(self.secure_peers)

    def secure_active(self) -> bool:
        return bool(self._recent_peers())

    def secure_count(self) -> int:
        return len(self._recent_peers())

    def accept(self, data: bytes, addr) -> bytes | None:
        """Plaintext JSON to process, or None to drop the datagram."""
        if is_sealed(data):
            plaintext = self.cipher.open(data)
            if plaintext is None:
                self.rejected += 1
                return None
            with self._lock:
                self.secure_peers[addr] = time.monotonic()
                self.secure_addr = addr
            return plaintext
        if self.require_secure or self.secure_active():
            self.rejected += 1
            return None
        return data

    def wrap(self, addr, payload: bytes) -> bytes:
        with self._lock:
            secure = addr in self.secure_peers
        return self.cipher.seal(payload) if secure else payload
