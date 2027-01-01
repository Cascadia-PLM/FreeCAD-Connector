"""Live Push check: real FreeCAD documents against a real server. Use a dev server - it creates data.

    $env:CASCADIA_URL = "http://localhost:3001"; $env:CASCADIA_KEY = "csc_..."
    & "C:\\Program Files\\FreeCAD 1.1\\bin\\FreeCADCmd.exe" -c "exec(open('tools/push_check.py').read())"

Creates its own program and design, then drives New Part-style creates, Push on
main, Push on a change order branch (main's BOM must not move), Check In with
the CAD structure, the STEP's source link, and a whole-tree Push whose
sub-assembly is on the branch too. Prints PUSH CHECK OK.
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.getcwd(), "Cascadia"))

import FreeCAD as App  # noqa: E402

from cascadia_plm.freecad_bridge import assembly_reader, documents, export  # noqa: E402
from cascadia_plm.freecad_bridge.document_link_service import DocumentLinkService  # noqa: E402
from cascadia_plm.plm.assembly import build_structure_snapshot  # noqa: E402
from cascadia_plm.plm.bom_push import BomPush, PushSource  # noqa: E402
from cascadia_plm.plm.cancellation import NONE  # noqa: E402
from cascadia_plm.plm.client import CascadiaApiClient  # noqa: E402
from cascadia_plm.plm.config_manager import ConfigManager  # noqa: E402
from cascadia_plm.plm.document_link import DocumentLink  # noqa: E402
from cascadia_plm.plm.file_manager import FileManager  # noqa: E402
from cascadia_plm.plm.logger import NullLogger  # noqa: E402
from cascadia_plm.plm.models import CreateChangeOrderRequest, CreateItemRequest, RelationshipCreate  # noqa: E402
from cascadia_plm.plm.pdm_workflows import CheckInOptions, PdmWorkflows  # noqa: E402

work = tempfile.mkdtemp(prefix="cascadia-push-")
log = NullLogger()
api = CascadiaApiClient(os.environ["CASCADIA_URL"])
api.set_api_key(os.environ["CASCADIA_KEY"])
config = ConfigManager(os.path.join(work, "data"))
config.load()
config.config.workspace_root = os.path.join(work, "ws")
files = FileManager(config, log)
flows = PdmWorkflows(api, config, files, log)
push = BomPush(api, flows, log)
links = DocumentLinkService(log)
reader = assembly_reader.AssemblyReader(links, log)


def step(message):
    print("  [ok]", message, flush=True)


stamp = time.strftime("%H%M%S")
program = api._post("/api/v1/programs", {"code": "PC" + stamp, "name": "Push check " + stamp}, NONE)
program = program.get("program", program)
design = api._post("/api/v1/designs", {"code": "PCD" + stamp, "name": "Push check " + stamp,
                                       "programId": program["id"], "designType": "Engineering"},
                   NONE)
design = design.get("design", design)
D = design["id"]
step("program and design created")


def create(name, branch_id=None):
    return api.create_item(CreateItemRequest(name=name, design_id=D, branch_id=branch_id, part_type="Manufacture"))


def document(name, item=None, branch_id=None, assembly=False):
    doc = App.newDocument(name)
    doc.addObject("Assembly::AssemblyObject", "Assembly") if assembly else doc.addObject("Part::Box", "Box")
    doc.recompute()
    doc.saveAs(os.path.join(work, name + ".FCStd"))
    if item is not None:
        links.write(doc, DocumentLink(item_id=item.id, master_id=item.master_id, item_number=item.item_number,
                                      design_id=D, branch_id=branch_id))
    doc.save()
    return doc


def place(asm_doc, doc, count=0):
    obj = asm_doc.Assembly.newObject("App::Link", "Link")
    obj.LinkedObject = doc.getObject("Assembly") or doc.Box
    if count:
        obj.ElementCount = count
    asm_doc.recompute()
    asm_doc.save()
    return obj


def bom(item_id):
    return {l.target.name: int(l.quantity) for l in api.get_bom_lines(item_id)}


def actions(plan):
    return sorted((r.action, r.name or r.label) for r in plan.rows)


# --- main, never released, not checked out -----------------------------------
bolt_i, plate_i, glue_i, asm_i = (create(n) for n in ("bolt", "plate", "glue", "asm"))
bolt, plate, top = document("bolt", bolt_i), document("plate", plate_i), document("top", asm_i, assembly=True)
place(top, bolt, 4)
place(top, plate)
api.batch_create_relationships([RelationshipCreate(source_id=asm_i.id, target_id=glue_i.id, quantity=1,
                                                   find_number=1)], replace_existing=False)
link = links.read(top)
plan = push.plan(link, reader.read(top), False)
assert actions(plan) == [("add", "bolt"), ("add", "plate"), ("remove", "glue")], actions(plan)
result = push.execute(plan)
assert not result.failures and result.added == 2, result
assert bom(asm_i.id) == {"bolt": 4, "plate": 1, "glue": 1}, bom(asm_i.id)
assert all(r.action in ("same", "remove") for r in push.plan(link, reader.read(top), False).rows)
step("push on main adds lines and keeps the one CAD does not know")

# --- change order branch: main must not move ---------------------------------
eco = api.create_change_order(CreateChangeOrderRequest(design_ids=[D], name="Push check", change_type="ECO",
                                                       reason_for_change="check"))
checkout = flows.check_out(link, top.FileName, "", eco.id)
link = checkout.link
assert link.branch_id
new_i = create("cover", link.branch_id)  # exists on the change order only
cover = document("cover", new_i, link.branch_id)
place(top, plate, 2)
place(top, cover)
tree = reader.read(top)
plan = push.plan(link, tree, True)
assert actions(plan) == [("add", "cover"), ("change", "plate"), ("remove", "glue"), ("same", "bolt")], actions(plan)
next(r for r in plan.rows if r.action == "remove").selected = True
result = push.execute(plan)
assert not result.failures and (result.added, result.changed, result.removed) == (1, 1, 1), result
assert bom(result.item.id) == {"bolt": 4, "plate": 3, "cover": 1}, bom(result.item.id)
assert bom(asm_i.id) == {"bolt": 4, "plate": 1, "glue": 1}, ("main moved", bom(asm_i.id))
step(f"push on a branch leaves main alone (own row: {result.item.id != asm_i.id})")
link.item_id = result.item.id

# --- check in with structure + STEP source -----------------------------------
top.save()
structure = build_structure_snapshot(tree, assembly_reader.cad_system(), "push-check/1")
done = flows.check_in(link, top.FileName, CheckInOptions(commit_message="push check", structure=structure,
                                                         step_file_path=export.export_step(top, log, work),
                                                         keep_checked_out=True))
stored = api._get(f"/api/v1/files/{done.new_file_id}/structure", NONE)["snapshot"]
assert stored == structure, stored
step(f"CAD structure stored on the checked-in version ({len(stored['rows'])} rows)")
main_branch = flows.ensure_design_context(D).main_branch_id
listing = api.get_item_files(done.updated_link.item_id, link.branch_id, main_branch).files
steps = [f for f in listing if f.display_name.endswith(".step")]
assert steps and done.new_file_id in str(steps[0].extra), steps
step("STEP records the native file it came from")
item = api.get_item(done.updated_link.item_id)
assert flows.push_structure(item, done.updated_link, top.FileName, structure)
step("Push can resend the structure while the file is current")

# Pushing again after the check-in finds nothing to do.
again = push.plan(done.updated_link, reader.read(top), True)
assert {r.action for r in again.rows} == {"same"}, actions(again)
step("a second push has nothing to change")

# --- whole tree: the sub-assembly is reopened partially, as FreeCAD does ------
link = done.updated_link
sub_i = create("sub", link.branch_id)
sub = document("sub", sub_i, link.branch_id, assembly=True)
sub.addObject("Part::Box", "Loose")  # nothing links to it, so the reopened document lacks it
place(sub, bolt, 2)
place(sub, cover)
place(top, sub, 2)
paths = top.FileName, sub.FileName
sub_link = flows.check_out(links.read(sub), sub.FileName, link.branch_id, None).link
for name in list(App.listDocuments()):
    App.closeDocument(name)
top = App.openDocument(paths[0])
sub = documents.find_document_by_path(paths[1])
assert documents.is_partial(sub)
sub = documents.load_fully(sub)
assert sub is not None
sources = [PushSource(link, reader.read(top), True), PushSource(sub_link, reader.read(sub), True)]
plans = push.plan_tree(sources)
assert [p.blocked_reason for p in plans] == [None, None], plans
assert [r for r in actions(plans[0]) if r[0] != "same"] == [("add", "sub")], actions(plans[0])
assert actions(plans[1]) == [("add", "bolt"), ("add", "cover")], actions(plans[1])
push.execute_tree(plans)
assert not any(p.result.failures for p in plans), [p.result.failures for p in plans]
assert bom(plans[1].result.item.id) == {"bolt": 2, "cover": 1}, bom(plans[1].result.item.id)
assert bom(plans[0].result.item.id) == {"bolt": 4, "plate": 3, "cover": 1, "sub": 2}, bom(plans[0].result.item.id)
assert bom(asm_i.id) == {"bolt": 4, "plate": 1, "glue": 1}, ("main moved", bom(asm_i.id))
for source, plan in zip(sources, plans):
    source.link.item_id = plan.result.item.id
assert all(p.in_sync for p in push.plan_tree(sources)), [actions(p) for p in push.plan_tree(sources)]
step("a tree push writes both BOMs on the branch, and a second one has nothing to change")

# --- a component without an item: created on request, then added ---------------
nut = document("nut")
place(top, nut, 6)
sources[0].tree = reader.read(top)
plans = push.plan_tree(sources)
new = next(r.new_item for r in plans[0].rows if r.action == "unlinked")
new.item = api.create_item(CreateItemRequest(name=new.name, design_id=D, branch_id=link.branch_id,
                                             commit_message="push check", part_type="Purchase"))
new.branch_id = link.branch_id
flows.upload_new_part(new.item, new.branch_id, new.file_path, True, None, None, None, "standard")
assert push.use_new_items(plans) == []
push.execute_tree(plans)
assert not any(p.result.failures for p in plans), [p.result.failures for p in plans]
assert bom(plans[0].result.item.id)["nut"] == 6 and "nut" not in bom(asm_i.id)
step("a component without an item gets one on the branch, with its file, and its BOM line")
print("PUSH CHECK OK")
