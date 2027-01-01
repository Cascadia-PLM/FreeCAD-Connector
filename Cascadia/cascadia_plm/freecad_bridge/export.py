"""Derivative exports for the vault: STEP (web viewer pipeline) and PNG thumbnail.

``export_step`` / ``export_png`` name their own file in a folder and never
raise (the standalone commands treat derivatives as best-effort).
``write_step`` / ``write_png`` are the same exports to an exact path that
raise FreeCAD's error - for the connector, whose caller chose the path and
wants to know why it failed.
"""
from __future__ import annotations

import contextlib
import os
from typing import Iterator, List, Optional

from ..config import get_temp_dir
from ..plm.logger import Logger
from . import documents


def _stem(doc) -> str:
    path = documents.doc_path(doc)
    return os.path.splitext(os.path.basename(path))[0] if path else (doc.Name or "document")


@contextlib.contextmanager
def _writing(path: str, what: str) -> Iterator[None]:
    """Whatever is at ``path`` afterwards was written by this run - never a previous run's file,
    which would otherwise be uploaded as the derivative of geometry it does not show.

    The old file is emptied in place rather than deleted first: on Windows a deleted file's name
    stays taken for as long as a virus scanner still holds it open, and the export would fail.
    """
    if os.path.exists(path):
        open(path, "wb").close()
    try:
        yield
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            raise RuntimeError(f"{what} produced no file")
    except BaseException:
        try:
            os.remove(path)  # nothing half-written or empty is left where a result was expected
        except OSError:
            pass
        raise


def write_step(objects: List, path: str) -> None:
    """Export ``objects`` to exactly ``path`` as STEP. Raises when FreeCAD refuses or writes
    nothing (``Import.export`` of an empty selection returns quietly, without a file)."""
    import Import

    with _writing(path, "STEP export"):
        Import.export(objects, path)


def write_png(doc, path: str, size: int = 512) -> bool:
    """Render the document's 3D view to exactly ``path`` (``size`` x ``size``). False when there
    is no view to render (headless, or the active view is not 3D); raises when FreeCAD fails."""
    if not documents.gui_up():
        return False
    import FreeCADGui as Gui

    try:
        view = Gui.getDocument(doc.Name).ActiveView
    except Exception:  # noqa: BLE001 - a document without a GUI side (hidden) has nothing to render
        return False
    if view is None or not hasattr(view, "saveImage"):
        return False
    with _writing(path, "the 3D view"):
        view.saveImage(path, size, size, "White")
    return True


def export_step(doc, logger: Logger, out_dir: Optional[str] = None) -> Optional[str]:
    """Export the document's top-level solids to STEP. Returns the path or None."""
    tops = documents.top_level_shape_objects(doc)
    if not tops:
        logger.warning("STEP export skipped: document has no solid geometry")
        return None
    path = os.path.join(out_dir or get_temp_dir(), _stem(doc) + ".step")
    try:
        write_step(tops, path)
        return path
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"STEP export failed: {ex}")
        return None


def export_png(doc, logger: Logger, out_dir: Optional[str] = None, size: int = 512) -> Optional[str]:
    """Render the document's 3D view to a PNG (GUI only). Returns the path or None."""
    if not documents.gui_up():
        return None
    try:
        path = os.path.join(out_dir or get_temp_dir(), _stem(doc) + ".png")
        return path if write_png(doc, path, size) else None
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"PNG export failed: {ex}")
        return None
