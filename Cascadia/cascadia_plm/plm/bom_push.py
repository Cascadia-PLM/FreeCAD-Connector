"""Push: make an assembly item's BOM say what the CAD assembly contains.

Two passes, so nothing is written that the user has not seen:

- ``plan``    reads the item's BOM and resolves every component, giving one
              ``BomRow`` per difference (and per thing Push cannot do).
- ``execute`` writes the rows the user left selected.

``plan_tree`` / ``execute_tree`` do the same for an assembly and its
sub-assemblies: each one's BOM belongs to its own item, in the context its own
document is linked in, so a tree is a list of independent single-level plans.

Rules worth knowing before changing this:

- Lines and components match on ``masterId``. A line names one version of the
  child and the server follows it forward, so row ids never compare reliably.
- **Never ``replaceExisting``**: it deletes every BOM line of the parent,
  including those CAD knows nothing about (glue, labels), along with their
  find numbers, designators and option conditions. A line that is only in
  Cascadia is offered for removal, never removed by default.
- A plain branch checkout may still share its row with ``main``; the first save
  gives the branch its own copy, with new line ids. So on a branch ``execute``
  saves the item first and only then reads the lines it is going to edit.
- The server commits each BOM edit to history itself; there is no closing commit.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .assembly import AssemblyTree, CadComponent, flatten_components
from .cancellation import NONE, CancellationToken, ProgressFn, report
from .client import CascadiaApiClient
from .document_link import DocumentLink
from .logger import Logger
from .models import BomLine, CascadiaApiError, CascadiaItem, RelationshipCreate, dec_str
from .pdm_workflows import PdmWorkflows

ADD = "add"
CHANGE = "change"
REMOVE = "remove"            # in Cascadia only; off unless the user selects it
SAME = "same"
UNLINKED = "unlinked"        # the component's document has no Cascadia item
UNAVAILABLE = "unavailable"  # linked, but unusable here; see note
CONFLICT = "conflict"        # several lines for one child: a person decides

# (row id, branch) -> the version found there, or why there is none.
ResolvedItems = Dict[Tuple[str, Optional[str]], Tuple[Optional[CascadiaItem], str]]

WRITABLE = (ADD, CHANGE, REMOVE)
BATCH_SIZE = 500


@dataclass
class NewItem:
    """The item a component without one could get. One object per component
    document, shared by every row (in any assembly) that uses it. Never created
    unless the user asks for it."""

    key: str
    file_path: str
    name: str
    problem: str = ""  # why it cannot be created now
    selected: bool = False
    part_type: str = "Manufacture"
    item: Optional[CascadiaItem] = None  # set once created
    branch_id: Optional[str] = None      # where it was created; None = main


@dataclass
class BomRow:
    action: str
    label: str = ""
    item_number: Optional[str] = None
    name: Optional[str] = None
    cad_quantity: Optional[int] = None
    plm_quantity: Optional[Decimal] = None
    note: str = ""
    selected: bool = False
    target_id: Optional[str] = None  # ADD: the child version to name
    line: Optional[BomLine] = None   # CHANGE / REMOVE
    new_item: Optional[NewItem] = None  # UNLINKED

    @property
    def writable(self) -> bool:
        return self.action in WRITABLE


@dataclass
class BomPlan:
    link: DocumentLink = field(default_factory=DocumentLink)
    item: Optional[CascadiaItem] = None
    rows: List[BomRow] = field(default_factory=list)
    # Why this BOM cannot be written now (the comparison still shows). None = it can.
    blocked_reason: Optional[str] = None
    baseline: Counter = field(default_factory=Counter)
    # Set as soon as execute may have written, so that it survives an error or
    # a cancel: the document must learn about a new item row either way.
    result: Optional["PushResult"] = None

    @property
    def title(self) -> str:
        if self.item is not None:
            return f"{self.item.item_number} — {self.item.name}"
        return self.link.item_number or "Unknown item"

    @property
    def in_sync(self) -> bool:
        return self.item is not None and all(r.action == SAME for r in self.rows)

    def count(self, action: str) -> int:
        return sum(1 for r in self.rows if r.action == action)


@dataclass
class PushResult:
    item: Optional[CascadiaItem] = None
    added: int = 0
    changed: int = 0
    removed: int = 0
    failures: List[str] = field(default_factory=list)


@dataclass
class PushSource:
    """One assembly document of the tree being pushed."""

    link: DocumentLink
    tree: AssemblyTree
    checked_out_by_me: bool = False
    problem: Optional[str] = None  # why its component counts cannot be trusted


def is_fatal(ex: CascadiaApiError) -> bool:
    """Nothing after this can work either."""
    return ex.is_auth_failure or ex.code in ("UNREACHABLE", "TIMEOUT")


def _fingerprint(line: BomLine) -> Tuple[Any, ...]:
    """A line's content, apart from its id (which a new working copy changes)."""
    return (line.target_master_id, dec_str(line.quantity), line.find_number, line.reference_designator or "")


class BomPush:
    def __init__(self, api: CascadiaApiClient, workflows: PdmWorkflows, logger: Logger) -> None:
        self._api = api
        self._workflows = workflows
        self._logger = logger

    # ------------------------------------------------------------------
    # Whole tree
    # ------------------------------------------------------------------

    def plan_tree(self, sources: List[PushSource], progress: ProgressFn = None,
                  ct: CancellationToken = NONE) -> List[BomPlan]:
        """One plan per source, in the same order. ``sources[0]`` is the
        assembly being pushed; a problem there raises, while one in a
        sub-assembly only blocks that sub-assembly."""
        plans: List[BomPlan] = []
        seen: ResolvedItems = {}
        for n, source in enumerate(sources):
            ct.check()
            prefix = f"{source.link.item_number or source.tree.file_name}: " if len(sources) > 1 else ""

            def step(message: str, prefix: str = prefix) -> None:
                report(progress, prefix + message)

            if n and source.problem:
                plans.append(BomPlan(link=source.link, blocked_reason=source.problem))
                continue
            try:
                plans.append(self.plan(source.link, source.tree, source.checked_out_by_me, step, ct, seen))
            except CascadiaApiError as ex:
                if n == 0 or is_fatal(ex):
                    raise
                plans.append(BomPlan(link=source.link, blocked_reason=ex.message))
        self._block_shared_items(sources, plans)
        shared: Dict[str, NewItem] = {}
        for plan in plans:
            for row in plan.rows:
                if row.new_item is not None:
                    row.new_item = shared.setdefault(row.new_item.key, row.new_item)
        return plans

    @staticmethod
    def use_new_items(plans: List[BomPlan]) -> List[str]:
        """Turn the rows of components that now have an item into BOM lines to
        add. Returns what could not be: an item made on one branch does not
        exist for an assembly on another."""
        problems = []
        for plan in plans:
            for row in plan.rows:
                new = row.new_item
                if row.action != UNLINKED or new is None or new.item is None or plan.blocked_reason:
                    continue
                row.item_number, row.name = new.item.item_number, new.item.name
                if new.branch_id is None or new.branch_id == plan.link.branch_id:
                    row.action, row.selected, row.target_id, row.note = ADD, True, new.item.id, ""
                else:
                    row.action, row.note = UNAVAILABLE, "It was created on another branch."
                    problems.append(f"{new.item.item_number} is not on the BOM of {plan.link.item_number}, "
                                    "which is on another branch.")
        return problems

    @staticmethod
    def _block_shared_items(sources: List[PushSource], plans: List[BomPlan]) -> None:
        """Two documents linked to one item would overwrite each other's BOM.
        The assembly the user is pushing wins; otherwise a person decides."""
        by_item: Dict[str, List[int]] = {}
        for n, plan in enumerate(plans):
            if plan.item is not None:
                by_item.setdefault(plan.item.master_id or plan.item.id, []).append(n)
        for group in by_item.values():
            if len(group) < 2:
                continue
            names = ", ".join(sorted(sources[n].tree.file_name for n in group))
            for n in group:
                if n:
                    plans[n].blocked_reason = f"Several files are linked to this item: {names}."

    def execute_tree(self, plans: List[BomPlan], progress: ProgressFn = None, ct: CancellationToken = NONE) -> None:
        """Write the selected rows of every plan, sub-assemblies first. The
        outcome is in each ``plan.result``, also when this raises."""
        for n in range(len(plans) - 1, -1, -1):
            plan = plans[n]
            ct.check()
            try:
                self.execute(plan, progress, ct)
            except CascadiaApiError as ex:
                if is_fatal(ex):
                    raise
                self._logger.warning(f"BOM of {plan.title}: {ex.code} {ex.message}")
                assert plan.result is not None
                plan.result.failures.append(ex.message)
            old, new = plan.item, plan.result.item if plan.result else None
            if old is None or new is None or old.id == new.id:
                continue
            # The save gave this sub-assembly its own row on the branch: lines
            # still to be added on that branch should name it.
            for parent in plans[:n]:
                if parent.link.branch_id == plan.link.branch_id:
                    for row in parent.rows:
                        if row.action == ADD and row.target_id == old.id:
                            row.target_id = new.id

    # ------------------------------------------------------------------
    # Plan
    # ------------------------------------------------------------------

    def plan(self, link: DocumentLink, tree: AssemblyTree, checked_out_by_me: bool,
             progress: ProgressFn = None, ct: CancellationToken = NONE,
             seen: Optional[ResolvedItems] = None) -> BomPlan:
        report(progress, "Loading the BOM…")
        item = self._workflows.current_item(link, ct)
        if item is None:
            raise CascadiaApiError(404, "NOT_FOUND",
                                   f"{link.item_number or 'This item'} no longer exists in Cascadia.")
        plan = BomPlan(link=link, item=item)
        plan.blocked_reason = self._blocked_reason(link, item, checked_out_by_me, ct)

        lines = self._api.get_bom_lines(item.id, ct)
        plan.baseline = Counter(_fingerprint(l) for l in lines)
        by_master: Dict[str, List[BomLine]] = {}
        for line in lines:
            by_master.setdefault(line.target_master_id, []).append(line)

        # Resolve components; two files linked to one item are one BOM line.
        components = flatten_components(tree.components)
        wanted: Dict[str, Tuple[CascadiaItem, List[CadComponent]]] = {}
        for i, c in enumerate(components, 1):
            ct.check()
            report(progress, f"Resolving components… ({i} of {len(components)})")
            if c.link is None:
                plan.rows.append(BomRow(UNLINKED, label=c.label, cad_quantity=c.quantity,
                                        note="Not in Cascadia yet. Tick it to create its item, or use Link.",
                                        new_item=NewItem(c.key, c.file_path, c.label) if c.file_path else None))
                continue
            child, problem = self._resolve_component(c.link, link, item, ct, {} if seen is None else seen)
            if child is None:
                plan.rows.append(BomRow(UNAVAILABLE, label=c.label, item_number=c.link.item_number,
                                        cad_quantity=c.quantity, note=problem))
                # Its line, if any, is not "only in Cascadia".
                by_master.pop(c.link.master_id or "", None)
                continue
            wanted.setdefault(child.master_id or child.id, (child, []))[1].append(c)

        for master_id, (child, parts) in wanted.items():
            quantity = sum(c.quantity for c in parts)
            row = BomRow(SAME, label=parts[0].label, item_number=child.item_number, name=child.name,
                         cad_quantity=quantity, target_id=child.id)
            if len(parts) > 1:
                row.note = "Counts " + ", ".join(sorted(c.file_name for c in parts)) + ", all linked to this item."
            elif len(parts[0].object_names) > 1:
                row.note = "Counts different objects of the same file."
            own = by_master.pop(master_id, [])
            if not own:
                row.action, row.selected = ADD, True
            else:
                known = [l.quantity for l in own if l.quantity is not None]
                row.plm_quantity = sum(known, Decimal(0)) if known else None
                if row.plm_quantity != quantity:
                    if len(own) == 1:
                        row.action, row.selected, row.line = CHANGE, True, own[0]
                    else:
                        row.action = CONFLICT
                        row.note = f"On {len(own)} BOM lines. Decide in Cascadia which one to change."
            plan.rows.append(row)

        for own in by_master.values():
            for line in own:
                t = line.target
                plan.rows.append(BomRow(REMOVE, item_number=t.item_number if t else None, name=t.name if t else None,
                                        plm_quantity=line.quantity, line=line,
                                        note="Not in the CAD assembly. Kept unless you select it."))
        return plan

    def _blocked_reason(self, link: DocumentLink, item: CascadiaItem, checked_out_by_me: bool,
                        ct: CancellationToken) -> Optional[str]:
        if checked_out_by_me:
            return None
        context = self._api.get_edit_context(item.id, ct)
        if context.checked_out_by:
            return f"{item.item_number} is checked out by {context.checked_out_by}."
        if link.branch_id or context.is_main_protected:
            return f"Check out {item.item_number} to push its BOM."
        return None  # never-released item on an unprotected main: editable as it stands

    def _resolve_component(self, child: DocumentLink, parent: DocumentLink, parent_item: CascadiaItem,
                           ct: CancellationToken, seen: ResolvedItems) -> Tuple[Optional[CascadiaItem], str]:
        """The child version a line written in the parent's context should
        name: the parent branch's own when the design is shared, else main's."""
        same_design = bool(child.design_id) and child.design_id == (parent_item.design_id or parent.design_id)
        branch_id = parent.branch_id if same_design else None
        key = (child.item_id, branch_id)
        if key not in seen:  # the same bolt is in many sub-assemblies
            try:
                at = self._api.get_item_at_context(child.item_id, branch_id=branch_id, released=branch_id is None,
                                                   ct=ct)
                seen[key] = (at.item, "" if at.item is not None else
                             "It has no version on this branch yet (it may be on another change order).")
            except CascadiaApiError as ex:
                if not (ex.is_not_found or ex.status == 403):
                    raise
                seen[key] = (None, "Its item was deleted, or you have no access to it.")
        found, problem = seen[key]
        if found is not None and (found.master_id or found.id) == (parent_item.master_id or parent_item.id):
            return None, "It is linked to the same item as the assembly itself."
        return found, problem

    # ------------------------------------------------------------------
    # Execute
    # ------------------------------------------------------------------

    def execute(self, plan: BomPlan, progress: ProgressFn = None, ct: CancellationToken = NONE) -> PushResult:
        """Write the selected rows. Lines are independent edits server-side,
        so one refused line is reported and the rest still go through; a
        re-run plans afresh and picks up whatever is left."""
        rows = [r for r in plan.rows if r.selected and r.writable]
        result = plan.result = PushResult(item=plan.item)
        if plan.item is None or plan.blocked_reason or not rows:
            return result

        report(progress, "Checking the BOM…")
        self._require_unchanged(plan, self._api.get_bom_lines(plan.item.id, ct))
        if plan.link.branch_id:
            # The save that separates the working copy from main (see module docstring).
            result.item = self._api.update_item(plan.item.id, plan.link.branch_id, {},
                                                "BOM push from FreeCAD", ct)
        assert result.item is not None
        lines = self._api.get_bom_lines(result.item.id, ct)
        self._require_unchanged(plan, lines)
        available: Dict[Tuple[Any, ...], List[BomLine]] = {}
        for line in lines:
            available.setdefault(_fingerprint(line), []).append(line)

        edits = [r for r in rows if r.action != ADD]
        for i, row in enumerate(edits, 1):
            ct.check()
            report(progress, f"Updating BOM lines… ({i} of {len(edits)})")
            assert row.line is not None
            line = available[_fingerprint(row.line)].pop()
            try:
                if row.action == CHANGE:
                    self._api.update_relationship(line.id, {"quantity": str(row.cad_quantity)}, ct)
                    result.changed += 1
                else:
                    self._api.delete_relationship(line.id, ct)
                    result.removed += 1
            except CascadiaApiError as ex:
                self._note_failure(result, row, ex)

        adds = [r for r in rows if r.action == ADD]
        next_find = max((l.find_number or 0 for l in lines), default=0) + 1
        for start in range(0, len(adds), BATCH_SIZE):
            ct.check()
            report(progress, "Adding BOM lines…")
            chunk = adds[start:start + BATCH_SIZE]
            request = [RelationshipCreate(source_id=result.item.id, target_id=r.target_id or "",
                                          quantity=Decimal(r.cad_quantity or 0), find_number=next_find + start + i)
                       for i, r in enumerate(chunk)]
            try:
                response = self._api.batch_create_relationships(request, replace_existing=False, ct=ct)
                result.added += response.created_count
                result.failures.extend(e.error or "A BOM line was refused." for e in response.errors)
            except CascadiaApiError as ex:
                for r in chunk:
                    self._note_failure(result, r, ex)
        return result

    def _note_failure(self, result: PushResult, row: BomRow, ex: CascadiaApiError) -> None:
        if is_fatal(ex):
            raise ex
        self._logger.warning(f"BOM {row.action} {row.item_number}: {ex.code} {ex.message}")
        result.failures.append(f"{row.item_number or row.label}: {ex.message}")

    @staticmethod
    def _require_unchanged(plan: BomPlan, lines: List[BomLine]) -> None:
        if Counter(_fingerprint(l) for l in lines) != plan.baseline:
            raise CascadiaApiError(409, "BOM_CHANGED",
                                   "The BOM changed in Cascadia while this comparison was open. "
                                   "Nothing was written. Run Push again.")
