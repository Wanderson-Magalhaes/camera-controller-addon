###############################################################################
# Camera Controller - One phone at a time
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Lets one phone control Blender at a time.

The first phone that talks to the server owns it. Datagrams from any other phone (a
different IP address) are refused while the owner is active, and the refused phone is
told why, so the app can explain it instead of timing out; this keeps a second phone
from loading the network. The same phone reconnecting from a new UDP port is still the
owner. The owner releases the server by saying goodbye, or by staying silent for
``HOLD_S`` (the app pings every 3 s, so this covers two missed pings).

Identical file in both editions; stdlib only, never touches ``bpy``.
"""

from __future__ import annotations

import threading
import time

HOLD_S = 8.0
REFUSAL_INTERVAL_S = 1.0


class PhoneGate:
    def __init__(self, hold_s: float = HOLD_S, clock=time.monotonic):
        self.hold_s = hold_s
        self._clock = clock
        self._lock = threading.Lock()
        self._owner_ip: str | None = None
        self._owner_seen = 0.0
        self._refused_at: dict = {}
        self.refused = 0

    def owner(self) -> str | None:
        with self._lock:
            return self._owner_ip if self._active_locked() else None

    def _active_locked(self) -> bool:
        return self._owner_ip is not None and self._clock() - self._owner_seen < self.hold_s

    def admits(self, addr) -> bool:
        """True when ``addr`` may talk to Blender now (it is, or becomes, the owner)."""
        ip = addr[0]
        with self._lock:
            if self._active_locked() and ip != self._owner_ip:
                self.refused += 1
                return False
            return True

    def mark_active(self, addr) -> None:
        """Call for every datagram Blender accepted from ``addr``: it owns the server now."""
        with self._lock:
            self._owner_ip = addr[0]
            self._owner_seen = self._clock()

    def release(self, addr) -> None:
        """The owner said goodbye: free the server at once."""
        with self._lock:
            if self._owner_ip == addr[0]:
                self._owner_ip = None

    def should_tell(self, addr) -> bool:
        """Rate-limit the refusal message per sender (at most one per second)."""
        now = self._clock()
        with self._lock:
            last = self._refused_at.get(addr)
            if last is not None and now - last < REFUSAL_INTERVAL_S:
                return False
            self._refused_at[addr] = now
            if len(self._refused_at) > 64:
                for key in [k for k, t in self._refused_at.items() if now - t > 10.0]:
                    del self._refused_at[key]
            return True
