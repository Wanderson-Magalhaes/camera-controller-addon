###############################################################################
# Camera Controller - Video encryption (AES-256-GCM)
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Per-datagram AES-256-GCM for the H.264 stream, with no new dependency.

Blender's Python already ships OpenSSL (it is what ``ssl``/``hashlib`` use), so
this module calls its AES-GCM through ``ctypes``. The 256-bit session key is made
when the UDP server starts and reaches the phone only through the QR code
(``bcc://connect?...&k=<base64url>``); it never travels over the network.

GCM both encrypts and authenticates: a datagram that was altered, forged or
encrypted with another key fails to open and is dropped.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import glob
import hashlib
import os
import secrets
import sys
import threading

KEY_SIZE = 32
TAG_SIZE = 16
NONCE_SIZE = 12

_EVP_CTRL_GCM_SET_IVLEN = 0x9
_EVP_CTRL_GCM_GET_TAG = 0x10
_EVP_CTRL_GCM_SET_TAG = 0x11


def new_session_key() -> bytes:
    return secrets.token_bytes(KEY_SIZE)


def key_to_qr(key: bytes) -> str:
    """URL-safe base64 without padding, as carried in the QR code."""
    return base64.urlsafe_b64encode(key).rstrip(b"=").decode("ascii")


def key_id(key: bytes) -> str:
    """Public 8-hex-digit fingerprint; lets the app detect a stale key (server restarted)."""
    return hashlib.sha256(key).hexdigest()[:8]


def video_nonce(epoch: int, frame_id: int, index: int, parity: bool) -> bytes:
    """``epoch u32 | frame_id u32 | index u16 | parity u8 | 0``.

    ``epoch`` is random per sender session, so restarting the encoder (frame ids
    back to 0) never reuses a nonce under the same key.
    """
    return (
        (epoch & 0xFFFFFFFF).to_bytes(4, "big")
        + (frame_id & 0xFFFFFFFF).to_bytes(4, "big")
        + (index & 0xFFFF).to_bytes(2, "big")
        + (b"\x01" if parity else b"\x00")
        + b"\x00"
    )


# macOS aborts the whole process (SIGABRT, not a Python exception) when anything loads the
# unversioned /usr/lib/libcrypto.dylib, which is what find_library("crypto") returns there.
# The versioned system libraries have a stable ABI. They live in the dyld shared cache, so
# they cannot be globbed; a version this macOS does not have just raises OSError.
# On macOS 26, 46 and 44 load but return zeros instead of encrypting, and 42 works:
# _load() keeps the first one that passes _encrypts_correctly().
_MACOS_SYSTEM_LIBCRYPTO = tuple(f"/usr/lib/libcrypto.{version}.dylib" for version in (46, 44, 42))


def _libcrypto_candidates():
    try:
        import _ssl  # noqa: F401  (loads libcrypto into the process)
        ssl_dir = os.path.dirname(getattr(sys.modules["_ssl"], "__file__", "") or "")
    except Exception:
        ssl_dir = ""
    if sys.platform == "win32":
        for folder in filter(None, (ssl_dir, os.path.dirname(sys.executable), os.path.join(sys.prefix, "DLLs"))):
            yield from sorted(glob.glob(os.path.join(folder, "libcrypto-3*.dll")))
            yield from sorted(glob.glob(os.path.join(folder, "libcrypto-1_1*.dll")))
    elif sys.platform.startswith("linux"):
        # The exact library _ssl is using, wherever Blender bundles it.
        try:
            with open("/proc/self/maps", encoding="utf-8") as maps:
                for line in maps:
                    path = line.split()[-1] if line.strip() else ""
                    if "libcrypto" in os.path.basename(path) and os.path.isfile(path):
                        yield path
        except OSError:
            pass
    elif sys.platform == "darwin":
        for folder in filter(None, (ssl_dir, os.path.join(sys.prefix, "lib"), os.path.dirname(ssl_dir))):
            yield from sorted(glob.glob(os.path.join(folder, "libcrypto*.dylib")))
        yield from _MACOS_SYSTEM_LIBCRYPTO
        return  # never find_library() here, see _MACOS_SYSTEM_LIBCRYPTO
    found = ctypes.util.find_library("crypto") or ctypes.util.find_library("libcrypto")
    if found:
        yield found


# Known answer (NIST GCM test case 14): zero key, zero nonce, 16 zero bytes, no AAD.
_KNOWN_SEALED = bytes.fromhex("cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")


def _encrypts_correctly(lib) -> bool:
    """A library that loads is not enough: it must really encrypt, decrypt and refuse forgeries."""
    try:
        cipher = AesGcm(bytes(KEY_SIZE), lib)
        nonce = bytes(NONCE_SIZE)
        forged = _KNOWN_SEALED[:-1] + b"\x00"
        return (
            cipher.seal(nonce, bytes(16), b"") == _KNOWN_SEALED
            and cipher.open(nonce, _KNOWN_SEALED, b"") == bytes(16)
            and cipher.open(nonce, forged, b"") is None
        )
    except RuntimeError:
        return False


_lib = None
_lib_error = None
_lib_lock = threading.Lock()


def _load():
    global _lib, _lib_error
    with _lib_lock:
        if _lib is not None or _lib_error is not None:
            return _lib
        for candidate in _libcrypto_candidates():
            try:
                lib = ctypes.CDLL(candidate)
                lib.EVP_aes_256_gcm  # noqa: B018  (probe the symbol)
            except (OSError, AttributeError):
                continue
            lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
            for name in ("EVP_EncryptInit_ex", "EVP_DecryptInit_ex"):
                getattr(lib, name).argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            for name in ("EVP_EncryptUpdate", "EVP_DecryptUpdate"):
                getattr(lib, name).argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]
            for name in ("EVP_EncryptFinal_ex", "EVP_DecryptFinal_ex"):
                getattr(lib, name).argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
            lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            if not _encrypts_correctly(lib):
                continue
            _lib = lib
            return _lib
        _lib_error = "no working OpenSSL libcrypto found"
        return None


def available() -> tuple[bool, str | None]:
    return (_load() is not None, _lib_error)


class AesGcm:
    """AES-256-GCM with the key schedule set once; one instance per thread."""

    def __init__(self, key: bytes, lib=None):
        if len(key) != KEY_SIZE:
            raise ValueError("AES-256-GCM needs a 32-byte key")
        lib = lib or _load()
        if lib is None:
            raise RuntimeError(_lib_error)
        self._lib = lib
        self._key = key
        self._enc = self._context(encrypt=True)
        self._dec = self._context(encrypt=False)

    def _context(self, encrypt: bool):
        lib = self._lib
        ctx = lib.EVP_CIPHER_CTX_new()
        init = lib.EVP_EncryptInit_ex if encrypt else lib.EVP_DecryptInit_ex
        if not init(ctx, lib.EVP_aes_256_gcm(), None, None, None):
            raise RuntimeError("EVP init failed")
        lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, NONCE_SIZE, None)
        if not init(ctx, None, None, self._key, None):
            raise RuntimeError("EVP key setup failed")
        return ctx

    def seal(self, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
        """Ciphertext followed by the 16-byte tag."""
        lib, ctx = self._lib, self._enc
        out_len = ctypes.c_int(0)
        if not lib.EVP_EncryptInit_ex(ctx, None, None, None, nonce):
            raise RuntimeError("EVP nonce failed")
        lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad))
        out = ctypes.create_string_buffer(len(plaintext) + 16)
        lib.EVP_EncryptUpdate(ctx, out, ctypes.byref(out_len), plaintext, len(plaintext))
        written = out_len.value
        lib.EVP_EncryptFinal_ex(ctx, ctypes.byref(out, written), ctypes.byref(out_len))
        tag = ctypes.create_string_buffer(TAG_SIZE)
        lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_GET_TAG, TAG_SIZE, tag)
        return out.raw[:written] + tag.raw

    def open(self, nonce: bytes, sealed: bytes, aad: bytes) -> bytes | None:
        """Plaintext, or None when the datagram is not authentic."""
        if len(sealed) < TAG_SIZE:
            return None
        lib, ctx = self._lib, self._dec
        body, tag = sealed[:-TAG_SIZE], sealed[-TAG_SIZE:]
        out_len = ctypes.c_int(0)
        lib.EVP_DecryptInit_ex(ctx, None, None, None, nonce)
        lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(out_len), aad, len(aad))
        out = ctypes.create_string_buffer(len(body) + 16)
        lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(out_len), body, len(body))
        written = out_len.value
        tag_buf = ctypes.create_string_buffer(tag, TAG_SIZE)
        lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_TAG, TAG_SIZE, tag_buf)
        final_len = ctypes.c_int(0)
        if lib.EVP_DecryptFinal_ex(ctx, ctypes.byref(out, written), ctypes.byref(final_len)) <= 0:
            return None
        return out.raw[:written]

    def __del__(self):
        lib = getattr(self, "_lib", None)
        if lib is None:
            return
        for ctx in (getattr(self, "_enc", None), getattr(self, "_dec", None)):
            if ctx:
                lib.EVP_CIPHER_CTX_free(ctx)


def derive(key: bytes, label: str) -> bytes:
    """Independent 32-byte subkey for one purpose (control channel, MJPEG token)."""
    import hmac
    return hmac.new(key, label.encode("ascii"), hashlib.sha256).digest()


def mjpeg_token(key: bytes) -> str:
    """Access token for the MJPEG pages (?t=...): 32 hex digits, derived from the QR key."""
    return derive(key, "bcc-mjpeg-v1").hex()[:32]
