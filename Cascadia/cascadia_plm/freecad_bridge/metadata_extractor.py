"""Reads/writes FreeCAD document metadata (port of MetadataExtractor.cs).

"Properties" here are the document-level fields engineers actually fill in
(Label, Comment, Company, CreatedBy, License) plus every key in ``doc.Meta``
(the FreeCAD analogue of custom properties). Mass comes from top-level solid
volumes x the assigned material density; material from ``ShapeMaterial``.
"""
from __future__ import annotations

import os
from typing import Dict, List, Optional

from ..config import META_PREFIX
from ..plm.logger import Logger
from ..plm.property_sync import ExtractedMetadata
from . import documents
from .document_link_service import delete_meta_value, get_meta, set_meta_value

# Document attributes exposed as named properties (read + write).
DOC_ATTRIBUTES = ("Label", "Comment", "Company", "CreatedBy", "License", "LicenseURL")


class MetadataExtractor:
    def __init__(self, logger: Logger) -> None:
        self._logger = logger

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def extract_all(self, doc) -> ExtractedMetadata:
        meta = ExtractedMetadata(document_type=documents.document_type_name(doc))
        try:
            path = documents.doc_path(doc)
            if path:
                meta.file_path = path
                meta.file_name = os.path.basename(path)
            meta.properties = self.extract_properties(doc)
            tops = documents.top_level_shape_objects(doc)
            meta.mass_kg = self.get_mass_kg(tops)
            meta.material_name = self.get_material_name(tops)
        except Exception as ex:  # noqa: BLE001
            self._logger.error(f"Error extracting metadata: {ex}", ex)
        return meta

    def extract_properties(self, doc) -> Dict[str, str]:
        """Document attributes + Meta keys (excluding the CascadiaPLM_* link keys)."""
        props: Dict[str, str] = {}
        for name in DOC_ATTRIBUTES:
            try:
                value = getattr(doc, name, None)
            except Exception:  # noqa: BLE001
                value = None
            if isinstance(value, str) and value.strip():
                props[name] = value.strip()
        for k, v in get_meta(doc).items():
            if k.startswith(META_PREFIX):
                continue
            if isinstance(v, str) and v.strip():
                props[k] = v.strip()
        return props

    def get_property(self, doc, name: str) -> Optional[str]:
        return self.extract_properties(doc).get(name)

    def set_property(self, doc, name: str, value: str) -> None:
        """Add-or-replace: well-known document attributes are set directly, anything else lands in Meta."""
        if name in DOC_ATTRIBUTES:
            try:
                setattr(doc, name, value)
                return
            except Exception as ex:  # noqa: BLE001
                self._logger.warning(f"Could not set document attribute {name}: {ex}")
        set_meta_value(doc, name, value)

    def delete_property(self, doc, name: str) -> None:
        if name in DOC_ATTRIBUTES:
            try:
                setattr(doc, name, "")
            except Exception:  # noqa: BLE001
                pass
            return
        delete_meta_value(doc, name)

    # ------------------------------------------------------------------
    # Mass / material
    # ------------------------------------------------------------------

    def get_mass_kg(self, tops: List) -> Optional[float]:
        """Sum of volume x density over the top-level shapes. None when no
        object carries a usable density (FreeCAD's Default material has none)."""
        total = 0.0
        any_density = False
        for o in tops:
            try:
                volume_mm3 = float(o.Shape.Volume)
            except Exception:  # noqa: BLE001
                continue
            density = self._density_kg_m3(o)
            if density is None or density <= 0:
                continue
            any_density = True
            total += volume_mm3 / 1e9 * density
        return total if any_density else None

    def get_material_name(self, tops: List) -> Optional[str]:
        for o in tops:
            name = self._material_name(o)
            if name:
                return name
        return None

    @staticmethod
    def _material(o):
        mat = getattr(o, "ShapeMaterial", None)
        if mat is None:
            # PartDesign features carry the body's material; links carry the linked object's.
            linked = getattr(o, "LinkedObject", None)
            if linked is not None:
                mat = getattr(linked, "ShapeMaterial", None)
        return mat

    def _material_name(self, o) -> Optional[str]:
        mat = self._material(o)
        if mat is None:
            return None
        try:
            name = mat.Name
        except Exception:  # noqa: BLE001
            return None
        if not name or name == "Default":
            return None
        return str(name)

    def _density_kg_m3(self, o) -> Optional[float]:
        mat = self._material(o)
        if mat is None:
            return None
        try:
            if hasattr(mat, "hasPhysicalProperty") and not mat.hasPhysicalProperty("Density"):
                return None
            q = mat.getPhysicalValue("Density")
        except Exception:  # noqa: BLE001
            return None
        try:
            if hasattr(q, "getValueAs"):
                return float(q.getValueAs("kg/m^3"))
            import FreeCAD as App

            return float(App.Units.Quantity(str(q)).getValueAs("kg/m^3"))
        except Exception:  # noqa: BLE001
            return None
