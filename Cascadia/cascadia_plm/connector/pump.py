"""The GUI-thread dispatcher: a QTimer that drains the connector's call queue.

Every RPC method touches FreeCAD, and FreeCAD (like Qt) is main-thread only.
The HTTP threads only queue calls; this timer, living on the GUI thread, runs
them. It is a plain ``QTimer`` polling a queue on purpose - never a
cross-thread Qt Signal on a Python-derived QObject (see ``gui/async_task.py``
for the crash that rule comes from).
"""
from __future__ import annotations

from typing import Optional

from ..gui.qt import QtCore, QtWidgets
from .server import QueueDispatcher

POLL_MS = 40


def gui_busy() -> Optional[str]:
    """Why FreeCAD must be left alone right now - or None, and a queued call may run.

    A timer fires wherever Qt processes events, and that is not only the idle main loop: it is
    also the nested loop of a dialog or a menu, the processEvents() that keeps FreeCAD's progress
    bar moving while it loads or recomputes, and the ones FreeCAD issues while it is still
    starting up. Whatever is on the stack below such a tick is in the middle of using documents
    and views, and a call that closed or reloaded one of them would pull it out from under that
    code. So calls only run from the idle main loop.

    (What this cannot see: code that spins processEvents() itself without FreeCAD's wait cursor,
    and the operating system's own modal loops - on Windows a drag is one of those.)
    """
    app = QtCore.QCoreApplication.instance()
    # A bare QCoreApplication (tests) cannot be asked about widgets. Qt's own answer, not
    # isinstance(): FreeCAD's application is a C++ subclass, wrapped as whatever PySide knew then.
    has_gui = app is not None and app.inherits("QApplication")
    if has_gui and QtWidgets.QApplication.activeModalWidget() is not None:
        return "a modal dialog is open in FreeCAD"
    loops = QtCore.QThread.currentThread().loopLevel()  # 1: the application's own loop, nothing inside it
    if loops < 1:
        return "FreeCAD's event loop is not running yet"
    if loops > 1:
        return "FreeCAD is in a menu or a dialog of its own"
    if has_gui and QtWidgets.QApplication.overrideCursor() is not None:
        return "FreeCAD is busy"  # its wait cursor is up for as long as its progress bar runs
    return None


class GuiPump(QueueDispatcher):
    """A ``QueueDispatcher`` drained every ``interval_ms`` on the thread that creates it (the GUI
    thread) - unless ``gui_busy()`` names a reason not to. Calls that arrive in the meantime
    wait, and ``timeout`` if FreeCAD stays busy past their deadline."""

    def __init__(self, interval_ms: int = POLL_MS) -> None:
        super().__init__()
        # Parented to the application: Qt owns it and it dies with the event loop it needs.
        self._timer = QtCore.QTimer(QtCore.QCoreApplication.instance())
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        try:
            self._timer.stop()
        except RuntimeError:
            pass  # the application (and the timer with it) is already gone
        self.close()

    def _tick(self) -> None:
        if self.idle():
            self.waiting_on = None
            return
        self.waiting_on = gui_busy()
        if self.waiting_on is None:
            self.drain()
