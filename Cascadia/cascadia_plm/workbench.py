"""The Cascadia PLM workbench: toolbar + menu, the document observer, and the status-bar context label.

Equivalent of CascadiaAddin.cs (ConnectToSW / ribbon / event wiring). One
controller instance lives for the FreeCAD session; commands look it up lazily
so the workbench can be re-initialised without stale references.
"""
from __future__ import annotations

from typing import Optional

import FreeCAD as App
import FreeCADGui as Gui

from . import config as cfg
from .plm.config_manager import ConfigManager
from .plm.logger import Logger

_controller = None
_observer = None
_status_label = None
_logger: Optional[Logger] = None

# Set by the connector (connector/autostart.py) while it closes or reloads a
# document for the CAD Bridge. FreeCAD announces both as "document deleted";
# the check-in prompt that normally follows would be a modal dialog in the
# middle of the bridge's call, about a decision the bridge has already made.
suppress_close_prompt = False


def get_controller():
    global _controller, _logger
    if _controller is None:
        from .controller import PlmController

        _logger = Logger(cfg.get_logs_dir())
        _logger.info(f"Cascadia PLM workbench v{cfg.ADDON_VERSION} starting (FreeCAD {'.'.join(App.Version()[:3])})")
        config = ConfigManager()
        config.load()
        _controller = PlmController(config, _logger)
        _controller.status_sink = _set_status_text
        _install_status_label()
        _install_observer(_controller)
        _controller.try_auto_connect()
    return _controller


class _DocObserver:
    """App-level document observer (kept alive in a module global)."""

    def __init__(self, controller) -> None:
        self._c = controller

    def slotActivateDocument(self, doc) -> None:  # noqa: N802
        self._c.on_doc_changed()

    def slotCreatedDocument(self, doc) -> None:  # noqa: N802
        self._c.on_doc_changed()

    def slotRelabelDocument(self, doc) -> None:  # noqa: N802
        self._c.on_doc_changed()

    def slotFinishSaveDocument(self, doc, file_name) -> None:  # noqa: N802
        self._c.on_document_saved(doc, file_name)

    def slotDeletedDocument(self, doc) -> None:  # noqa: N802
        if suppress_close_prompt:
            return
        self._c.on_document_closing(doc)


def _install_observer(controller) -> None:
    global _observer
    if _observer is not None:
        return
    _observer = _DocObserver(controller)
    try:
        App.addDocumentObserver(_observer)
    except Exception as ex:  # noqa: BLE001
        if _logger:
            _logger.warning(f"addDocumentObserver failed: {ex}")


def _install_status_label() -> None:
    """A permanent QLabel in the main status bar - FreeCAD's transient
    status messages never overwrite it (the SolidWorks add-in uses the SW
    status bar text the same way)."""
    global _status_label
    if _status_label is not None:
        return
    try:
        from .gui.qt import QtWidgets

        mw = Gui.getMainWindow()
        if mw is None:
            return
        label = QtWidgets.QLabel("Cascadia: starting…")
        label.setObjectName("CascadiaStatusLabel")
        label.setStyleSheet("padding-left: 8px; padding-right: 8px; color: #334455;")
        mw.statusBar().addPermanentWidget(label)
        _status_label = label
    except Exception as ex:  # noqa: BLE001
        if _logger:
            _logger.warning(f"Status label install failed: {ex}")


def _set_status_text(text: str) -> None:
    if _status_label is not None:
        try:
            _status_label.setText(text)
            _status_label.setToolTip(text)
        except Exception:  # noqa: BLE001
            pass


class CascadiaWorkbench(Gui.Workbench):
    MenuText = cfg.ADDON_NAME
    ToolTip = "Cascadia PLM connector: link, check out / check in, sync properties, search"
    Icon = cfg.icon_path("cascadia.svg")

    def Initialize(self) -> None:  # noqa: N802
        from . import commands

        commands.register_all(get_controller)
        for title, cmds in cfg.TOOLBAR_GROUPS:
            self.appendToolbar(title, cmds)
        self.appendMenu(cfg.ADDON_NAME, cfg.MENU_COMMANDS)
        get_controller()  # wire observer + status bar + auto-connect now that the GUI exists

    def Activated(self) -> None:  # noqa: N802
        c = get_controller()
        c.refresh_status_bar()

    def Deactivated(self) -> None:  # noqa: N802
        pass

    def GetClassName(self) -> str:  # noqa: N802
        return "Gui::PythonWorkbench"
