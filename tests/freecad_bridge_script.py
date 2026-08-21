"""Runs INSIDE FreeCADCmd (headless): exercises the freecad_bridge layer against a real document.

    FreeCADCmd -c "exec(open('tests/freecad_bridge_script.py').read())"

Prints BRIDGE OK on success; any assertion error exits non-zero.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
ROOT = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, os.path.join(ROOT, "Cascadia"))

import FreeCAD as App  # noqa: E402

from cascadia_plm.freecad_bridge import documents, export  # noqa: E402
from cascadia_plm.freecad_bridge.document_link_service import DocumentLinkService  # noqa: E402
from cascadia_plm.freecad_bridge.metadata_extractor import MetadataExtractor  # noqa: E402
from cascadia_plm.plm.document_link import DocumentLink  # noqa: E402
from cascadia_plm.plm.logger import NullLogger  # noqa: E402

tmp = tempfile.mkdtemp(prefix="cascadia-bridge-")
log = NullLogger()
links = DocumentLinkService(log)
meta = MetadataExtractor(log)

doc = App.newDocument("BridgeProbe")
doc.Comment = "A test bracket"
doc.Company = "Cascadia"
box = doc.addObject("Part::Box", "Box")
box.Length, box.Width, box.Height = 10, 20, 30
cyl = doc.addObject("Part::Cylinder", "Cyl")
cut = doc.addObject("Part::Cut", "Cut")
cut.Base, cut.Tool = box, cyl
doc.recompute()

# material -> density -> mass
try:
    import Materials

    mm = Materials.MaterialManager()
    steel = next(m for u, m in mm.Materials.items() if m.Name == "Steel-C15")
    cut.ShapeMaterial = steel
    doc.recompute()
except Exception as ex:  # noqa: BLE001
    print("material assignment skipped:", ex)

assert not documents.is_saved(doc)
path = os.path.join(tmp, "bracket.FCStd")
assert documents.save_as(doc, path)
assert documents.is_saved(doc) and documents.doc_path(doc) == path

tops = documents.top_level_shape_objects(doc)
assert [o.Name for o in tops] == ["Cut"], [o.Name for o in tops]  # Box/Cyl are consumed by Cut

m = meta.extract_all(doc)
assert m.document_type == "Part"
assert m.properties["Comment"] == "A test bracket" and m.properties["Company"] == "Cascadia"
# saveAs relabels the document to the file stem - Label follows the filename.
assert m.properties["Label"] == "bracket", m.properties.get("Label")
assert m.file_name == "bracket.FCStd"
if m.material_name is not None:
    assert m.material_name == "Steel-C15"
    vol_m3 = cut.Shape.Volume / 1e9
    assert abs(m.mass_kg - vol_m3 * 7800) < 1e-6, (m.mass_kg, vol_m3 * 7800)

# link write/read/clear through Meta, persisted across save/reload
assert links.read(doc) is None
links.write(doc, DocumentLink(item_id="wc1", master_id="m1", item_number="PN-1", state="Draft", design_id="d1",
                              branch_id="b1"))
meta.set_property(doc, "Revision", "(in work on ECO-000001)")
meta.set_property(doc, "Label", "Renamed")
assert documents.save(doc)
documents.close(doc)
doc2 = documents.open_document(path)
link = links.read(doc2)
assert link is not None and link.item_id == "wc1" and link.branch_id == "b1" and link.item_number == "PN-1"
props = meta.extract_properties(doc2)
assert props["Revision"] == "(in work on ECO-000001)"
assert props["Label"] in ("Renamed", "bracket"), props["Label"]  # FreeCAD may relabel from the filename on open
assert not any(k.startswith("CascadiaPLM_") for k in props)
assert documents.find_document_by_path(path.upper()) is doc2

# reload after external modification of the file: Meta comes back from disk
links.write(doc2, DocumentLink(item_id="transient"))
assert documents.reload(doc2)
assert links.read(doc2).item_id == "wc1"

links.clear(doc2)
assert links.read(doc2) is None

# STEP export of the top-level solids
step = export.export_step(doc2, log, tmp)
assert step and os.path.getsize(step) > 100, step
assert export.export_png(doc2, log, tmp) is None  # headless: no view

# import a STEP into a new document
imported = documents.import_file(step)
assert imported is not None and imported is not doc2
assert len(documents.top_level_shape_objects(imported)) >= 1
assert not documents.is_assembly(imported)
asm = imported.addObject("Assembly::AssemblyObject", "Assembly")
assert documents.is_assembly(imported) and documents.document_type_name(imported) == "Assembly"

print("BRIDGE OK")
