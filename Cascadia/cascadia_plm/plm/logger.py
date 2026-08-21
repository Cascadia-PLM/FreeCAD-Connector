"""Daily file logger: %AppData%\\Cascadia\\FreeCAD\\Logs\\CascadiaFreeCAD_YYYYMMDD.log.

Same convention as the SolidWorks / Solid Edge add-ins. Safe from any thread;
never raises.
"""
from __future__ import annotations

import datetime
import os
import threading
import traceback
from typing import Optional


class Logger:
    def __init__(self, log_dir: str, prefix: str = "CascadiaFreeCAD", debug: bool = False) -> None:
        self._log_dir = log_dir
        self._prefix = prefix
        self._debug = debug
        self._pid = os.getpid()
        self._lock = threading.Lock()
        try:
            os.makedirs(log_dir, exist_ok=True)
        except Exception:
            pass

    @property
    def current_path(self) -> str:
        return os.path.join(self._log_dir, f"{self._prefix}_{datetime.datetime.now():%Y%m%d}.log")

    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warning(self, message: str) -> None:
        self._write("WARN", message)

    def error(self, message: str, exc: Optional[BaseException] = None) -> None:
        if exc is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            message = f"{message}\nException: {type(exc).__name__}: {exc}\n{tb}"
        self._write("ERROR", message)

    def debug(self, message: str) -> None:
        if self._debug:
            self._write("DEBUG", message)

    def _write(self, level: str, message: str) -> None:
        try:
            now = datetime.datetime.now()
            line = (f"[{now:%Y-%m-%d %H:%M:%S}.{now.microsecond // 1000:03d}] "
                    f"[pid {self._pid}] [{level}] {message}\n")
            with self._lock:
                with open(self.current_path, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass  # never let logging take the host down


class NullLogger(Logger):
    """Logger that discards everything (tests / scripting)."""

    def __init__(self) -> None:  # noqa: D107
        self._debug = False
        self._lock = threading.Lock()

    def _write(self, level: str, message: str) -> None:
        pass
