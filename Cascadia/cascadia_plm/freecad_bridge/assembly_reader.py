"""Reads an assembly document's component tree (GUI thread, no writes).

How FreeCAD 1.1 lays an assembly out, probed on real documents:

- Components are ``App::Link`` / ``Assembly::AssemblyLink`` members of the
  ``Assembly::AssemblyObject``'s ``Group``. The Meta that carries the Cascadia
  link belongs to the linked object's DOCUMENT, so a document is a component.
- ``Group`` lists the members of a nested ``App::DocumentObjectGroup`` as well
  as the group itself: every container walk needs its own ``seen`` set or
  grouped parts count twice.
- ``Link.ElementCount`` > 0 is an array: that many instances, one object.
- A link may point at another link (whose own array count multiplies).
- An ``AssemblyLink`` carries COPIES of the sub-assembly's links in its own
  Group. Follow ``LinkedObject`` to the real assembly instead.
- A link whose file could not be loaded has ``LinkedObject`` None; the file
  name survives only in ``getStatusString()``.
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import FreeCAD as App

from ..plm.assembly import BROKEN, EXTERNAL, LOCAL, MAX_DEPTH, MAX_PATHS, AssemblyTree, CadComponent
from ..plm.logger import Logger
from . import documents
from .document_link_service import DocumentLinkService

_LINK_TYPES = ("App::Link", "App::LinkPython", "Assembly::AssemblyLink")
_GROUP_TYPES = ("App::DocumentObjectGroup", "App::DocumentObjectGroupPython")
_CONTAINER_TYPES = ("App::Part",) + documents.ASSEMBLY_TYPE_IDS


def cad_system() -> str:
    return "FreeCAD " + ".".join(str(v) for v in App.Version()[:3])


def _linked_object(o: Any) -> Any:
    target = getattr(o, "LinkedObject", None)
    # A link to a sub-element reads as (object, subname).
    return target[0] if isinstance(target, tuple) else target


def _resolve_link(o: Any) -> Tuple[Any, int, Any]:
    """Follow links to the real object: (object | None, instances, last link)."""
    count = 1
    current, last, hops = o, o, 0
    while current is not None and current.TypeId in _LINK_TYPES and hops < MAX_DEPTH:
        count *= max(1, int(getattr(current, "ElementCount", 0) or 0))
        last, current, hops = current, _linked_object(current), hops + 1
    return current, count, last


def _members(container: Any) -> List[Any]:
    """Direct members with plain groups dissolved, each once."""
    out: List[Any] = []
    seen: Set[str] = set()

    def add(objects: Any) -> None:
        for o in objects or []:
            if o is None or o.Name in seen:
                continue
            seen.add(o.Name)
            if o.TypeId in _GROUP_TYPES:
                add(o.Group)
            else:
                out.append(o)

    add(container.ElementList if container.TypeId == "App::LinkGroup" else getattr(container, "Group", []))
    return out


def _has_solid(o: Any) -> bool:
    if o.TypeId.startswith(("App::", "Sketcher::")):
        return False
    try:
        return bool(o.Shape.Solids)
    except Exception:  # noqa: BLE001
        return False


def _is_container(o: Any) -> bool:
    return o.TypeId in _CONTAINER_TYPES or o.TypeId == "App::LinkGroup"


class AssemblyReader:
    def __init__(self, links: DocumentLinkService, logger: Logger) -> None:
        self._links = links
        self._logger = logger

    def read(self, doc: Any) -> AssemblyTree:
        tree = AssemblyTree(file_path=documents.doc_path(doc))
        assemblies = [o for o in doc.Objects if o.TypeId in documents.ASSEMBLY_TYPE_IDS]
        # An assembly another container holds is reached through that container.
        roots = [a for a in assemblies if not any(_is_container(p) for p in a.InList)]
        found: Dict[str, CadComponent] = {}
        for root in roots or assemblies:
            self._walk(_members(root), doc, True, [], found, 1)
        tree.components = list(found.values())
        return tree

    def _walk(self, objects: List[Any], owner: Any, own_file: bool, path: List[str],
              found: Dict[str, CadComponent], depth: int) -> None:
        """Merge ``objects`` into ``found``. ``owner`` is the document they
        live in; ``own_file`` is False inside a sub-assembly's document."""
        if depth > MAX_DEPTH:
            return
        names = {o.Name for o in objects}
        for o in objects:
            target, count, last = _resolve_link(o) if o.TypeId in _LINK_TYPES else (o, 1, o)
            here = path + [o.Name]
            if target is None:
                self._broken(o, last, count, here, found)
            elif target.Document.Name != owner.Name:
                self._external(target, count, here, found, depth)
            elif _is_container(target):
                self._local(target, owner, own_file, count, here, found, depth)
            elif own_file and _has_solid(target) and not (
                    target is o and any(p.Name in names and _has_solid(p) for p in o.InList)):
                # A solid another one here consumes (a Cut's Base) is not a part.
                self._merge(found, CadComponent(kind=LOCAL, key=target.Name, label=target.Label), count, here,
                            target.Name)

    @staticmethod
    def _merge(found: Dict[str, CadComponent], fresh: CadComponent, count: int, path: List[str],
               object_name: Optional[str]) -> CadComponent:
        c = found.setdefault(f"{fresh.kind}:{fresh.key}", fresh)
        c.quantity += count
        if object_name:
            c.object_names.add(object_name)
        if len(c.occurrence_paths) < MAX_PATHS:
            c.occurrence_paths.append(path[-MAX_DEPTH:])
        return c

    def _external(self, target: Any, count: int, path: List[str], found: Dict[str, CadComponent],
                  depth: int) -> None:
        doc = target.Document
        file_path = documents.doc_path(doc)
        key = os.path.normcase(os.path.abspath(file_path)) if file_path else doc.Name
        known = f"{EXTERNAL}:{key}" in found
        c = self._merge(found, CadComponent(kind=EXTERNAL, key=key, label=doc.Label, file_path=file_path or None,
                                            link=self._links.read(doc)), count, path, target.Name)
        if not known and _is_container(target):
            children: Dict[str, CadComponent] = {}
            self._walk(_members(target), doc, False, path, children, depth + 1)
            c.children = list(children.values())

    def _local(self, target: Any, owner: Any, own_file: bool, count: int, path: List[str],
               found: Dict[str, CadComponent], depth: int) -> None:
        children: Dict[str, CadComponent] = {}
        self._walk(_members(target), owner, own_file, path, children, depth + 1)
        # Its own bodies are what the container IS; only linked documents (or
        # containers of them) are structure.
        kept = [c for c in children.values() if c.kind != LOCAL or c.children]
        if not kept and not (own_file and children):
            return
        c = self._merge(found, CadComponent(kind=LOCAL, key=target.Name, label=target.Label), count, path,
                        target.Name)
        c.children = kept

    def _broken(self, o: Any, last: Any, count: int, path: List[str], found: Dict[str, CadComponent]) -> None:
        try:
            status = last.getStatusString()
        except Exception:  # noqa: BLE001
            status = ""
        m = re.search(r"Linked file:\s*(.+)", status or "")
        missing = m.group(1).strip() if m else None
        self._logger.warning(f"Unresolved link {o.Label}: {status!r}")
        label = os.path.basename(missing) if missing else o.Label
        self._merge(found, CadComponent(kind=BROKEN, key=missing or o.Name, label=label, detail=missing),
                    count, path, None)
