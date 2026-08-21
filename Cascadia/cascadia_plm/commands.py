"""FreeCAD Gui.Command wrappers for the Cascadia ribbon (mirrors CascadiaAddin.cs's command table).

Enable rules (``IsActive``) are polled by FreeCAD on every UI refresh and must
stay cheap: they read the controller's cached ``doc_state`` (refreshed at most
every 2 s, no HTTP). "Saved" is deliberately NOT part of enablement - the
commands prompt to save when needed.
"""
from __future__ import annotations

from typing import Callable, Dict, List

import FreeCADGui as Gui

from . import config as cfg
from .controller import PlmController

_registered: List[str] = []


def _always(c: PlmController) -> bool:
    return True


def _connected(c: PlmController) -> bool:
    return c.is_connected


def _doc_open(c: PlmController) -> bool:
    c.maybe_refresh_doc_state()
    return c.is_connected and c.doc_state.has_doc


def _linked(c: PlmController) -> bool:
    c.maybe_refresh_doc_state()
    return c.is_connected and c.doc_state.is_linked


def _check_out(c: PlmController) -> bool:
    c.maybe_refresh_doc_state()
    return c.is_connected and c.doc_state.is_linked and not c.doc_state.checked_out_by_me


def _check_in(c: PlmController) -> bool:
    c.maybe_refresh_doc_state()
    return c.is_connected and c.doc_state.is_linked and c.doc_state.checked_out_by_me


def _assembly(c: PlmController) -> bool:
    c.maybe_refresh_doc_state()
    return c.is_connected and c.doc_state.is_assembly


class CascadiaCommand:
    """One toolbar/menu command. ``handler`` is the PlmController method name."""

    def __init__(self, name: str, menu_text: str, tooltip: str, icon: str, handler: str,
                 enable: Callable[[PlmController], bool], controller_getter: Callable[[], PlmController]) -> None:
        self.name = name
        self._menu_text = menu_text
        self._tooltip = tooltip
        self._icon = icon
        self._handler = handler
        self._enable = enable
        self._get = controller_getter

    def GetResources(self) -> Dict[str, str]:  # noqa: N802 (FreeCAD API)
        return {"Pixmap": cfg.icon_path(self._icon), "MenuText": self._menu_text, "ToolTip": self._tooltip}

    def Activated(self) -> None:  # noqa: N802
        self._get().dispatch(self._handler)

    def IsActive(self) -> bool:  # noqa: N802
        try:
            return bool(self._enable(self._get()))
        except Exception:  # noqa: BLE001
            return False


def command_specs(controller_getter: Callable[[], PlmController]) -> List[CascadiaCommand]:
    return [
        CascadiaCommand(cfg.CMD_CONNECT, "Connect", "Connect to Cascadia PLM", "connect.svg", "cmd_connect",
                        _always, controller_getter),
        CascadiaCommand(cfg.CMD_NEW_PART, "New Part", "Create a Cascadia item for the active document",
                        "new_part.svg", "cmd_new_part", _doc_open, controller_getter),
        CascadiaCommand(cfg.CMD_LINK, "Link", "Link the active document to an existing item", "link.svg",
                        "cmd_link", _doc_open, controller_getter),
        CascadiaCommand(cfg.CMD_CHECK_OUT, "Check Out", "Reserve and download the latest version",
                        "check_out.svg", "cmd_check_out", _check_out, controller_getter),
        CascadiaCommand(cfg.CMD_CHECK_IN, "Check In", "Upload changes and release the reservation",
                        "check_in.svg", "cmd_check_in", _check_in, controller_getter),
        CascadiaCommand(cfg.CMD_CANCEL_CHECKOUT, "Cancel Check Out",
                        "Release the reservation without saving changes", "cancel_checkout.svg",
                        "cmd_cancel_checkout", _check_in, controller_getter),
        CascadiaCommand(cfg.CMD_GET_LATEST, "Get Latest", "Download the latest server version (no lock)",
                        "get_latest.svg", "cmd_get_latest", _linked, controller_getter),
        CascadiaCommand(cfg.CMD_SYNC_PROPERTIES, "Sync Properties", "Compare and sync properties with Cascadia",
                        "sync_properties.svg", "cmd_sync_properties", _linked, controller_getter),
        CascadiaCommand(cfg.CMD_PUSH, "Push", "Publish the assembly tree and BOM to Cascadia", "push.svg",
                        "cmd_push", _assembly, controller_getter),
        CascadiaCommand(cfg.CMD_SEARCH, "Search", "Search Cascadia items", "search.svg", "cmd_search",
                        _connected, controller_getter),
        CascadiaCommand(cfg.CMD_STATUS, "Status", "Show the active document's PLM status", "status.svg",
                        "cmd_status", _doc_open, controller_getter),
        CascadiaCommand(cfg.CMD_SETTINGS, "Settings", "Cascadia add-in settings", "settings.svg",
                        "cmd_settings", _always, controller_getter),
    ]


def register_all(controller_getter: Callable[[], PlmController]) -> None:
    if _registered:
        return
    for spec in command_specs(controller_getter):
        Gui.addCommand(spec.name, spec)
        _registered.append(spec.name)
