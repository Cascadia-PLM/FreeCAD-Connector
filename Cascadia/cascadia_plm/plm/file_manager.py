"""Local workspace + .cascadia-freecad-cache.json (port of FileManager.cs).

Manages Documents\\Cascadia\\{designCode}\\... and the per-file cache that
tracks server state per local file. SHA-256 hashes drive dirty detection:
local file changed => hash differs from local_hash_at_sync; server moved on
=> server_hash differs from the latest vault hash.

The workspace root is shared with the SolidWorks add-in (files of different
CAD formats never collide), but the cache file is separate - the SolidWorks
one is PascalCase C# JSON keyed differently.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import stat
import threading
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

from .config_manager import ConfigManager
from .logger import Logger

CACHE_FILE_NAME = ".cascadia-freecad-cache.json"


@dataclass
class CacheEntry:
    local_path: str = ""
    item_id: str = ""
    master_id: Optional[str] = None
    item_number: Optional[str] = None
    design_id: Optional[str] = None
    branch_id: Optional[str] = None
    server_file_id: Optional[str] = None
    server_file_name: Optional[str] = None
    server_file_version: int = 0
    server_hash: Optional[str] = None
    # SHA-256 of the local file at last sync (download or upload).
    local_hash_at_sync: Optional[str] = None
    checked_out_by_me: bool = False
    is_read_only_dependency: bool = False
    last_synced_at: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict) -> "CacheEntry":
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


class FileManager:
    def __init__(self, config_manager: ConfigManager, logger: Logger) -> None:
        self._config = config_manager
        self._logger = logger
        self._lock = threading.RLock()
        self._cache: Dict[str, CacheEntry] = {}
        self._load()

    # ------------------------------------------------------------------
    # Workspace paths
    # ------------------------------------------------------------------

    @property
    def workspace_root(self) -> str:
        return self._config.config.workspace_root

    @property
    def cache_path(self) -> str:
        return os.path.join(self.workspace_root, CACHE_FILE_NAME)

    def get_design_folder(self, design_code_or_name: str) -> str:
        folder = os.path.join(self.workspace_root, self._sanitize(design_code_or_name))
        os.makedirs(folder, exist_ok=True)
        return folder

    def get_local_path_for(self, design_code_or_name: str, file_name: str) -> str:
        return os.path.join(self.get_design_folder(design_code_or_name), os.path.basename(file_name))

    @staticmethod
    def _sanitize(name: str) -> str:
        bad = '<>:"/\\|?*'
        out = "".join("_" if c in bad or ord(c) < 32 else c for c in name)
        return out.strip() or "Unassigned"

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------

    def get_entry(self, local_path: str) -> Optional[CacheEntry]:
        with self._lock:
            return self._cache.get(_key(local_path))

    def get_or_create_entry(self, local_path: str) -> CacheEntry:
        k = _key(local_path)
        with self._lock:
            e = self._cache.get(k)
            if e is None:
                e = CacheEntry(local_path=os.path.abspath(local_path))
                self._cache[k] = e
            return e

    def update_entry(self, entry: CacheEntry) -> None:
        with self._lock:
            self._cache[_key(entry.local_path)] = entry
            self._save()

    def remove_entry(self, local_path: str) -> None:
        with self._lock:
            self._cache.pop(_key(local_path), None)
            self._save()

    def get_checked_out_entries(self) -> List[CacheEntry]:
        with self._lock:
            return [e for e in self._cache.values() if e.checked_out_by_me]

    def _load(self) -> None:
        try:
            if os.path.exists(self.cache_path):
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    self._cache = {}
                    for k, v in raw.items():
                        if isinstance(v, dict):
                            e = CacheEntry.from_dict(v)
                            if not e.local_path:
                                e.local_path = k
                            self._cache[_key(e.local_path)] = e
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"Could not load workspace cache (starting fresh): {ex}")
            self._cache = {}

    def _save(self) -> None:
        try:
            os.makedirs(self.workspace_root, exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with self._lock:
                data = {k: asdict(e) for k, e in self._cache.items()}
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                os.replace(tmp, self.cache_path)
        except Exception as ex:  # noqa: BLE001
            self._logger.error(f"Could not save workspace cache: {ex}", ex)

    # ------------------------------------------------------------------
    # Hashing / dirty detection
    # ------------------------------------------------------------------

    @staticmethod
    def compute_sha256(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def is_locally_modified(self, local_path: str) -> bool:
        """Local file modified since last sync?"""
        entry = self.get_entry(local_path)
        if entry is None or not entry.local_hash_at_sync:
            return True  # unknown = assume dirty
        if not os.path.exists(local_path):
            return False
        try:
            return self.compute_sha256(local_path).lower() != entry.local_hash_at_sync.lower()
        except OSError:
            return True

    def mark_synced(self, entry: CacheEntry, server_file_id: Optional[str], server_version: int,
                    server_hash: Optional[str]) -> None:
        """Record a successful sync point (post download or post upload)."""
        entry.server_file_id = server_file_id
        entry.server_file_version = server_version
        entry.server_hash = server_hash
        entry.local_hash_at_sync = (self.compute_sha256(entry.local_path)
                                    if os.path.exists(entry.local_path) else None)
        entry.last_synced_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.update_entry(entry)

    def refresh_local_hash(self, local_path: str) -> None:
        """Re-baseline after the add-in itself wrote properties into the file
        (link props, revision/state) so the doc doesn't read as "modified"
        against its own sync point.
        """
        entry = self.get_entry(local_path)
        if entry is None or not os.path.exists(local_path):
            return
        try:
            entry.local_hash_at_sync = self.compute_sha256(local_path)
            self.update_entry(entry)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Read-only management
    # ------------------------------------------------------------------

    @staticmethod
    def is_file_locked(path: str) -> bool:
        """True when another process holds the file open exclusively. FreeCAD
        reads .FCStd fully at load and does NOT keep it open, so this is
        normally False for our own documents (unlike SolidWorks)."""
        if not os.path.exists(path):
            return False
        try:
            with open(path, "r+b"):
                return False
        except (OSError, PermissionError):
            return True

    @staticmethod
    def set_read_only(path: str, read_only: bool) -> None:
        if not os.path.exists(path):
            return
        mode = os.stat(path).st_mode
        is_ro = not (mode & stat.S_IWRITE)
        if read_only and not is_ro:
            os.chmod(path, mode & ~stat.S_IWRITE & ~stat.S_IWGRP & ~stat.S_IWOTH)
        elif not read_only and is_ro:
            os.chmod(path, mode | stat.S_IWRITE)
