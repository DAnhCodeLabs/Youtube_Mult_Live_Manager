"""Machine-bound secret storage (Windows DPAPI) for values persisted in JSON.

DPAPI with CRYPTPROTECT_LOCAL_MACHINE binds ciphertext to this computer: a copied
streams.json or drive-jobs.json is useless elsewhere. The file DACL (see
file_security.py) remains the local access control; DPAPI protects the bytes at
rest, in backups and in copies. Each purpose uses its own entropy, so a blob
cannot be replayed into another field.
"""
from __future__ import annotations

import base64
import ctypes
import os
from typing import Any

CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4


class SecretBoxError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


if os.name == "nt":
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL


def available() -> bool:
    return os.name == "nt"


def _blob(value: bytes) -> tuple[Any, Any]:
    buffer = ctypes.create_string_buffer(value)
    return DATA_BLOB(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def protect(value: str, *, entropy: bytes, description: str, flags: int = CRYPTPROTECT_LOCAL_MACHINE | CRYPTPROTECT_UI_FORBIDDEN) -> str:
    if not available():
        raise SecretBoxError("SECRET_STORAGE_UNSUPPORTED", "Chỉ có thể mã hóa dữ liệu bí mật trên Windows.")
    source, source_buffer = _blob(value.encode("utf-8"))
    extra, extra_buffer = _blob(entropy)
    output = DATA_BLOB()
    if not _crypt32.CryptProtectData(ctypes.byref(source), description, ctypes.byref(extra), None, None, flags,
                                     ctypes.byref(output)):
        raise SecretBoxError("SECRET_ENCRYPT_FAILED", "Không thể mã hóa dữ liệu bí mật trên máy này.")
    try:
        return base64.b64encode(ctypes.string_at(output.pbData, output.cbData)).decode("ascii")
    finally:
        _kernel32.LocalFree(output.pbData)
        del source_buffer, extra_buffer


def unprotect(value: str, *, entropy: bytes) -> str:
    if not available():
        raise SecretBoxError("SECRET_STORAGE_UNSUPPORTED", "Không thể giải mã dữ liệu bí mật ngoài Windows.")
    try:
        encrypted = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise SecretBoxError("SECRET_CORRUPT", "Dữ liệu mã hóa đã hỏng.") from exc
    source, source_buffer = _blob(encrypted)
    extra, extra_buffer = _blob(entropy)
    output = DATA_BLOB()
    if not _crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(extra), None, None,
                                       CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output)):
        raise SecretBoxError("SECRET_DECRYPT_FAILED", "Không thể giải mã trên máy này (dữ liệu từ máy khác hoặc đã hỏng).")
    try:
        return ctypes.string_at(output.pbData, output.cbData).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretBoxError("SECRET_CORRUPT", "Dữ liệu mã hóa đã hỏng.") from exc
    finally:
        _kernel32.LocalFree(output.pbData)
        del source_buffer, extra_buffer


# ----------------------------------------------------------------- stream keys
STREAM_KEY_ENTROPY = b"StreamNexa.StreamKey.V1"
STREAM_KEY_DESCRIPTION = "StreamNexa YouTube stream key"


def seal_stream_key(key: str) -> str:
    return protect(key, entropy=STREAM_KEY_ENTROPY, description=STREAM_KEY_DESCRIPTION)


def open_stream_key(sealed: str) -> str:
    return unprotect(sealed, entropy=STREAM_KEY_ENTROPY)
