"""Cooperative cancellation + progress reporting for long protocol steps.

The FreeCAD GUI runs operations on a worker thread behind a progress dialog;
the Cancel button sets the token and the worker checks it between steps
(urllib has no mid-request cancel, so large transfers finish their chunk).
"""
from __future__ import annotations

import threading
from typing import Callable, Optional


class OperationCancelled(Exception):
    """Raised by CancellationToken.check() once the user cancelled."""


class CancellationToken:
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise OperationCancelled()

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning early (True) when cancelled."""
        return self._event.wait(seconds)


NONE = CancellationToken()  # never cancelled; handy default

ProgressFn = Optional[Callable[[str], None]]


def report(progress: ProgressFn, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:
            pass
