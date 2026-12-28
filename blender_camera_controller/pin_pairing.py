###############################################################################
# Camera Controller - Pairing with a PIN
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Pair a phone by typing a 6-character PIN instead of scanning the QR code.

The QR code carries the 256-bit pairing key itself. A PIN is far too short to encrypt
that key: anyone recording the network could try every PIN offline. So both sides run a
password-authenticated key exchange (CPace-style, 2048-bit MODP group of RFC 3526):

1. app    ``pin_hello``  ``{nonce}``
2. add-on ``pin_offer``  ``{id, y}``       y = G^b, G derived from PIN, id and nonce
3. app    ``pin_proof``  ``{id, x, mac}``  x = G^a, mac proves the app knows the PIN
4. add-on ``pin_result`` ``{id, ok, sealed}`` or ``{id, ok: false, reason}``

``sealed`` is the server id and the pairing key under AES-256-GCM with a key only the two
sides can derive. A recording reveals nothing about the PIN, and each wrong guess needs a
live exchange with Blender. After ``MAX_FAILURES`` wrong guesses the PIN is replaced; it is
also replaced after a successful pairing and at every server start.

Datagrams can be lost and sent again: the same ``nonce`` or ``id`` gets the same answer,
and a repeated proof is not counted as another guess.

No ``bpy`` here: answers come from the UDP receiver, the panel only reads ``pin``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict

try:
    from . import video_crypto
except ImportError:  # loaded by path in tests
    import importlib.util as _util
    import os as _os
    _spec = _util.spec_from_file_location(
        "bcc_video_crypto_for_pin", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "video_crypto.py"))
    video_crypto = _util.module_from_spec(_spec)
    _spec.loader.exec_module(video_crypto)

# No 0/O, 1/I/L: they are easy to misread.
ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
PIN_LENGTH = 6
MAX_FAILURES = 5
EXCHANGE_LIFETIME_S = 60.0
MAX_EXCHANGES = 8
ELEMENT_SIZE = 256
SEAL_AAD = b"bcc-pin-v1"

# RFC 3526 group 14, a safe prime.
P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)


def new_pin() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(PIN_LENGTH))


def generator(pin: str, exchange_id: bytes, nonce: bytes) -> int:
    """Element of the prime-order subgroup that depends on the PIN (square of a hash)."""
    seed = pin.encode("ascii") + exchange_id + nonce
    wide = b"".join(hashlib.sha256(b"bcc-pin-generator" + bytes([i]) + seed).digest() for i in range(9))
    return pow(int.from_bytes(wide, "big") % P, 2, P)


def valid_element(value: int) -> bool:
    return 1 < value < P - 1


def shared_key(shared: int, exchange_id: bytes, nonce: bytes, x: int, y: int) -> bytes:
    transcript = (b"bcc-pin-v1" + exchange_id + nonce
                  + x.to_bytes(ELEMENT_SIZE, "big") + y.to_bytes(ELEMENT_SIZE, "big"))
    return hmac.new(shared.to_bytes(ELEMENT_SIZE, "big"), transcript, hashlib.sha256).digest()


def proof(key: bytes) -> bytes:
    return video_crypto.derive(key, "bcc-pin-proof")


def seal_pairing(key: bytes, server_id: str, pairing_key: bytes) -> bytes:
    """The sealing key is used for this one message only, so the nonce is fixed."""
    cipher = video_crypto.AesGcm(video_crypto.derive(key, "bcc-pin-seal"))
    return cipher.seal(bytes(video_crypto.NONCE_SIZE), server_id.encode("ascii") + pairing_key, SEAL_AAD)


class PinPairing:
    """Add-on side, one per server session."""

    def __init__(self, server_id: str, pairing_key: bytes, clock=time.monotonic):
        self._server_id = server_id
        self._pairing_key = pairing_key
        self._clock = clock
        self._lock = threading.Lock()
        self._exchanges: OrderedDict[str, dict] = OrderedDict()
        self._failures = 0
        self.pin = new_pin()

    def handle(self, message: dict) -> tuple | None:
        """``(reply type, reply data)`` for a ``pin_*`` message, or None to ignore it."""
        data = message.get("data")
        if not isinstance(data, dict):
            return None
        kind = str(message.get("type", "")).lower()
        try:
            with self._lock:
                now = self._clock()
                for key in [k for k, e in self._exchanges.items() if now - e["at"] >= EXCHANGE_LIFETIME_S]:
                    del self._exchanges[key]
                if kind == "pin_hello":
                    return "pin_offer", self._offer(bytes.fromhex(data["nonce"]), now)
                if kind == "pin_proof":
                    return "pin_result", self._result(str(data["id"]), int(data["x"], 16), bytes.fromhex(data["mac"]))
        except (KeyError, TypeError, ValueError):
            pass  # malformed
        return None

    def _offer(self, nonce: bytes, now: float) -> dict:
        if len(nonce) != 16:
            raise ValueError("nonce")
        for exchange_hex, exchange in self._exchanges.items():
            if exchange["nonce"] == nonce:
                return {"id": exchange_hex, "y": exchange["y"].to_bytes(ELEMENT_SIZE, "big").hex()}
        exchange_id = secrets.token_bytes(16)
        base = generator(self.pin, exchange_id, nonce)
        secret = secrets.randbits(256) | 1 << 255
        y = pow(base, secret, P)
        self._exchanges[exchange_id.hex()] = {"nonce": nonce, "secret": secret, "y": y, "at": now, "result": None}
        while len(self._exchanges) > MAX_EXCHANGES:
            self._exchanges.popitem(last=False)
        return {"id": exchange_id.hex(), "y": y.to_bytes(ELEMENT_SIZE, "big").hex()}

    def _result(self, exchange_hex: str, x: int, mac: bytes) -> dict:
        exchange = self._exchanges.get(exchange_hex)
        if exchange is None:
            return {"id": exchange_hex[:32], "ok": False, "reason": "expired"}
        if exchange["result"] is None:
            exchange["result"] = {"id": exchange_hex, **self._check(exchange_hex, exchange, x, mac)}
        return exchange["result"]

    def _check(self, exchange_hex: str, exchange: dict, x: int, mac: bytes) -> dict:
        if valid_element(x):
            shared = pow(x, exchange["secret"], P)
            key = shared_key(shared, bytes.fromhex(exchange_hex), exchange["nonce"], x, exchange["y"])
            if hmac.compare_digest(proof(key), mac):
                sealed = seal_pairing(key, self._server_id, self._pairing_key)
                self._replace_pin(exchange_hex)
                return {"ok": True, "sealed": sealed.hex()}
        self._failures += 1
        if self._failures >= MAX_FAILURES:
            self._replace_pin(exchange_hex)
            return {"ok": False, "reason": "pin_replaced"}
        return {"ok": False, "reason": "wrong_pin"}

    def _replace_pin(self, keep: str) -> None:
        """New PIN; exchanges started with the old one stop working."""
        self.pin = new_pin()
        self._failures = 0
        for key in [k for k, e in self._exchanges.items() if k != keep and e["result"] is None]:
            del self._exchanges[key]
