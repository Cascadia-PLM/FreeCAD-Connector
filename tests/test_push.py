"""Push: tree flattening, the structure snapshot contract, and the BOM diff / write protocol."""
from __future__ import annotations

import itertools
from decimal import Decimal

import pytest

from cascadia_plm.plm.assembly import (BROKEN, EXTERNAL, LOCAL, AssemblyTree, CadComponent, build_structure_snapshot,
                                       flatten_components)
from cascadia_plm.plm.bom_push import ADD, CHANGE, CONFLICT, REMOVE, SAME, UNAVAILABLE, UNLINKED, BomPush
from cascadia_plm.plm.document_link import DocumentLink
from cascadia_plm.plm.models import (AtContextResponse, BatchRelationshipResponse, BomLine, CascadiaApiError,
                                     CascadiaItem, EditContext)
from cascadia_plm.plm.pdm_workflows import PdmWorkflows


def ext(name, qty=1, item=None, children=(), objects=("Body",), design="d1"):
    link = DocumentLink(item_id=item, master_id="m-" + item, item_number="PN-" + item, design_id=design) if item else None
    return CadComponent(kind=EXTERNAL, key=f"c:\\ws\\{name}.fcstd", label=name, file_path=f"C:\\ws\\{name}.FCStd",
                        link=link, quantity=qty, object_names=set(objects), occurrence_paths=[[name]],
                        children=list(children))


def local(name, qty=1, children=()):
    return CadComponent(kind=LOCAL, key=name, label=name, quantity=qty, children=list(children))


def tree(*components):
    return AssemblyTree(file_path="C:\\ws\\top.FCStd", components=list(components))


def item(id, master=None, number=None, design="d1"):
    return CascadiaItem(id=id, master_id=master or "m-" + id, item_number=number or "PN-" + id, name=id, design_id=design)


class FakeApi:
    """BOM lines per version row; the first branch save copies them onto a new row, like the server."""

    def __init__(self):
        self.items = {i.id: i for i in (item("asm"), item("bolt"), item("plate"), item("glue"))}
        self.lines = {"asm": []}
        self.context = EditContext(design_id="d1")
        self.calls = []
        self.refuse = {}
        self.save_makes_copy = False
        self._ids = itertools.count(1)

    def line(self, target, qty, row="asm", **kw):
        l = BomLine(id=f"L{next(self._ids)}", target_id=target, quantity=None if qty is None else Decimal(str(qty)),
                    target=self.items.get(target), **kw)
        self.lines[row].append(l)
        return l

    def get_item(self, id, ct=None):
        if id not in self.items:
            raise CascadiaApiError(404, "RESOURCE_NOT_FOUND", id)
        return self.items[id]

    def get_edit_context(self, id, ct=None):
        return self.context

    def get_item_at_context(self, id, branch_id=None, released=False, ct=None):
        self.calls.append(("at", id, branch_id, released))
        return AtContextResponse(item=self.get_item(id))

    def get_bom_lines(self, id, ct=None):
        return list(self.lines[id])

    def update_item(self, id, branch_id, changes, message=None, ct=None):
        self.calls.append(("save", id, branch_id))
        if not self.save_makes_copy:
            return self.items[id]
        copy = self.items["copy"] = item("copy", master=self.items[id].master_id)
        self.lines["copy"] = []
        for l in self.lines[id]:
            self.line(l.target_id, l.quantity, row="copy", find_number=l.find_number)
        return copy

    def _edit(self, id):
        if id in self.refuse:
            raise self.refuse[id]

    def update_relationship(self, id, changes, ct=None):
        self._edit(id)
        self.calls.append(("put", id, changes))

    def delete_relationship(self, id, ct=None):
        self._edit(id)
        self.calls.append(("delete", id))

    def batch_create_relationships(self, rels, replace_existing, ct=None):
        self.calls.append(("create", [(r.source_id, r.target_id, r.quantity, r.find_number) for r in rels],
                           replace_existing))
        return BatchRelationshipResponse(created=len(rels))

    def writes(self):
        return [c for c in self.calls if c[0] in ("save", "put", "delete", "create")]


@pytest.fixture
def api():
    return FakeApi()


@pytest.fixture
def push(api, config_manager, file_manager, logger):
    return BomPush(api, PdmWorkflows(api, config_manager, file_manager, logger), logger)


MAIN = DocumentLink(item_id="asm", master_id="m-asm", item_number="PN-asm", design_id="d1")
BRANCH = DocumentLink(item_id="asm", master_id="m-asm", item_number="PN-asm", design_id="d1", branch_id="b1")


def by_action(plan):
    return {a: [r for r in plan.rows if r.action == a] for a in {r.action for r in plan.rows}}


# ---- tree --------------------------------------------------------------


def test_flatten_multiplies_through_local_containers_and_keeps_subassemblies_whole():
    flat = flatten_components([ext("bolt", 2), local("frame", 3, [ext("bolt", 4), ext("plate")]),
                               ext("sub", 2, children=[ext("bolt", 10)]), local("spacer")])
    assert {c.label: c.quantity for c in flat} == {"bolt": 14, "plate": 3, "sub": 2}


def test_only_links_that_spoil_this_bom_count_as_broken():
    broken = CadComponent(kind=BROKEN, key="x", label="x.FCStd", quantity=1)
    assert tree(ext("sub", children=[broken])).broken == []
    assert tree(local("frame", 1, [broken])).broken == [broken]


def test_snapshot_is_preorder_relative_and_strict():
    snap = build_structure_snapshot(tree(ext("sub", 2, "sub", children=[ext("bolt", 4)]), local("spacer")),
                                    "FreeCAD 1.1.3", "gen/1")
    assert set(snap) == {"schemaVersion", "cadSystem", "generator", "rows", "references"}
    seen = set()
    for row in snap["rows"]:
        assert row["parentRowKey"] is None or row["parentRowKey"] in seen
        seen.add(row["rowKey"])
        assert set(row) <= {"rowKey", "parentRowKey", "class", "name", "label", "quantity", "occurrencePaths", "itemNumber"}
    assert len(seen) == 3
    assert [r["path"] for r in snap["references"]] == ["sub.FCStd"]  # direct only, no user directory
    assert snap["rows"][0]["itemNumber"] == "PN-sub"
    assert build_structure_snapshot(tree(), "FreeCAD", "gen") is None


# ---- plan --------------------------------------------------------------


def test_plan_classifies_every_difference(api, push):
    api.line("plate", 2)
    api.line("bolt", "4.000")
    api.line("glue", 1)
    plan = push.plan(MAIN, tree(ext("plate", 3, "plate"), ext("bolt", 4, "bolt"), ext("cover")), False)
    rows = by_action(plan)
    assert plan.blocked_reason is None
    assert rows[CHANGE][0].selected and rows[CHANGE][0].cad_quantity == 3
    assert rows[SAME][0].item_number == "PN-bolt"  # 4.000 == 4
    assert not rows[REMOVE][0].selected            # CAD does not know about glue: never removed by default
    assert not rows[UNLINKED][0].writable


def test_two_files_of_one_item_are_one_line(api, push):
    plan = push.plan(MAIN, tree(ext("bolt", 4, "bolt"), ext("bolt-copy", 2, "bolt")), False)
    assert [(r.action, r.cad_quantity) for r in plan.rows] == [(ADD, 6)]


def test_child_on_several_lines_is_left_to_a_person(api, push):
    api.line("bolt", 2, reference_designator="A")
    api.line("bolt", 2, reference_designator="B")
    assert by_action(push.plan(MAIN, tree(ext("bolt", 4, "bolt")), False)).keys() == {SAME}
    assert by_action(push.plan(MAIN, tree(ext("bolt", 5, "bolt")), False)).keys() == {CONFLICT}


def test_unavailable_child_does_not_offer_its_own_line_for_removal(api, push):
    api.line("bolt", 4)
    c = ext("bolt", 4, "bolt")
    c.link.item_id = "gone"
    assert by_action(push.plan(MAIN, tree(c), False)).keys() == {UNAVAILABLE}


def test_assembly_cannot_contain_itself(push):
    assert by_action(push.plan(MAIN, tree(ext("top2", 1, "asm")), False)).keys() == {UNAVAILABLE}


def test_children_resolve_on_the_branch_only_within_the_design(api, push):
    push.plan(BRANCH, tree(ext("bolt", 1, "bolt"), ext("plate", 1, "plate", design="other")), True)
    assert [c for c in api.calls if c[0] == "at"] == [("at", "bolt", "b1", False), ("at", "plate", None, True)]


@pytest.mark.parametrize("link,context,mine,blocked", [
    (MAIN, EditContext(), False, False),
    (MAIN, EditContext(is_main_protected=True), False, True),
    (MAIN, EditContext(checked_out_by="Sam"), False, True),
    (BRANCH, EditContext(), False, True),
    (BRANCH, EditContext(), True, False),
])
def test_when_a_push_may_write(api, push, link, context, mine, blocked):
    api.context = context
    plan = push.plan(link, tree(ext("bolt", 1, "bolt")), mine)
    assert bool(plan.blocked_reason) is blocked
    push.execute(plan)
    assert bool(api.writes()) is not blocked


# ---- execute -----------------------------------------------------------


def test_main_push_edits_lines_and_never_replaces(api, push):
    line = api.line("plate", 2, find_number=7)
    glue = api.line("glue", 1)
    plan = push.plan(MAIN, tree(ext("plate", 3, "plate"), ext("bolt", 4, "bolt")), False)
    result = push.execute(plan)
    assert api.writes() == [("put", line.id, {"quantity": "3"}), ("create", [("asm", "bolt", Decimal(4), 8)], False)]
    assert (result.added, result.changed, result.removed, result.failures) == (1, 1, 0, [])
    next(r for r in plan.rows if r.action == REMOVE).selected = True
    push.execute(plan)
    assert ("delete", glue.id) in api.calls


def test_branch_push_saves_first_and_edits_the_copy(api, push):
    api.save_makes_copy = True
    old = api.line("plate", 2, find_number=1)
    result = push.execute(push.plan(BRANCH, tree(ext("plate", 3, "plate"), ext("bolt", 1, "bolt")), True))
    save, put, create = api.writes()
    assert save == ("save", "asm", "b1")
    assert put[1] == api.lines["copy"][0].id != old.id
    assert create[1][0][0] == "copy" and result.item.id == "copy"


def test_nothing_is_written_when_the_bom_moved(api, push):
    plan = push.plan(BRANCH, tree(ext("bolt", 1, "bolt")), True)
    api.line("glue", 1)
    with pytest.raises(CascadiaApiError) as e:
        push.execute(plan)
    assert e.value.code == "BOM_CHANGED" and api.writes() == []


def test_one_refused_line_does_not_stop_the_rest_but_a_dead_server_does(api, push):
    line = api.line("plate", 2)
    plan = push.plan(MAIN, tree(ext("plate", 3, "plate"), ext("bolt", 1, "bolt")), False)
    api.refuse[line.id] = CascadiaApiError(403, "PERMISSION_DENIED", "no")
    result = push.execute(plan)
    assert (result.added, result.changed) == (1, 0) and result.failures == ["PN-plate: no"]
    api.refuse[line.id] = CascadiaApiError(503, "UNREACHABLE", "down")
    with pytest.raises(CascadiaApiError):
        push.execute(plan)


def test_large_boms_are_added_in_batches_with_running_find_numbers(api, push):
    parts = []
    for i in range(501):
        api.items[f"p{i}"] = item(f"p{i}")
        parts.append(ext(f"p{i}", 1, f"p{i}"))
    push.execute(push.plan(MAIN, tree(*parts), False))
    creates = [c for c in api.calls if c[0] == "create"]
    assert [len(c[1]) for c in creates] == [500, 1]
    assert [l[3] for c in creates for l in c[1]] == list(range(1, 502))
