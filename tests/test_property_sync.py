from decimal import Decimal

from cascadia_plm.plm import property_sync as ps
from cascadia_plm.plm.config_manager import TO_FREECAD, TO_PLM, PropertyMapping, default_property_mappings
from cascadia_plm.plm.document_link import DocumentLink
from cascadia_plm.plm.models import CascadiaItem


def meta(**kw):
    m = ps.ExtractedMetadata(properties={"Label": "Bracket", "Comment": "Left bracket", "Cost": "12.5", "Finish": "anodized"},
                             mass_kg=0.123456, material_name="Steel-C15")
    for k, v in kw.items():
        setattr(m, k, v)
    return m


def test_build_push_changes_encodes_decimals_as_strings_and_skips_authoritative():
    mappings = default_property_mappings() + [PropertyMapping("Finish", "finish", TO_PLM),
                                              PropertyMapping("Label", "itemNumber", TO_PLM)]
    changes = ps.build_push_changes(meta(), mappings)
    assert changes["name"] == "Bracket" and changes["description"] == "Left bracket"
    assert changes["material"] == "Steel-C15"
    assert changes["weight"] == "0.123" and changes["weightUnit"] == "kg"
    assert changes["cost"] == "12.5"
    assert changes["attributes"] == {"finish": "anodized"}
    assert "revision" not in changes and "state" not in changes and "itemNumber" not in changes


def test_diff_rows_directions_and_tolerance():
    item = CascadiaItem(id="i", item_number="PN-1", name="Bracket", description="Old", material="Steel-C15",
                        weight=Decimal("0.1232"), revision="-abc", state="Draft")
    rows = ps.build_diff_rows(meta(), item, DocumentLink(item_id="i"), default_property_mappings())
    by = {r.cascadia_field: r for r in rows}
    assert by["name"].direction == "same"
    assert by["description"].direction == "push" and by["description"].apply
    assert by["weight"].direction == "same"            # 0.123 vs 0.1232 within tolerance
    assert by["revision"].direction == "pull" and by["revision"].plm_value == "(in work)"
    assert by["state"].direction == "pull" and by["state"].action_label == "← update FreeCAD"
    assert by["cost"].direction == "push"


def test_changes_from_rows_respects_apply_and_direction():
    rows = [ps.PropertyDiffRow(cascadia_field="name", cad_value="N", direction="push", apply=True),
            ps.PropertyDiffRow(cascadia_field="material", cad_value="Al", direction="push", apply=False),
            ps.PropertyDiffRow(cascadia_field="state", cad_value="x", direction="pull", apply=True),
            ps.PropertyDiffRow(cascadia_field="finish", cad_value="raw", direction="push", apply=True)]
    assert ps.changes_from_rows(rows) == {"name": "N", "attributes": {"finish": "raw"}}


def test_to_freecad_mapping_never_pushes():
    changes = ps.build_push_changes(meta(), [PropertyMapping("Label", "name", TO_FREECAD)])
    assert changes == {}
