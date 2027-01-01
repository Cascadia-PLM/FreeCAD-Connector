"""Document plumbing: active doc, paths, save/reload/open/import/close.

FreeCAD reads a .FCStd fully at load and does not keep the file open, so
(unlike SolidWorks) the local file can be replaced while the document is
loaded; ``reload`` then pulls the new bytes in via ``Document.restore()``.
"""
from __future__ import annotations

import contextlib
import os
from typing import Iterator, List, Optional

import FreeCAD as App

try:  # GUI is optional (FreeCADCmd / tests)
    import FreeCADGui as Gui
except Exception:  # noqa: BLE001
    Gui = None  # type: ignore[assignment]

ASSEMBLY_TYPE_IDS = ("Assembly::AssemblyObject",)


def gui_up() -> bool:
    return bool(getattr(App, "GuiUp", False)) and Gui is not None


def active_document():
    try:
        if gui_up() and Gui.ActiveDocument is not None:
            return Gui.ActiveDocument.Document
        return App.ActiveDocument
    except Exception:  # noqa: BLE001
        return None


def doc_path(doc) -> str:
    try:
        return doc.FileName or ""
    except Exception:  # noqa: BLE001
        return ""


def is_saved(doc) -> bool:
    return bool(doc_path(doc))


def is_assembly(doc) -> bool:
    try:
        return any(o.TypeId in ASSEMBLY_TYPE_IDS for o in doc.Objects)
    except Exception:  # noqa: BLE001
        return False


def document_type_name(doc) -> str:
    return "Assembly" if is_assembly(doc) else "Part"


def is_modified(doc) -> bool:
    """Save-dirty flag (GUI document knows it; headless falls back to touched)."""
    try:
        if gui_up():
            gdoc = Gui.getDocument(doc.Name)
            if gdoc is not None:
                return bool(gdoc.Modified)
        return bool(doc.isTouched())
    except Exception:  # noqa: BLE001
        return False


def is_partial(doc) -> bool:
    """Loaded only as far as another document's links need it: objects nothing
    links to are missing, and FreeCAD will not save it."""
    return bool(getattr(doc, "Partial", False))


@contextlib.contextmanager
def unmodified_stay_so() -> Iterator[None]:
    """Reopening or saving a document marks the ones linking to it as
    modified, though nothing in them changed: undo that."""
    clean = [n for n, d in App.listDocuments().items() if gui_up() and not is_modified(d)]
    try:
        yield
    finally:
        for name in clean:
            if name in App.listDocuments():
                set_modified(App.getDocument(name), False)


def load_fully(doc):
    """The same document with everything in it, or None when that is not
    possible. FreeCAD closes and reopens a partial document (links into it
    survive; ``doc`` itself does not), announces that as a close, changes the
    active document, and marks the documents linking to it as modified - the
    last two are put back here."""
    if not is_partial(doc):
        return doc
    if gui_up() and is_modified(doc):
        return None  # reopening would throw those edits away
    active = App.ActiveDocument.Name if App.ActiveDocument is not None else None
    try:
        with unmodified_stay_so():
            full = App.openDocument(doc.FileName, True)  # hidden: no window for it
    except Exception:  # noqa: BLE001
        full = None
    if active and active in App.listDocuments():
        activate(App.getDocument(active))
    return full if full is not None and not is_partial(full) else None


def save(doc) -> bool:
    """Save in place (document must have a FileName). Returns True on success."""
    if not doc_path(doc) or is_partial(doc):  # FreeCAD skips a partial document without an error
        return False
    try:
        doc.save()
        set_modified(doc, False)  # FreeCAD leaves the flag as it was
        return True
    except Exception:  # noqa: BLE001
        return False


def save_as(doc, path: str) -> bool:
    try:
        doc.saveAs(path)
        set_modified(doc, False)
        return True
    except Exception:  # noqa: BLE001
        return False


def reload(doc) -> bool:
    """Re-read the document from disk (FreeCAD's Revert)."""
    try:
        doc.restore()
        if gui_up():
            try:
                Gui.getDocument(doc.Name).ActiveView.fitAll()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
        return True
    except Exception:  # noqa: BLE001
        return False


def close(doc) -> None:
    try:
        App.closeDocument(doc.Name)
    except Exception:  # noqa: BLE001
        pass


def open_document(path: str):
    """Open a .FCStd. Returns the document (or None)."""
    try:
        doc = App.openDocument(path)
    except Exception:  # noqa: BLE001
        return None
    _activate(doc)
    return doc


def import_file(path: str):
    """Bring interchange geometry (STEP/IGES/BREP/STL/GLB/...) into a NEW document.

    Uses FreeCAD's registered importer for the extension; the new document is
    named after the file. Returns the document (or None).
    """
    try:
        return import_document(path)
    except Exception:  # noqa: BLE001
        return None


def import_document(path: str):
    """``import_file`` for callers that need to know why it failed: raises FreeCAD's own error.

    A failing importer has usually created its (empty) document already - that
    stray is closed here, so a refused file leaves nothing behind.
    """
    before = set(App.listDocuments().keys())
    try:
        App.loadFile(path)
    except Exception:
        for name in set(App.listDocuments().keys()) - before:
            close(App.getDocument(name))
        raise
    after = set(App.listDocuments().keys())
    new_names = [n for n in after - before]
    doc = App.getDocument(new_names[0]) if new_names else App.ActiveDocument
    if doc is not None:
        try:
            doc.recompute()
        except Exception:  # noqa: BLE001
            pass
        _activate(doc)
    return doc


def activate(doc, fit_view: bool = False) -> None:
    """Make ``doc`` the active document. ``fit_view`` also zooms its 3D view to fit: right
    for a document that was just opened, wrong for one the user is working in."""
    try:
        App.setActiveDocument(doc.Name)
        if gui_up():
            Gui.ActiveDocument = Gui.getDocument(doc.Name)
            if fit_view:
                try:
                    Gui.SendMsgToActiveView("ViewFit")
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass


def _activate(doc) -> None:
    activate(doc, fit_view=True)


def set_modified(doc, modified: bool) -> None:
    """Set the GUI's "has unsaved changes" flag. Headless FreeCAD keeps no such flag: no-op."""
    if not gui_up():
        return
    try:
        Gui.getDocument(doc.Name).Modified = modified
    except Exception:  # noqa: BLE001
        pass


def find_document_by_path(path: str):
    """An already-open document whose FileName matches (case-insensitive)."""
    target = os.path.normcase(os.path.abspath(path))
    for doc in App.listDocuments().values():
        if doc_path(doc) and os.path.normcase(os.path.abspath(doc.FileName)) == target:
            return doc
    return None


def top_level_shape_objects(doc) -> List:
    """Objects that contribute geometry to the document as a whole: shape-bearing
    objects no other shape-bearing object consumes (Body over its features,
    a Cut over its Base/Tool, a Link over nothing). Good enough for mass and
    STEP export without needing GUI visibility."""
    try:
        objects = list(doc.Objects)
    except Exception:  # noqa: BLE001
        return []
    candidates = []
    for o in objects:
        if o.TypeId.startswith(("App::Origin", "App::Plane", "App::Line", "App::Point", "Sketcher::", "Spreadsheet::",
                                "App::DocumentObjectGroup", "TechDraw::")):
            continue
        shape = getattr(o, "Shape", None)
        if shape is None:
            continue
        try:
            if shape.isNull():
                continue
        except Exception:  # noqa: BLE001
            continue
        candidates.append(o)
    tops = []
    for o in candidates:
        consumed = False
        for parent in o.InList:
            if getattr(parent, "Shape", None) is not None and parent in candidates:
                consumed = True
                break
            if parent.TypeId in ASSEMBLY_TYPE_IDS:
                consumed = False  # the assembly container itself is not a consumer for our purposes
        if not consumed:
            tops.append(o)
    return tops
