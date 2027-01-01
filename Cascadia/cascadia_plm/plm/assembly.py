"""What an assembly document contains, independent of FreeCAD.

``freecad_bridge/assembly_reader.py`` turns a live document into
``CadComponent`` nodes; this module derives the two things Push sends from them:

- the flat component list behind the PDM BOM (``flatten_components``), and
- the CAD structure snapshot stored on the native file version
  (``build_structure_snapshot``, contract schemaVersion 2 in Cascadia-App's
  docs/connectors/cad-structure-snapshots.md).
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from .document_link import DocumentLink

EXTERNAL = "external"  # another document: a candidate BOM line
LOCAL = "local"        # modelled inside the assembly file: no document, so no item of its own
BROKEN = "broken"      # a link whose document could not be loaded

# Server-side caps (cadFileStructureSchema).
MAX_ROWS = 20000
MAX_REFERENCES = 5000
MAX_PATHS = 1000
MAX_DEPTH = 64
MAX_BYTES = 8 * 1024 * 1024


@dataclass
class CadComponent:
    """One distinct component under one parent; instances are merged."""

    kind: str = EXTERNAL
    # Identity under the parent: the normalised document path, or the object name.
    key: str = ""
    label: str = ""
    file_path: Optional[str] = None
    link: Optional[DocumentLink] = None
    quantity: int = 0
    # Objects of the document that are instanced. More than one means the
    # quantity adds up different bodies of the same file.
    object_names: Set[str] = field(default_factory=set)
    occurrence_paths: List[List[str]] = field(default_factory=list)
    children: List["CadComponent"] = field(default_factory=list)
    detail: Optional[str] = None  # BROKEN: what FreeCAD says about it

    @property
    def file_name(self) -> str:
        return os.path.basename(self.file_path) if self.file_path else self.label


@dataclass
class AssemblyTree:
    file_path: str = ""
    components: List[CadComponent] = field(default_factory=list)

    @property
    def file_name(self) -> str:
        return os.path.basename(self.file_path)

    @property
    def broken(self) -> List[CadComponent]:
        """Unloadable links that would make this assembly's own counts wrong.
        One inside a sub-assembly does not: that BOM belongs to the
        sub-assembly's document."""
        return _collect(self.components, BROKEN)

    @property
    def local_parts(self) -> List[CadComponent]:
        return [c for c in _collect(self.components, LOCAL) if not c.children]


def _collect(components: List[CadComponent], kind: str) -> List[CadComponent]:
    out: List[CadComponent] = []
    for c in components:
        if c.kind == kind:
            out.append(c)
        if c.kind == LOCAL:
            out.extend(_collect(c.children, kind))
    return out


def set_link(components: List[CadComponent], key: str, link: DocumentLink) -> None:
    """Record the item a component got after the tree was read, wherever it is used."""
    for c in components:
        if c.kind == EXTERNAL and c.key == key:
            c.link = link
        set_link(c.children, key, link)


def flatten_components(components: List[CadComponent]) -> List[CadComponent]:
    """The assembly's single-level BOM: linked documents, with containers that
    only exist inside the assembly file (App::Part, groups) dissolved into it
    and their quantities multiplied through. Sub-assemblies stay one line."""
    merged: Dict[str, CadComponent] = {}

    def walk(nodes: List[CadComponent], factor: int) -> None:
        for c in nodes:
            if c.kind == LOCAL:
                walk(c.children, factor * c.quantity)
            elif c.kind == EXTERNAL:
                m = merged.get(c.key)
                if m is None:
                    m = merged[c.key] = CadComponent(kind=EXTERNAL, key=c.key, label=c.label,
                                                     file_path=c.file_path, link=c.link)
                m.quantity += factor * c.quantity
                m.object_names |= c.object_names

    walk(components, 1)
    return list(merged.values())


def _relative(path: str, base_dir: str) -> str:
    """Relative to the assembly, so the snapshot does not depend on (or
    publish) where one user keeps their workspace. Another drive: name only."""
    try:
        return os.path.relpath(path, base_dir) if base_dir else os.path.basename(path)
    except ValueError:
        return os.path.basename(path)


def build_structure_snapshot(tree: AssemblyTree, cad_system: str, generator: str) -> Optional[Dict[str, Any]]:
    """The strict PUT /files/{id}/structure body, or None when the tree is
    empty or over the server's caps (a truncated structure would read as the
    whole one). Rows are pre-order: a parent always precedes its children."""
    rows: List[Dict[str, Any]] = []
    references: List[Dict[str, Any]] = []
    used: Set[str] = set()
    base_dir = os.path.dirname(tree.file_path)

    def walk(nodes: List[CadComponent], parent_key: Optional[str], parent_ident: str, depth: int) -> bool:
        if depth > MAX_DEPTH:
            return not nodes
        for c in nodes:
            path = _relative(c.file_path, base_dir) if c.file_path else None
            ident = f"{parent_ident}/{c.kind}:{path or c.key}"
            row_key = hashlib.sha1(ident.encode("utf-8")).hexdigest()
            if row_key in used:  # same file name on two drives: only the full path tells them apart
                row_key = hashlib.sha1(f"{ident}|{c.key}".encode("utf-8")).hexdigest()
            used.add(row_key)
            name = (os.path.splitext(c.file_name)[0] if c.file_path else c.label) or c.key
            row: Dict[str, Any] = {
                "rowKey": row_key, "parentRowKey": parent_key,
                "class": "local" if c.kind == LOCAL else "external",
                "name": name[:1000], "label": (c.label or name)[:1000], "quantity": c.quantity,
                "occurrencePaths": c.occurrence_paths[:MAX_PATHS],
            }
            if c.link is not None and c.link.item_number:
                row["itemNumber"] = c.link.item_number[:200]
            rows.append(row)
            if len(rows) > MAX_ROWS:
                return False
            if parent_key is None and path:  # direct references only
                references.append({"path": path[:2000], "fileName": c.file_name[:500],
                                   "occurrencePaths": c.occurrence_paths[:MAX_PATHS]})
            if not walk(c.children, row_key, ident, depth + 1):
                return False
        return True

    if not tree.components or not walk(tree.components, None, "", 1) or len(references) > MAX_REFERENCES:
        return None
    snapshot: Dict[str, Any] = {"schemaVersion": 2, "cadSystem": cad_system, "generator": generator, "rows": rows}
    if references:
        snapshot["references"] = references
    if len(json.dumps(snapshot).encode("utf-8")) > MAX_BYTES:
        return None
    return snapshot
