"""Constants, ids and on-disk locations. Zero side effects, no FreeCAD imports."""
from __future__ import annotations

import os
import tempfile

ADDON_NAME = "Cascadia PLM"
ADDON_VERSION = "0.1.0"
COMPANY_NAME = "Cascadia"
PRODUCT_SUBDIR = "FreeCAD"  # %AppData%\Cascadia\FreeCAD - sibling of SolidWorks\ and Fusion360\

# FreeCAD command names (Gui.addCommand ids). Order = toolbar order.
CMD_CONNECT = "Cascadia_Connect"
CMD_NEW_PART = "Cascadia_NewPart"
CMD_LINK = "Cascadia_Link"
CMD_CHECK_OUT = "Cascadia_CheckOut"
CMD_CHECK_IN = "Cascadia_CheckIn"
CMD_CANCEL_CHECKOUT = "Cascadia_CancelCheckOut"
CMD_GET_LATEST = "Cascadia_GetLatest"
CMD_SYNC_PROPERTIES = "Cascadia_SyncProperties"
CMD_PUSH = "Cascadia_Push"
CMD_SEARCH = "Cascadia_Search"
CMD_STATUS = "Cascadia_Status"
CMD_SETTINGS = "Cascadia_Settings"

# Toolbars, mirroring the SolidWorks ribbon boxes (plan section 1.1).
TOOLBAR_GROUPS = [
    ("Cascadia Connection", [CMD_CONNECT]),
    ("Cascadia Create & Link", [CMD_NEW_PART, CMD_LINK]),
    ("Cascadia File Ops", [CMD_CHECK_OUT, CMD_CHECK_IN, CMD_CANCEL_CHECKOUT, CMD_GET_LATEST]),
    ("Cascadia Sync", [CMD_SYNC_PROPERTIES, CMD_PUSH]),
    ("Cascadia Browse", [CMD_SEARCH, CMD_STATUS]),
    ("Cascadia Settings", [CMD_SETTINGS]),
]

MENU_COMMANDS = [
    CMD_CONNECT, "Separator",
    CMD_NEW_PART, CMD_LINK, "Separator",
    CMD_CHECK_OUT, CMD_CHECK_IN, CMD_CANCEL_CHECKOUT, CMD_GET_LATEST, "Separator",
    CMD_SYNC_PROPERTIES, CMD_PUSH, "Separator",
    CMD_SEARCH, CMD_STATUS, "Separator",
    CMD_SETTINGS,
]

# The PLM link is stored in the FreeCAD document's Meta dictionary (persisted
# in Document.xml inside the .FCStd). Same vocabulary as the SolidWorks
# CascadiaPLM_* custom properties so both connectors read alike.
META_PREFIX = "CascadiaPLM_"

NATIVE_EXTENSIONS = (".fcstd",)

# Interchange formats FreeCAD can import, best first (solids before meshes).
IMPORTABLE_EXTENSIONS = (
    ".step", ".stp", ".brep", ".brp", ".iges", ".igs",
    ".glb", ".gltf", ".stl", ".obj", ".3mf", ".dae", ".ply", ".off",
)

DEFAULT_CASCADIA_URL = "http://localhost:3000"
API_KEY_PATTERN = r"^csc_[0-9a-f]{40}$"

WEB_APP_NAME = "Cascadia PLM"


def _appdata() -> str:
    return os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")


def get_data_dir() -> str:
    """%AppData%\\Cascadia\\FreeCAD - config, logs, credential fallback."""
    path = os.path.join(_appdata(), COMPANY_NAME, PRODUCT_SUBDIR)
    os.makedirs(path, exist_ok=True)
    return path


def get_logs_dir() -> str:
    path = os.path.join(get_data_dir(), "Logs")
    os.makedirs(path, exist_ok=True)
    return path


def get_temp_dir() -> str:
    """%TEMP%\\CascadiaFreeCAD - STEP/PNG derivatives awaiting upload."""
    path = os.path.join(tempfile.gettempdir(), "CascadiaFreeCAD")
    os.makedirs(path, exist_ok=True)
    return path


def default_workspace_root() -> str:
    """Documents\\Cascadia - shared with the SolidWorks add-in (per-design subfolders)."""
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            # CSIDL_PERSONAL = 5 (My Documents, honours redirection)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
                docs = buf.value
        except Exception:
            pass
    return os.path.join(docs, COMPANY_NAME)


def resources_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "resources")


def icon_path(name: str) -> str:
    return os.path.join(resources_dir(), "icons", name)
