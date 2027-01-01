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

# a PartDesign body or an assembly brings an Origin; none of it is geometry to export
body_doc = App.newDocument("bodydoc")
body = body_doc.addObject("PartDesign::Body", "Body")
block = body.newObject("PartDesign::AdditiveBox", "Block")
body_doc.addObject("Assembly::AssemblyObject", "Assembly")
body_doc.recompute()
assert any(o.TypeId == "App::Point" for o in body_doc.Objects)
tops = [o.Name for o in documents.top_level_shape_objects(body_doc)]
assert "Body" in tops and set(tops) <= {"Body", "Assembly"}, tops
App.closeDocument("bodydoc")

# import a STEP into a new document
imported = documents.import_file(step)
assert imported is not None and imported is not doc2
assert len(documents.top_level_shape_objects(imported)) >= 1
assert not documents.is_assembly(imported)
asm = imported.addObject("Assembly::AssemblyObject", "Assembly")
assert documents.is_assembly(imported) and documents.document_type_name(imported) == "Assembly"

# ---- assembly reader, on real linked documents ------------------------------
from cascadia_plm.freecad_bridge.assembly_reader import AssemblyReader, cad_system  # noqa: E402
from cascadia_plm.plm.assembly import build_structure_snapshot, flatten_components  # noqa: E402

for name in list(App.listDocuments()):
    App.closeDocument(name)
adir = tempfile.mkdtemp(prefix="cascadia-asm-")


def new_part(name):
    d = App.newDocument(name)
    d.addObject("Part::Box", "Box")
    d.recompute()
    d.saveAs(os.path.join(adir, name + ".FCStd"))
    links.write(d, DocumentLink(item_id=name, master_id="m-" + name, item_number="PN-" + name))
    d.save()
    return d


def link_to(parent, target, type_id="App::Link", count=0):
    obj = parent.newObject(type_id, "Link")
    obj.LinkedObject = target
    if count:
        obj.ElementCount = count
    return obj


bolt, plate = new_part("bolt"), new_part("plate")
sub = App.newDocument("sub")
sub.saveAs(os.path.join(adir, "sub.FCStd"))
sub_asm = sub.addObject("Assembly::AssemblyObject", "Assembly")
sub_asm.newObject("Assembly::JointGroup", "Joints")
link_to(sub_asm, bolt.Box)
link_to(sub_asm, bolt.Box)
sub.recompute()
sub.save()

top = App.newDocument("top")
top.saveAs(os.path.join(adir, "top.FCStd"))
asm = top.addObject("Assembly::AssemblyObject", "Assembly")
array = link_to(asm, bolt.Box, count=4)               # 4 bolts
link_to(asm, array)                                    # a link to that array: 4 more
link_to(asm, sub_asm, "Assembly::AssemblyLink")        # rigid sub-assembly
link_to(asm, sub_asm, "Assembly::AssemblyLink").Rigid = False
group = asm.newObject("App::DocumentObjectGroup", "Group")
link_to(group, plate.Box)                              # listed by the group AND the assembly: 1 plate
frame = asm.newObject("App::Part", "Frame")            # local container used twice: 2 more plates
link_to(frame, plate.Box)
link_to(asm, frame)
asm.newObject("Part::Box", "Spacer")                   # modelled in place
top.recompute()
top.save()


def check(tree):
    flat = {c.file_name: c for c in flatten_components(tree.components)}
    got = {n: c.quantity for n, c in flat.items()}
    assert got == {"bolt.FCStd": 8, "sub.FCStd": 2, "plate.FCStd": 3}, got
    assert flat["bolt.FCStd"].link.item_number == "PN-bolt" and flat["sub.FCStd"].link is None
    assert flat["plate.FCStd"].link.item_number == "PN-plate"
    assert [c.label for c in tree.local_parts] == ["Spacer"], tree.local_parts
    sub_node = next(c for c in tree.components if c.file_name == "sub.FCStd")
    assert [(c.file_name, c.quantity) for c in sub_node.children] == [("bolt.FCStd", 2)], sub_node.children
    assert not tree.broken


reader = AssemblyReader(links, log)
check(reader.read(top))
top_path = top.FileName
for name in list(App.listDocuments()):
    App.closeDocument(name)
top = App.openDocument(top_path)  # FreeCAD loads linked documents partially: Meta must still be there
check(reader.read(top))
snapshot = build_structure_snapshot(reader.read(top), cad_system(), "test")
assert snapshot["cadSystem"].startswith("FreeCAD 1") and len(snapshot["rows"]) >= 6

# ---- a sub-assembly is loaded partially: no save, and unlinked objects missing ----
for name in list(App.listDocuments()):
    App.closeDocument(name)
sub = App.openDocument(os.path.join(adir, "sub.FCStd"))
sub.addObject("Part::Box", "Loose")
sub.save()
App.closeDocument("sub")
top = App.openDocument(top_path)
sub = App.getDocument("sub")
assert documents.is_partial(sub) and sub.getObject("Loose") is None
assert not documents.save(sub), "FreeCAD skips this save silently; it must not read as done"
sub = documents.load_fully(sub)
assert sub is not None and not documents.is_partial(sub) and sub.getObject("Loose") is not None
assert App.ActiveDocument.Name == top.Name
check(reader.read(top))  # the links into it survived
links.write(sub, DocumentLink(item_id="i-sub", item_number="PN-sub"))
assert documents.save(sub)
App.closeDocument(top.Name)
App.closeDocument("sub")
assert links.read(App.openDocument(os.path.join(adir, "sub.FCStd"))).item_number == "PN-sub"

for name in list(App.listDocuments()):
    App.closeDocument(name)
os.remove(os.path.join(adir, "plate.FCStd"))
broken = reader.read(App.openDocument(top_path)).broken
assert broken and all(c.label == "plate.FCStd" for c in broken), broken

print("BRIDGE OK")
