###############################################################################
# Camera Controller - Persistent phone pairing
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Pair a phone once (QR code or PIN), then connect securely every time.

* ``pairing.json`` (add-on user folder, kept across add-on updates and Blender
  restarts) holds a random ``server_id`` and a 256-bit pairing key. The QR code
  carries both, and pin_pairing.py delivers them to a phone that enters the PIN; the
  app stores them encrypted (Android Keystore).
* Each UDP server start draws a random 16-byte salt. Both sides derive the
  session key ``HMAC-SHA256(pairing_key, "bcc-session-v1" || salt)``; the video,
  control and MJPEG keys derive from it, so a long-lived pairing key never
  encrypts traffic itself and nonces start fresh every session.
* Handshake: the app sends plaintext ``session_hello``; the add-on answers
  ``session_info`` with ``server_id``, ``salt`` and ``pairing_id`` (a public
  fingerprint of the pairing key, so the app knows a stored key is outdated).
  None of these is secret.
* "Forget Paired Phones" replaces the pairing key: stored phones stop working
  securely until they pair again.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets

PAIRING_FILE = "pairing.json"
PROTOCOL_ID = "bcc-pair-v1"


def _write(path: str, server_id: str, key: bytes):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"version": 1, "server_id": server_id,
                   "pairing_key": base64.b64encode(key).decode("ascii")}, handle)
    os.replace(tmp, path)


def load_or_create(directory: str) -> tuple[str, bytes]:
    """``(server_id, pairing_key)``, creating them on first use."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, PAIRING_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        server_id = str(data["server_id"])
        key = base64.b64decode(data["pairing_key"])
        if len(server_id) == 16 and len(key) == 32:
            return server_id, key
    except (OSError, ValueError, KeyError, TypeError):
        pass
    server_id, key = secrets.token_hex(8), secrets.token_bytes(32)
    _write(path, server_id, key)
    return server_id, key


def reset_key(directory: str) -> tuple[str, bytes]:
    """New pairing key, same server_id: every paired phone must scan again."""
    server_id, _old = load_or_create(directory)
    key = secrets.token_bytes(32)
    _write(os.path.join(directory, PAIRING_FILE), server_id, key)
    return server_id, key


def new_salt() -> bytes:
    return secrets.token_bytes(16)


def session_key(pairing_key: bytes, salt: bytes) -> bytes:
    return hmac.new(pairing_key, b"bcc-session-v1" + salt, hashlib.sha256).digest()


def pairing_id(pairing_key: bytes) -> str:
    """Public fingerprint (8 hex digits) of the pairing key."""
    return hashlib.sha256(b"bcc-pairing-id" + pairing_key).hexdigest()[:8]


def session_info(server_id: str, pairing_key: bytes, salt: bytes) -> dict:
    return {"protocol": PROTOCOL_ID, "server_id": server_id, "salt": salt.hex(),
            "pairing_id": pairing_id(pairing_key)}
