"""The connector's method table: what the Cascadia CAD Bridge can ask this FreeCAD to do.

FreeCAD-aware and GUI-free. Every method takes the request's ``params`` object
and returns the ``result`` object; the dispatcher has already put it on the
GUI thread, so it may touch FreeCAD freely. Whatever goes wrong is raised as
``RpcError(code, message)``.

Document addressing: ``path`` (absolute, matched like
``documents.find_document_by_path`` - case-insensitive on Windows) wins over
``name`` (FreeCAD's internal document name); with neither, the active document.

Nothing here saves or prompts on its own initiative: the bridge decides when a
document is saved, discarded or checked in.
"""
from __future__ import annotations

import contextlib
import os
import zipfile
from typing import Any, Callable, ContextManager, Dict, Optional, Sequence

import FreeCAD as App

from .. import config as cfg
from ..freecad_bridge import documents, export
from ..freecad_bridge.document_link_service import DocumentLinkService, get_meta
from ..plm.document_link import DocumentLink
from ..plm.logger import Logger
from .server import PROTOCOL_VERSION, Method, RpcError

Params = Dict[str, Any]

STEP_EXTENSIONS = (".step", ".stp")
PNG_EXTENSIONS = (".png",)
THUMBNAIL_DEFAULT_SIZE, THUMBNAIL_MIN_SIZE, THUMBNAIL_MAX_SIZE = 512, 64, 2048

# Link on the wire (camelCase) <-> DocumentLink attribute.
_LINK_FIELDS = (("itemId", "item_id"), ("masterId", "master_id"), ("itemNumber", "item_number"),
                ("revision", "revision"), ("state", "state"), ("designId", "design_id"),
                ("branchId", "branch_id"), ("fileId", "file_id"), ("lastSync", "last_sync"))
_READ_ONLY_LINK_FIELDS = ("lastSync",)  # stamped by the write itself


# ----------------------------------------------------------------------
# Wire <-> FreeCAD helpers
# ----------------------------------------------------------------------

def link_to_wire(link: Optional[DocumentLink]) -> Optional[Dict[str, Optional[str]]]:
    if link is None:
        return None
    return {wire: (getattr(link, attr) or None) for wire, attr in _LINK_FIELDS}


def link_from_wire(value: Any) -> DocumentLink:
    """A whole Link replaces the stored one: a field that is absent, null or blank is removed."""
    if not isinstance(value, dict):
        raise RpcError("invalid_params", "'link' must be an object.")
    fields: Dict[str, Optional[str]] = {}
    for wire, attr in _LINK_FIELDS:
        if wire in _READ_ONLY_LINK_FIELDS:
            continue
        raw = value.get(wire)
        if raw is not None and not isinstance(raw, str):
            raise RpcError("invalid_params", f"'link.{wire}' must be a string or null.")
        fields[attr] = (raw or "").strip() or None
    if not fields["item_id"]:
        raise RpcError("invalid_params", "'link.itemId' is required.")
    return DocumentLink(**fields)  # type: ignore[arg-type]


def _text(params: Params, key: str) -> Optional[str]:
    """An optional string parameter; null counts as absent."""
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RpcError("invalid_params", f"'{key}' must be a non-empty string.")
    return value


def _absolute_path(params: Params, key: str, extensions: Optional[Sequence[str]] = None) -> str:
    """A required absolute path, normalised to the platform's separators."""
    path = _text(params, key)
    if path is None:
        raise RpcError("invalid_params", f"'{key}' is required.")
    if not os.path.isabs(path):
        raise RpcError("invalid_params", f"'{key}' must be an absolute path.")
    if extensions is not None and os.path.splitext(path)[1].lower() not in extensions:
        raise RpcError("invalid_params", f"'{key}' must end in {' or '.join(extensions)}.")
    return os.path.abspath(path)


def _freecad(action: str, fn: Callable[[], Any]) -> Any:
    """Run one FreeCAD call; whatever it raises becomes ``failed``, in FreeCAD's own words."""
    try:
        return fn()
    except RpcError:
        raise
    except Exception as ex:  # noqa: BLE001 - FreeCAD raises anything from OSError to Base.FreeCADError
        raise RpcError("failed", f"FreeCAD could not {action}: {str(ex).strip() or type(ex).__name__}") from ex


def _is_fcstd(path: str) -> bool:
    """Whether ``path`` is a readable .FCStd: a zip archive (whose directory is written last, so a
    partial copy has none) that holds a Document.xml."""
    try:
        with zipfile.ZipFile(path) as archive:
            return "Document.xml" in archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def _make_parent_dir(target: str) -> None:
    _freecad("create the target folder", lambda: os.makedirs(os.path.dirname(target), exist_ok=True))


# ----------------------------------------------------------------------
# The method table
# ----------------------------------------------------------------------

class ConnectorMethods:
    """``table()`` is the dict the server dispatches on.

    ``on_changed`` is told after a document was opened, reloaded, closed or (un)linked, so the
    standalone workbench can refresh its status bar. ``quiet`` wraps the two operations FreeCAD
    announces to observers as "document deleted" - close and reload - so that the workbench's
    check-in-on-close prompt stays silent for them. Both are supplied by ``autostart`` in the GUI;
    headless there is no workbench to tell.
    """

    def __init__(self, logger: Logger, on_changed: Optional[Callable[[], None]] = None,
                 quiet: Optional[Callable[[], ContextManager[Any]]] = None) -> None:
        self._logger = logger
        self._links = DocumentLinkService(logger)
        self._on_changed = on_changed
        self._quiet = quiet or contextlib.nullcontext

    def table(self) -> Dict[str, Method]:
        return {
            "app.info": self.app_info,
            "documents.list": self.documents_list,
            "document.open": self.document_open,
            "document.activate": self.document_activate,
            "document.save": self.document_save,
            "document.saveAs": self.document_save_as,
            "document.reload": self.document_reload,
            "document.close": self.document_close,
            "document.getLink": self.document_get_link,
            "document.setLink": self.document_set_link,
            "document.clearLink": self.document_clear_link,
            "document.exportStep": self.document_export_step,
            "document.exportThumbnail": self.document_export_thumbnail,
        }

    # ---- application ----

    def app_info(self, params: Params) -> Dict[str, Any]:
        active = documents.active_document()
        return {"app": "freecad", "protocol": PROTOCOL_VERSION, "connectorVersion": cfg.ADDON_VERSION,
                "freecadVersion": ".".join(App.Version()[:3]), "pid": os.getpid(), "guiUp": documents.gui_up(),
                "activeDocument": active.Name if active is not None else None,
                "nativeExtensions": list(cfg.NATIVE_EXTENSIONS),
                "importableExtensions": list(cfg.IMPORTABLE_EXTENSIONS)}

    def documents_list(self, params: Params) -> Dict[str, Any]:
        return {"documents": [self._info(doc) for doc in App.listDocuments().values()]}

    # ---- open / activate / save / reload / close ----

    def document_open(self, params: Params) -> Dict[str, Any]:
        path = _absolute_path(params, "path")
        doc = documents.find_document_by_path(path)
        imported = False
        if doc is not None:
            # FreeCAD itself only recognises an open file by the exact spelling of its path and
            # would open a second copy under any other; this lookup is what keeps it to one.
            self._activate(doc)
        else:
            extension = os.path.splitext(path)[1].lower()
            if extension not in cfg.NATIVE_EXTENSIONS and extension not in cfg.IMPORTABLE_EXTENSIONS:
                raise RpcError("invalid_params", f"FreeCAD cannot open '{extension or path}' files.")
            if not os.path.isfile(path):
                raise RpcError("not_found", f"File not found: {path}")
            imported = extension not in cfg.NATIVE_EXTENSIONS
            doc = self._load(path, imported)
            self._logger.info(f"Connector: {'imported' if imported else 'opened'} {path} as {doc.Name}")
        self._changed()
        return {"document": self._info(doc), "imported": imported}

    def document_activate(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        self._activate(doc)
        return {"document": self._info(doc)}

    def document_save(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        self._file_of(doc)
        _freecad("save the document", doc.save)
        documents.set_modified(doc, False)
        self._logger.info(f"Connector: saved {doc.Name}")
        return {"document": self._info(doc)}

    def document_save_as(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        target = _absolute_path(params, "target", cfg.NATIVE_EXTENSIONS)
        other = documents.find_document_by_path(target)
        if other is not None and other.Name != doc.Name:
            # Two documents on one file would make every later ``path`` ambiguous.
            raise RpcError("failed", f"Another open document ({other.Name}) is already saved as {target}.")
        _make_parent_dir(target)
        _freecad("save the document", lambda: doc.saveAs(target))
        documents.set_modified(doc, False)
        self._logger.info(f"Connector: saved {doc.Name} as {target}")
        return {"document": self._info(doc)}

    def document_reload(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        path = self._file_of(doc)
        # Document.restore() empties the document before it reads the file, so a file that is
        # missing or half-written would leave an empty document behind. Look first.
        if not os.path.isfile(path):
            raise RpcError("failed", f"The document's file no longer exists: {path}")
        if not _is_fcstd(path):
            raise RpcError("failed", f"Not a complete FreeCAD document (it may still be being written): {path}")
        with self._quiet():
            _freecad("reload the document", doc.restore)
        documents.set_modified(doc, False)
        self._logger.info(f"Connector: reloaded {doc.Name} from {path}")
        self._changed()
        return {"document": self._info(doc)}

    def document_close(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        name = doc.Name
        with self._quiet():
            _freecad("close the document", lambda: App.closeDocument(name))
        self._logger.info(f"Connector: closed {name}")
        self._changed()
        return {"closed": True}

    # ---- the PLM link (CascadiaPLM_* in doc.Meta) ----

    def document_get_link(self, params: Params) -> Dict[str, Any]:
        return {"link": link_to_wire(self._links.read(self._document(params)))}

    def document_set_link(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        link = link_from_wire(params.get("link"))
        self._write_meta(doc, lambda: self._links.write(doc, link))
        self._logger.info(f"Connector: linked {doc.Name} to item {link.item_number or link.item_id}")
        return {"link": link_to_wire(self._links.read(doc))}

    def document_clear_link(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        self._write_meta(doc, lambda: self._links.clear(doc))
        return {"link": None}

    # ---- derivatives ----

    def document_export_step(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        target = _absolute_path(params, "target", STEP_EXTENSIONS)
        solids = documents.top_level_shape_objects(doc)
        if not solids:
            return {"exported": False, "path": None}  # nothing to export is an answer, not an error
        _make_parent_dir(target)
        _freecad("export STEP", lambda: export.write_step(solids, target))
        self._logger.info(f"Connector: exported {doc.Name} to {target}")
        return {"exported": True, "path": target}

    def document_export_thumbnail(self, params: Params) -> Dict[str, Any]:
        doc = self._document(params)
        target = _absolute_path(params, "target", PNG_EXTENSIONS)
        size = params.get("size", THUMBNAIL_DEFAULT_SIZE)
        if isinstance(size, bool) or not isinstance(size, (int, float)):
            raise RpcError("invalid_params", "'size' must be a number of pixels.")
        size = min(max(int(size), THUMBNAIL_MIN_SIZE), THUMBNAIL_MAX_SIZE)
        if not documents.gui_up():
            return {"exported": False, "path": None}  # no 3D view to render without the GUI
        _make_parent_dir(target)
        exported = _freecad("render the thumbnail", lambda: export.write_png(doc, target, size))
        return {"exported": bool(exported), "path": target if exported else None}

    # ---- internals ----

    def _document(self, params: Params):
        """The document a request addresses: by ``path``, else by ``name``, else the active one."""
        path, name = _text(params, "path"), _text(params, "name")
        if path is not None:
            if not os.path.isabs(path):
                raise RpcError("invalid_params", "'path' must be an absolute path.")
            doc = documents.find_document_by_path(path)
            if doc is None:
                raise RpcError("not_found", f"No open document is saved as {path}")
        elif name is not None:
            doc = App.listDocuments().get(name)
            if doc is None:
                raise RpcError("not_found", f"No open document is named {name}")
        else:
            doc = documents.active_document()
            if doc is None:
                raise RpcError("not_found", "There is no active document.")
        return doc

    def _load(self, path: str, importing: bool):
        """Open - or import - ``path`` as a new document. A file FreeCAD refuses leaves the session
        as it was: FreeCAD activates the document it is about to fill, and when it gives up on
        that one it leaves no document active at all."""
        active = documents.active_document()
        already_open = set(App.listDocuments())
        try:
            if importing:
                doc = _freecad("import the file", lambda: documents.import_document(path))
                if doc is None or doc.Name in already_open:
                    raise RpcError("failed", f"FreeCAD imported {path} without creating a document.")
            else:
                doc = _freecad("open the file", lambda: App.openDocument(path))
                self._activate(doc, fit_view=True)
            return doc
        except RpcError:
            if active is not None:
                documents.activate(active)
            raise

    def _file_of(self, doc) -> str:
        path = documents.doc_path(doc)
        if not path:
            raise RpcError("not_saved", f"Document {doc.Name} has never been saved to a file.")
        return path

    def _info(self, doc) -> Dict[str, Any]:
        path = documents.doc_path(doc)
        active = documents.active_document()
        return {"name": doc.Name, "label": doc.Label, "path": os.path.abspath(path) if path else None,
                "modified": documents.is_modified(doc), "active": active is not None and active.Name == doc.Name,
                "kind": documents.document_type_name(doc), "link": link_to_wire(self._links.read(doc))}

    def _activate(self, doc, fit_view: bool = False) -> None:
        documents.activate(doc, fit_view=fit_view)
        active = documents.active_document()
        if active is None or active.Name != doc.Name:
            raise RpcError("failed", f"FreeCAD could not activate document {doc.Name}.")

    def _write_meta(self, doc, write: Callable[[], None]) -> None:
        """Run a ``doc.Meta`` write and flag the document as unsaved if it changed anything: the
        link only reaches the file with the next save, and FreeCAD must offer that save on close."""
        before = get_meta(doc)
        _freecad("write the document's metadata", write)
        if get_meta(doc) != before:
            documents.set_modified(doc, True)
            self._changed()

    def _changed(self) -> None:
        if self._on_changed is None:
            return
        try:
            self._on_changed()
        except Exception as ex:  # noqa: BLE001 - a status-bar refresh must not fail a call that succeeded
            self._logger.warning(f"Connector: could not refresh the workbench: {ex}")
