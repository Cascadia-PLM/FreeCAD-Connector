"""Derivative exports for the vault: STEP (web viewer pipeline) and PNG thumbnail."""
from __future__ import annotations

import os
from typing import Optional

from ..config import get_temp_dir
from ..plm.logger import Logger
from . import documents


def _stem(doc) -> str:
    path = documents.doc_path(doc)
    return os.path.splitext(os.path.basename(path))[0] if path else (doc.Name or "document")


def export_step(doc, logger: Logger, out_dir: Optional[str] = None) -> Optional[str]:
    """Export the document's top-level solids to STEP. Returns the path or None."""
    tops = documents.top_level_shape_objects(doc)
    if not tops:
        logger.warning("STEP export skipped: document has no solid geometry")
        return None
    path = os.path.join(out_dir or get_temp_dir(), _stem(doc) + ".step")
    try:
        import Import

        Import.export(tops, path)
        if not os.path.exists(path):
            logger.warning("STEP export produced no file")
            return None
        return path
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"STEP export failed: {ex}")
        return None


def export_png(doc, logger: Logger, out_dir: Optional[str] = None, size: int = 512) -> Optional[str]:
    """Render the document's 3D view to a PNG (GUI only). Returns the path or None."""
    if not documents.gui_up():
        return None
    try:
        import FreeCADGui as Gui

        gdoc = Gui.getDocument(doc.Name)
        view = gdoc.ActiveView if gdoc is not None else None
        if view is None or not hasattr(view, "saveImage"):
            return None
        path = os.path.join(out_dir or get_temp_dir(), _stem(doc) + ".png")
        view.saveImage(path, size, size, "White")
        return path if os.path.exists(path) else None
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"PNG export failed: {ex}")
        return None
