"""Modal progress shell for a long-running operation (port of ProgressDialog).

``run_with_progress(title, fn)`` shows the dialog, runs ``fn(progress, ct)``
on a worker thread, closes when it completes, and returns
``(ok, result, error)``. ``progress(str)`` updates the status line from any
thread (marshalled through a queue + timer); Cancel sets the token and the
worker stops at its next check.
"""
from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from ..plm.cancellation import CancellationToken, OperationCancelled
from .qt import QtCore, QtWidgets, main_window


@dataclass
class ProgressOutcome:
    ok: bool
    result: Any = None
    error: Optional[BaseException] = None
    cancelled: bool = False


class ProgressDialog(QtWidgets.QDialog):
    def __init__(self, title: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setWindowFlags(self.windowFlags() & ~QtCore.Qt.WindowContextHelpButtonHint)

        self._ct = CancellationToken()
        self._queue: "queue.Queue[object]" = queue.Queue()
        self._done = False
        self.outcome = ProgressOutcome(ok=False)

        layout = QtWidgets.QVBoxLayout(self)
        self._message = QtWidgets.QLabel("Working…")
        self._message.setWordWrap(True)
        layout.addWidget(self._message)
        self._bar = QtWidgets.QProgressBar()
        self._bar.setRange(0, 0)  # indeterminate
        layout.addWidget(self._bar)
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        self._cancel = QtWidgets.QPushButton("Cancel")
        self._cancel.clicked.connect(self._on_cancel)
        row.addWidget(self._cancel)
        layout.addLayout(row)

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._pump)

    # -------- public --------

    def run(self, operation: Callable[[Callable[[str], None], CancellationToken], Any]) -> ProgressOutcome:
        def worker() -> None:
            try:
                result = operation(self._report, self._ct)
                self._queue.put(("done", result, None))
            except OperationCancelled:
                self._queue.put(("done", None, None))
            except BaseException as ex:  # noqa: BLE001
                self._queue.put(("done", None, ex))

        threading.Thread(target=worker, name="CascadiaProgress", daemon=True).start()
        self._timer.start()
        self.exec()
        return self.outcome

    # -------- internals --------

    def _report(self, message: str) -> None:
        self._queue.put(("msg", message, None))

    def _pump(self) -> None:
        try:
            while True:
                kind, payload, error = self._queue.get_nowait()
                if kind == "msg":
                    self._message.setText(str(payload))
                elif kind == "done":
                    self._done = True
                    self._timer.stop()
                    cancelled = self._ct.is_cancelled
                    self.outcome = ProgressOutcome(ok=error is None and not cancelled, result=payload,
                                                   error=error, cancelled=cancelled)
                    self.accept()
                    return
        except queue.Empty:
            pass

    def _on_cancel(self) -> None:
        self._cancel.setEnabled(False)
        self._message.setText("Cancelling…")
        self._ct.cancel()

    def reject(self) -> None:  # titlebar close acts like Cancel; stay open until the worker acknowledges
        if not self._done:
            self._on_cancel()
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._done:
            event.ignore()
            self._on_cancel()
            return
        super().closeEvent(event)


def run_with_progress(title: str, operation: Callable[[Callable[[str], None], CancellationToken], Any],
                      parent: Optional[QtWidgets.QWidget] = None) -> ProgressOutcome:
    dialog = ProgressDialog(title, parent)
    return dialog.run(operation)
