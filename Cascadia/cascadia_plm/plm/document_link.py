"""The PLM link stored inside a FreeCAD document (port of DocumentLinkTypes.cs).

Stored as ``CascadiaPLM_*`` keys in ``doc.Meta`` - the same vocabulary as the
SolidWorks add-in's custom properties and the Fusion ``Cascadia/*`` attributes.

ItemId discipline (plan section 2.5): while working on a branch this is the
WORKING-COPY row id (branchItem.currentItemId), refreshed from every
checkout/create/update response. MasterId is the stable anchor used for
recovery via at-context.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Dict, Optional

from .. import config as cfg

P_ITEM_ID = cfg.META_PREFIX + "ItemId"
P_MASTER_ID = cfg.META_PREFIX + "MasterId"
P_ITEM_NUMBER = cfg.META_PREFIX + "ItemNumber"
P_REVISION = cfg.META_PREFIX + "Revision"
P_STATE = cfg.META_PREFIX + "State"
P_DESIGN_ID = cfg.META_PREFIX + "DesignId"
P_BRANCH_ID = cfg.META_PREFIX + "BranchId"
P_FILE_ID = cfg.META_PREFIX + "FileId"
P_LAST_SYNC = cfg.META_PREFIX + "LastSync"

ALL_LINK_KEYS = (P_ITEM_ID, P_MASTER_ID, P_ITEM_NUMBER, P_REVISION, P_STATE, P_DESIGN_ID,
                 P_BRANCH_ID, P_FILE_ID, P_LAST_SYNC)


@dataclass
class DocumentLink:
    item_id: str = ""
    master_id: Optional[str] = None
    item_number: Optional[str] = None
    revision: Optional[str] = None
    state: Optional[str] = None
    design_id: Optional[str] = None
    branch_id: Optional[str] = None
    # Advisory only - fileIds change on every version. Re-resolve before trusting.
    file_id: Optional[str] = None
    last_sync: Optional[str] = None  # ISO-8601 UTC

    @property
    def is_linked(self) -> bool:
        return bool(self.item_id)

    def copy(self) -> "DocumentLink":
        return DocumentLink(**self.__dict__)

    # ---- Meta dict (de)serialisation - pure, so the bridge stays thin ----

    @classmethod
    def from_meta(cls, meta: Dict[str, str]) -> Optional["DocumentLink"]:
        item_id = (meta.get(P_ITEM_ID) or "").strip()
        if not item_id:
            return None

        def g(k: str) -> Optional[str]:
            v = meta.get(k)
            v = v.strip() if isinstance(v, str) else None
            return v or None

        return cls(item_id=item_id, master_id=g(P_MASTER_ID), item_number=g(P_ITEM_NUMBER),
                   revision=g(P_REVISION), state=g(P_STATE), design_id=g(P_DESIGN_ID),
                   branch_id=g(P_BRANCH_ID), file_id=g(P_FILE_ID), last_sync=g(P_LAST_SYNC))

    def apply_to_meta(self, meta: Dict[str, str]) -> Dict[str, str]:
        """Return a new meta dict with the link written (empty values removed)."""
        out = dict(meta)
        out[P_ITEM_ID] = self.item_id
        for key, value in ((P_MASTER_ID, self.master_id), (P_ITEM_NUMBER, self.item_number),
                           (P_REVISION, self.revision), (P_STATE, self.state), (P_DESIGN_ID, self.design_id),
                           (P_BRANCH_ID, self.branch_id), (P_FILE_ID, self.file_id)):
            if value:
                out[key] = value
            else:
                out.pop(key, None)
        out[P_LAST_SYNC] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return out

    @staticmethod
    def cleared_meta(meta: Dict[str, str]) -> Dict[str, str]:
        return {k: v for k, v in meta.items() if k not in ALL_LINK_KEYS}
