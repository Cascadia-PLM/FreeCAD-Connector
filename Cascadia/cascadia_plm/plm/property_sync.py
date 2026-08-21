"""Property mapping between FreeCAD documents and Cascadia items (pure).

Port of the "Property mapping helpers" region of PlmController.cs: the push
payload for check-in, the three-column diff for the Sync Properties dialog,
and the per-field change encoding (DECIMAL columns ride as strings; revision /
state / itemNumber are PLM-authoritative and never pushed).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from .config_manager import TO_FREECAD, PropertyMapping
from .document_link import DocumentLink
from .models import CascadiaItem, dec_str


@dataclass
class ExtractedMetadata:
    """Metadata pulled from a FreeCAD document in one pass (filled by freecad_bridge)."""

    properties: Dict[str, str] = field(default_factory=dict)
    mass_kg: Optional[float] = None
    material_name: Optional[str] = None
    document_type: str = "Unknown"  # Part | Assembly | Unknown
    file_path: Optional[str] = None
    file_name: Optional[str] = None


@dataclass
class PropertyDiffRow:
    """One row of the property diff: what will change and in which direction."""

    label: str = ""
    cascadia_field: str = ""
    cad_property: str = ""
    cad_value: Optional[str] = None
    plm_value: Optional[str] = None
    direction: str = "same"  # "push" (FreeCAD->PLM), "pull" (PLM->FreeCAD), "same"
    apply: bool = True

    @property
    def action_label(self) -> str:
        if self.direction == "push":
            return "→ update Cascadia"
        if self.direction == "pull":
            return "← update FreeCAD"
        return "in sync"


PLM_AUTHORITATIVE = ("revision", "state", "itemNumber")


def is_plm_authoritative(field_name: str) -> bool:
    return field_name in PLM_AUTHORITATIVE


def _dec(value: Optional[str]) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def same(a: Optional[str], b: Optional[str]) -> bool:
    da, db = _dec(a), _dec(b)
    if da is not None and db is not None:
        return abs(da - db) < Decimal("0.0005")
    return (a or "").strip() == (b or "").strip()


def get_cad_value(meta: ExtractedMetadata, mapping: PropertyMapping) -> Optional[str]:
    """Special sources first: mass and material come from the model, not from
    document properties (unless a property overrides them)."""
    if mapping.cascadia_field == "weight" and meta.mass_kg is not None:
        return dec_str(Decimal(str(round(meta.mass_kg, 3))))
    if mapping.cascadia_field == "material" and meta.material_name:
        return meta.material_name
    v = meta.properties.get(mapping.freecad_property)
    return v if v not in (None, "") else None


def get_plm_value(item: CascadiaItem, field_name: str, link: Optional[DocumentLink] = None) -> Optional[str]:
    if field_name == "name":
        return item.name
    if field_name == "description":
        return item.description
    if field_name == "material":
        return item.material
    if field_name == "weight":
        return dec_str(item.weight)
    if field_name == "cost":
        return dec_str(item.cost)
    if field_name == "revision":
        return item.display_revision()
    if field_name == "state":
        return item.state
    if field_name == "itemNumber":
        return item.item_number
    v = item.attributes.get(field_name)
    return None if v is None else str(v)


def add_change(changes: Dict[str, Any], attributes: Dict[str, Any], field_name: str, value: Optional[str]) -> None:
    if value is None:
        return
    if field_name in ("name", "description", "material"):
        changes[field_name] = value
    elif field_name == "weight":
        w = _dec(value)
        if w is not None:  # DECIMAL columns ride as strings through the zod schemas.
            changes["weight"] = dec_str(w)
            changes["weightUnit"] = "kg"
    elif field_name == "cost":
        c = _dec(value)
        if c is not None:
            changes["cost"] = dec_str(c)
    elif field_name == "leadTimeDays":
        try:
            changes["leadTimeDays"] = int(value)
        except ValueError:
            pass
    elif field_name in PLM_AUTHORITATIVE:
        pass  # never pushed
    else:
        attributes[field_name] = value


def build_push_changes(meta: ExtractedMetadata, mappings: List[PropertyMapping]) -> Dict[str, Any]:
    """FreeCAD->PLM payload for check-in: current values of every push-direction mapping."""
    changes: Dict[str, Any] = {}
    attributes: Dict[str, Any] = {}
    for m in mappings:
        if m.direction == TO_FREECAD or is_plm_authoritative(m.cascadia_field):
            continue
        value = get_cad_value(meta, m)
        if value is None:
            continue
        add_change(changes, attributes, m.cascadia_field, value)
    if attributes:
        changes["attributes"] = attributes
    return changes


def build_diff_rows(meta: ExtractedMetadata, item: CascadiaItem, link: DocumentLink,
                    mappings: List[PropertyMapping]) -> List[PropertyDiffRow]:
    rows: List[PropertyDiffRow] = []
    for m in mappings:
        plm_auth = is_plm_authoritative(m.cascadia_field)
        cad_value = get_cad_value(meta, m)
        plm_value = get_plm_value(item, m.cascadia_field, link)
        if plm_auth or m.direction == TO_FREECAD:
            direction = "same" if same(cad_value, plm_value) else "pull"
        else:
            direction = "same" if same(cad_value, plm_value) else "push"
        rows.append(PropertyDiffRow(label=m.cascadia_field, cascadia_field=m.cascadia_field,
                                    cad_property=m.freecad_property, cad_value=cad_value, plm_value=plm_value,
                                    direction=direction, apply=direction != "same"))
    return rows


def changes_from_rows(rows: List[PropertyDiffRow]) -> Dict[str, Any]:
    """Push payload from the rows the user ticked in the Sync Properties dialog."""
    changes: Dict[str, Any] = {}
    attributes: Dict[str, Any] = {}
    for r in rows:
        if r.apply and r.direction == "push":
            add_change(changes, attributes, r.cascadia_field, r.cad_value)
    if attributes:
        changes["attributes"] = attributes
    return changes
