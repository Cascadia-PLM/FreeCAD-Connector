"""Run a blocking function on a worker thread and deliver the result on the Qt thread.

FreeCAD's API and Qt widgets are main-thread only; HTTP runs on a
``threading.Thread``. The worker puts its outcome on a queue and a plain
``QTimer`` on the GUI thread polls it:

    task = run_in_background(owner, lambda: api.get_item(x), on_done)

``on_done(result, error)`` runs on the GUI thread; exactly one of the two is
non-None. ``owner`` (a dialog, or None) parents the timer so it dies with its
dialog; ``task.cancel()`` drops the delivery.

Why not a cross-thread Qt Signal on a Python QObject subclass: that first
design crashed FreeCAD (fail-fast in ucrtbase) when the task, parented to the
modal dialog, was ``deleteLater()``-ed while its Python wrapper was still
referenced - Qt deleting a Python-derived QObject from the C++ side. A plain
QTimer + queue has no such hazard (same pattern as gui/progress.py).
"""
from __future__ import annotations

import queue
import threading
from typing import Any, Callable, Optional, Set

from .qt import QtCore

_POLL_MS = 30
_alive: Set["BackgroundTask"] = set()  # keeps parentless tasks (and their timers) referenced until delivered


class BackgroundTask:
    def __init__(self, fn: Callable[[], Any], on_done: Callable[[Any, Optional[BaseException]], None],
                 owner: Optional[QtCore.QObject]) -> None:
        self._fn = fn
        self._on_done = on_done
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=1)
        self._timer = QtCore.QTimer(owner)
        self._timer.setInterval(_POLL_MS)
        self._timer.timeout.connect(self._poll)
        self.cancelled = False
        self.done = False

    def start(self) -> None:
        _alive.add(self)
        threading.Thread(target=self._run, name="CascadiaTask", daemon=True).start()
        self._timer.start()

    def cancel(self) -> None:
        """Drop the delivery (the worker still runs to completion)."""
        self.cancelled = True
        self._finish()

    # -------- internals --------

    def _run(self) -> None:
        try:
            self._queue.put((self._fn(), None))
        except BaseException as ex:  # noqa: BLE001 - deliver everything to the GUI thread
            self._queue.put((None, ex))

    def _poll(self) -> None:
        try:
            result, error = self._queue.get_nowait()
        except queue.Empty:
            return
        self._finish()
        if self.cancelled:
            return
        self.done = True
        self._on_done(result, error)

    def _finish(self) -> None:
        try:
            self._timer.stop()
        except RuntimeError:
            pass  # owner (and timer) already deleted by Qt
        _alive.discard(self)


def run_in_background(owner: Optional[QtCore.QObject], fn: Callable[[], Any],
                      on_done: Callable[[Any, Optional[BaseException]], None]) -> BackgroundTask:
    task = BackgroundTask(fn, on_done, owner)
    task.start()
    return task
