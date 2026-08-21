"""Reads/writes the DocumentLink on a FreeCAD document (port of DocumentLinkService).

The link lives in ``doc.Meta`` (CascadiaPLM_* keys) - persisted in
Document.xml inside the .FCStd, so it survives copies and renames just like
SolidWorks custom properties. ``doc.Meta`` returns a copy, so every write
assigns the whole dict back.
"""
from __future__ import annotations

from typing import Dict, Optional

from ..plm.document_link import DocumentLink
from ..plm.logger import Logger


def get_meta(doc) -> Dict[str, str]:
    try:
        return dict(doc.Meta)
    except Exception:  # noqa: BLE001
        return {}


def set_meta(doc, meta: Dict[str, str]) -> None:
    doc.Meta = {str(k): ("" if v is None else str(v)) for k, v in meta.items()}


def get_meta_value(doc, key: str) -> Optional[str]:
    v = get_meta(doc).get(key)
    v = v.strip() if isinstance(v, str) else None
    return v or None


def set_meta_value(doc, key: str, value: str) -> None:
    meta = get_meta(doc)
    meta[key] = value
    set_meta(doc, meta)


def delete_meta_value(doc, key: str) -> None:
    meta = get_meta(doc)
    if key in meta:
        del meta[key]
        set_meta(doc, meta)


class DocumentLinkService:
    def __init__(self, logger: Logger) -> None:
        self._logger = logger

    def read(self, doc) -> Optional[DocumentLink]:
        return DocumentLink.from_meta(get_meta(doc))

    def write(self, doc, link: DocumentLink) -> None:
        set_meta(doc, link.apply_to_meta(get_meta(doc)))

    def clear(self, doc) -> None:
        set_meta(doc, DocumentLink.cleared_meta(get_meta(doc)))
        self._logger.info("Cleared Cascadia link from document")
