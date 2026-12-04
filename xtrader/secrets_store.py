"""Protects the optional AI API key. On Windows it is encrypted with DPAPI (bound to the Windows user account).
Elsewhere (development only) it is stored obfuscated and flagged as NOT secure. The key is never returned by the API."""
from __future__ import annotations

import base64
import json
import sys

from .config import data_dir


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inb = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = BLOB()
    f = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not f(ctypes.byref(inb), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI failure")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


class Secrets:
    secure = sys.platform == "win32"

    def __init__(self):
        self.path = data_dir() / "secrets.json"

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except Exception:
            return {}

    def set(self, name: str, value: str):
        d = self._load()
        if not value:
            d.pop(name, None)
        else:
            raw = value.encode()
            d[name] = base64.b64encode(_dpapi(raw, True) if self.secure else raw[::-1]).decode()
        self.path.write_text(json.dumps(d), "utf-8")

    def get(self, name: str) -> str:
        v = self._load().get(name)
        if not v:
            return ""
        raw = base64.b64decode(v)
        try:
            return (_dpapi(raw, False) if self.secure else raw[::-1]).decode()
        except Exception:
            return ""

    def has(self, name: str) -> bool:
        return bool(self._load().get(name))
