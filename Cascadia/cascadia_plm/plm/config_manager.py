"""config.json under %AppData%\\Cascadia\\FreeCAD (port of ConfigManager.cs).

Same vocabulary as the SolidWorks add-in: per-design context cache (design
code + main branch id - the file APIs need the latter), branch labels for the
status line, check-in defaults, and the FreeCAD property <-> Cascadia field
mapping. The API key never lives here (see credential_store).
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from .. import config as cfg

# Direction of a property mapping. Revision/state are PLM-authoritative and
# only ever flow PLM -> FreeCAD regardless of what the mapping says.
TO_PLM = "ToPlm"
TO_FREECAD = "ToFreeCAD"
BOTH = "Both"
DIRECTIONS = (TO_PLM, TO_FREECAD, BOTH)


@dataclass
class PropertyMapping:
    freecad_property: str = ""
    cascadia_field: str = ""
    direction: str = TO_PLM

    @classmethod
    def from_dict(cls, d: Any) -> Optional["PropertyMapping"]:
        if not isinstance(d, dict):
            return None
        direction = d.get("direction") or TO_PLM
        if direction == "ToSolidWorks":  # tolerate a copied SolidWorks config
            direction = TO_FREECAD
        if direction not in DIRECTIONS:
            direction = TO_PLM
        return cls(freecad_property=str(d.get("freecad_property") or d.get("SolidWorksProperty") or ""),
                   cascadia_field=str(d.get("cascadia_field") or d.get("CascadiaField") or ""),
                   direction=direction)


@dataclass
class DesignContext:
    """Per-design remembered working context."""

    design_id: str = ""
    design_code: str = ""
    design_name: str = ""
    branch_id: Optional[str] = None
    branch_name: Optional[str] = None
    # Main branch UUID of the design - required by the file-listing APIs.
    main_branch_id: Optional[str] = None
    change_order_id: Optional[str] = None
    change_order_number: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> "DesignContext":
        if not isinstance(d, dict):
            return cls()
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


def default_property_mappings() -> List[PropertyMapping]:
    return [
        PropertyMapping("Label", "name", TO_PLM),
        PropertyMapping("Comment", "description", TO_PLM),
        PropertyMapping("Material", "material", TO_PLM),
        PropertyMapping("Mass", "weight", TO_PLM),
        PropertyMapping("Cost", "cost", TO_PLM),
        PropertyMapping("Revision", "revision", TO_FREECAD),
        PropertyMapping("State", "state", TO_FREECAD),
    ]


def default_property_names() -> Dict[str, str]:
    # FreeCAD document Meta keys that carry the user-visible PLM values.
    return {"revision": "Revision", "state": "State", "itemNumber": "PartNo"}


@dataclass
class CascadiaConfig:
    # Server connection. The API key itself lives in the credential store.
    cascadia_url: str = cfg.DEFAULT_CASCADIA_URL
    workspace_root: str = field(default_factory=cfg.default_workspace_root)

    # Context memory - caches + defaults; context belongs to each document.
    last_used_design_id: Optional[str] = None
    last_searched_design_ids: List[str] = field(default_factory=list)
    context_by_design: Dict[str, DesignContext] = field(default_factory=dict)
    branch_labels: Dict[str, str] = field(default_factory=dict)

    # Check-in defaults
    sync_properties_on_check_in: bool = True
    update_bom_on_check_in: bool = True
    export_step_on_check_in: bool = True
    upload_thumbnail_on_check_in: bool = True
    prefer_freecad_thumbnail: bool = True
    # Promote a checked-in FreeCAD file to the item's primary CAD model - so
    # importing a STEP/GLB, editing, and saving as .FCStd replaces the
    # interchange file as the model of record.
    make_freecad_file_primary: bool = True
    step_mesh_quality: str = "standard"  # preview | standard | high

    # Behavior
    auto_sync_on_save: bool = False
    check_in_prompt_on_close: bool = True
    set_dependencies_read_only: bool = True
    checkout_dependencies_mode: str = "full"  # full | readOnly | topOnly
    skip_suppressed_components: bool = True

    # Upload guardrail (server hard cap is 100 MB today)
    max_upload_size_mb: int = 100

    # Meta keys that carry the PLM link display values. Written by the add-in.
    property_names: Dict[str, str] = field(default_factory=default_property_names)

    # FreeCAD property <-> Cascadia field mapping.
    property_mappings: List[PropertyMapping] = field(default_factory=default_property_mappings)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["context_by_design"] = {k: asdict(v) for k, v in self.context_by_design.items()}
        d["property_mappings"] = [asdict(m) for m in self.property_mappings]
        return d

    @classmethod
    def from_dict(cls, d: Any) -> "CascadiaConfig":
        c = cls()
        if not isinstance(d, dict):
            return c
        simple = {"cascadia_url", "workspace_root", "last_used_design_id", "sync_properties_on_check_in",
                  "update_bom_on_check_in", "export_step_on_check_in", "upload_thumbnail_on_check_in",
                  "prefer_freecad_thumbnail", "make_freecad_file_primary", "step_mesh_quality",
                  "auto_sync_on_save", "check_in_prompt_on_close", "set_dependencies_read_only",
                  "checkout_dependencies_mode", "skip_suppressed_components", "max_upload_size_mb"}
        for k in simple:
            if k in d and d[k] is not None:
                setattr(c, k, d[k])
        if isinstance(d.get("last_searched_design_ids"), list):
            c.last_searched_design_ids = [str(x) for x in d["last_searched_design_ids"]]
        if isinstance(d.get("context_by_design"), dict):
            c.context_by_design = {str(k): DesignContext.from_dict(v) for k, v in d["context_by_design"].items()}
        if isinstance(d.get("branch_labels"), dict):
            c.branch_labels = {str(k): str(v) for k, v in d["branch_labels"].items()}
        if isinstance(d.get("property_names"), dict):
            c.property_names = {str(k): str(v) for k, v in d["property_names"].items()}
        if isinstance(d.get("property_mappings"), list):
            mappings = [m for m in (PropertyMapping.from_dict(x) for x in d["property_mappings"]) if m]
            seen = set()
            c.property_mappings = [m for m in mappings
                                   if (m.freecad_property, m.cascadia_field, m.direction) not in seen
                                   and not seen.add((m.freecad_property, m.cascadia_field, m.direction))]
        if not c.workspace_root:
            c.workspace_root = cfg.default_workspace_root()
        return c


class ConfigManager:
    FILE_NAME = "config.json"

    def __init__(self, data_dir: Optional[str] = None) -> None:
        self._data_dir = data_dir or cfg.get_data_dir()
        os.makedirs(self._data_dir, exist_ok=True)
        self._path = os.path.join(self._data_dir, self.FILE_NAME)
        self.config = CascadiaConfig()

    @property
    def path(self) -> str:
        return self._path

    def load(self) -> CascadiaConfig:
        if os.path.exists(self._path):
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    self.config = CascadiaConfig.from_dict(json.load(f))
            except Exception:
                # Corrupt config: keep defaults rather than crash the host.
                self.config = CascadiaConfig()
        else:
            self.save()
        try:
            os.makedirs(self.config.workspace_root, exist_ok=True)
        except OSError:
            pass
        return self.config

    def save(self) -> None:
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.config.to_dict(), f, indent=2)
        os.replace(tmp, self._path)

    def remember_design_use(self, design_id: str) -> None:
        self.config.last_used_design_id = design_id
        self.save()

    def remember_searched_designs(self, design_ids: List[str]) -> None:
        self.config.last_searched_design_ids = list(design_ids)
        self.save()
