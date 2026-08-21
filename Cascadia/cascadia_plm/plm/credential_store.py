"""API-key storage (port of CredentialStore.cs).

Windows: Credential Manager generic credentials via advapi32 (ctypes) - the
key never touches config.json. One credential per server URL; the blob is
"keyId|apiKey" so sign-out can revoke server-side.

Other platforms (FreeCAD is cross-platform): a 0600 JSON file in the data
dir as a fallback, clearly a weaker guarantee.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import dataclass
from typing import Optional

TARGET_PREFIX = "Cascadia.FreeCAD:"


@dataclass
class StoredCredential:
    api_key: str
    key_id: Optional[str] = None


def _normalize(url: str) -> str:
    return url.rstrip("/").lower()


class CredentialStore:
    def __init__(self, fallback_dir: Optional[str] = None, force_file: bool = False) -> None:
        self._fallback_dir = fallback_dir
        self._use_windows = sys.platform == "win32" and not force_file

    # -------- public --------

    def save(self, server_url: str, api_key: str, key_id: Optional[str]) -> None:
        if self._use_windows:
            _win_save(TARGET_PREFIX + _normalize(server_url), (key_id or "") + "|" + api_key)
        else:
            self._file_write(server_url, api_key, key_id)

    def load(self, server_url: str) -> Optional[StoredCredential]:
        if self._use_windows:
            blob = _win_load(TARGET_PREFIX + _normalize(server_url))
            if blob is None:
                return None
            sep = blob.find("|")
            if sep < 0:
                return StoredCredential(api_key=blob)
            return StoredCredential(api_key=blob[sep + 1:], key_id=blob[:sep] or None)
        return self._file_read(server_url)

    def delete(self, server_url: str) -> None:
        if self._use_windows:
            _win_delete(TARGET_PREFIX + _normalize(server_url))
        else:
            self._file_delete(server_url)

    # -------- file fallback --------

    def _file_path(self) -> str:
        base = self._fallback_dir or os.path.join(os.path.expanduser("~"), ".cascadia")
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "credentials.json")

    def _file_read_all(self) -> dict:
        try:
            with open(self._file_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _file_write_all(self, data: dict) -> None:
        path = self._file_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def _file_write(self, server_url: str, api_key: str, key_id: Optional[str]) -> None:
        data = self._file_read_all()
        data[_normalize(server_url)] = {"apiKey": api_key, "keyId": key_id}
        self._file_write_all(data)

    def _file_read(self, server_url: str) -> Optional[StoredCredential]:
        entry = self._file_read_all().get(_normalize(server_url))
        if not isinstance(entry, dict) or not entry.get("apiKey"):
            return None
        return StoredCredential(api_key=str(entry["apiKey"]), key_id=entry.get("keyId") or None)

    def _file_delete(self, server_url: str) -> None:
        data = self._file_read_all()
        if data.pop(_normalize(server_url), None) is not None:
            self._file_write_all(data)


# ---------------------------------------------------------------------------
# Win32 Credential Manager (generic credentials)
# ---------------------------------------------------------------------------

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi.CredDeleteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _advapi.CredFree.restype = None

    def _win_save(target: str, blob: str) -> None:
        raw = blob.encode("utf-16-le")
        buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
        cred = _CREDENTIAL()
        cred.Flags = 0
        cred.Type = CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = None
        cred.CredentialBlobSize = len(raw)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        cred.Persist = CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = "api-key"
        if not _advapi.CredWriteW(ctypes.byref(cred), 0):
            raise OSError(f"CredWrite failed (error {ctypes.get_last_error()})")

    def _win_load(target: str) -> Optional[str]:
        pcred = ctypes.POINTER(_CREDENTIAL)()
        if not _advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
            err = ctypes.get_last_error()
            if err == ERROR_NOT_FOUND:
                return None
            raise OSError(f"CredRead failed (error {err})")
        try:
            cred = pcred.contents
            size = cred.CredentialBlobSize
            if not cred.CredentialBlob or size == 0:
                return None
            raw = ctypes.string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le")
        finally:
            _advapi.CredFree(pcred)

    def _win_delete(target: str) -> None:
        _advapi.CredDeleteW(target, CRED_TYPE_GENERIC, 0)

else:  # pragma: no cover - non-Windows

    def _win_save(target: str, blob: str) -> None:  # type: ignore[misc]
        raise OSError("Credential Manager is Windows-only")

    def _win_load(target: str) -> Optional[str]:  # type: ignore[misc]
        return None

    def _win_delete(target: str) -> None:  # type: ignore[misc]
        pass
