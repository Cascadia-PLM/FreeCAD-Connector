"""Headless exerciser sharing the add-in's actual client code (like the SolidWorks Tools\\ApiHarness).

Runs under plain Python (3.9+) or FreeCADCmd - no FreeCAD needed.

    python tools/api_harness.py auth      http://localhost:3001 <email> <password>
    python tools/api_harness.py smoke     http://localhost:3001 <csc_key>
    python tools/api_harness.py roundtrip http://localhost:3001 <csc_key> [path-to-file] [--design=CODE]
    python tools/api_harness.py ecoflow   http://localhost:3001 <csc_key> <itemId>

auth      login -> mint key -> logout, then validate the key (prints the key).
smoke     health, permissions, programs/designs/branches, item search.
roundtrip create item -> upload file -> file checkin (new version) -> resolve
          via the workflow layer -> cancel. (needs the requirePermission
          server patch described in ../SolidWorksPlugin/server-patches)
          Creates on main while the design is pre-release, on a workspace
          branch once it is protected. --design picks the design by code or id
          (default: the first non-Library one); branch work needs membership of
          that design's program, so use --design=STD-LIB (no program) if the
          server answers 403 PERMISSION_DENIED.
ecoflow   Released item -> ECO (created) -> one-call ECO checkout -> commit
          -> release reservation.
"""
from __future__ import annotations

import os
import sys
import tempfile
from typing import Optional, Tuple

# Windows consoles often default to cp1252; keep the check marks from killing the run.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "Cascadia"))

from cascadia_plm.plm.client import CascadiaApiClient, UploadSpec  # noqa: E402
from cascadia_plm.plm.config_manager import ConfigManager  # noqa: E402
from cascadia_plm.plm.document_link import DocumentLink  # noqa: E402
from cascadia_plm.plm.file_manager import FileManager  # noqa: E402
from cascadia_plm.plm.logger import Logger  # noqa: E402
from cascadia_plm.plm.models import (  # noqa: E402
    CascadiaApiError,
    CreateChangeOrderRequest,
    CreateItemRequest,
)
from cascadia_plm.plm.pdm_workflows import CheckInOptions, PdmWorkflows  # noqa: E402


def _ok(msg: str) -> None:
    print(f"  [ok]   {msg}")


def _fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")


def cmd_auth(base: str, email: str, password: str) -> int:
    api = CascadiaApiClient(base)
    key, key_id, user = api.login_and_mint_key(email, password, "FreeCAD harness")
    _ok(f"minted key {key[:10]}… (id {key_id}) for {user.email if user else '?'}")
    api.set_api_key(key)
    perms = api.get_permissions()
    _ok(f"permissions ok: {perms.user.email if perms.user else '?'}; roles={len(perms.roles)}")
    print(f"\nAPI key: {key}")
    return 0


def cmd_smoke(base: str, key: str) -> int:
    api = CascadiaApiClient(base)
    api.set_api_key(key)
    failures = 0
    try:
        h = api.get_health()
        _ok(f"health: {h.status}")
    except CascadiaApiError as ex:
        _fail(f"health: {ex}")
        failures += 1
    perms = api.get_permissions()
    _ok(f"permissions: {perms.user.email if perms.user else '?'}")
    programs = api.get_programs()
    _ok(f"programs: {len(programs)}")
    designs = api.get_designs()
    _ok(f"designs: {len(designs)}")
    for d in designs[:3]:
        branches = api.get_branches(d.id)
        status = api.get_design_status(d.id)
        main = next((b for b in branches if b.branch_type == "main"), None)
        _ok(f"  {d.code or d.name}: {len(branches)} branches, main={main.id[:8] if main else None}, "
            f"phase={status.phase}, canEditMain={status.can_edit_main_directly}")
        try:
            ecos = api.get_change_orders(d.id)
            editable = api.get_editable_change_orders(d.id)
            _ok(f"    change orders: {len(ecos)} ({len(editable)} accepting scope)")
        except CascadiaApiError as ex:
            _fail(f"    change orders: {ex}")
            failures += 1
    try:
        items = api.search_items("a", limit=5)
        _ok(f"search 'a': {len(items)} hit(s)" + (f" e.g. {items[0].item_number}" if items else ""))
    except CascadiaApiError as ex:
        _fail(f"search: {ex} (needs the requirePermission server patch?)")
        failures += 1
    try:
        ws = api.get_workspaces()
        _ok(f"workspaces: {len(ws)}")
    except CascadiaApiError as ex:
        _fail(f"workspaces: {ex}")
        failures += 1
    return 1 if failures else 0


def _workflows(api: CascadiaApiClient):
    data_dir = tempfile.mkdtemp(prefix="cascadia-harness-")
    logger = Logger(os.path.join(data_dir, "logs"), prefix="Harness")
    cfgm = ConfigManager(data_dir)
    cfgm.load()
    cfgm.config.workspace_root = os.path.join(data_dir, "ws")
    files = FileManager(cfgm, logger)
    return PdmWorkflows(api, cfgm, files, logger), files, data_dir


HARNESS_WORKSPACE = "freecad-harness"  # branch "workspace/freecad-harness", reused across runs


def _edit_branch(api: CascadiaApiClient, design_id: str) -> Tuple[Optional[str], str]:
    """Where this design's edits may go: None (main) while it is still
    pre-release, otherwise a branch - main rejects creates once the design has
    released items (403 BRANCH_PROTECTED).

    Headless stand-in for the guided ECO dialog's "use a workspace branch"
    option: a brand-new part on someone's open ECO branch would add scope to
    their change order, and the ECO path has its own command (`ecoflow`). The
    workspace is reused across runs - re-creating one by name is a 400.
    """
    if api.get_design_status(design_id).can_edit_main_directly:
        return None, "main"

    me = api.get_permissions().user
    my_id = me.id if me else None
    mine = next((b for b in api.get_branches(design_id)
                 if b.branch_type == "workspace" and not b.is_archived and not b.is_locked
                 and b.name.rsplit("/", 1)[-1] == HARNESS_WORKSPACE
                 and (not b.owner_id or not my_id or b.owner_id == my_id)), None)
    if mine is not None:
        return mine.id, mine.name

    ws = api.create_workspace(design_id, HARNESS_WORKSPACE)
    name = ws.branch_name or f"workspace/{HARNESS_WORKSPACE}"
    branch_id = ws.branch_id
    if not branch_id:  # the create response carries the branch NAME; resolve it to the id
        branch_id = next((b.id for b in api.get_branches(design_id) if b.name == name), None)
    if not branch_id:
        raise CascadiaApiError(200, "EMPTY_RESPONSE", f"Workspace {name} created but its branch id did not resolve")
    return branch_id, name


def cmd_roundtrip(base: str, key: str, file_path: str = "", design_ref: str = "") -> int:
    api = CascadiaApiClient(base)
    api.set_api_key(key)
    designs = api.get_designs()
    if design_ref:
        design = next((d for d in designs if design_ref in (d.id, d.code, d.name)), None)
        if design is None:
            _fail(f"no design {design_ref!r} (have: {', '.join(d.code or d.name for d in designs)})")
            return 1
    else:
        design = next((d for d in designs if d.design_type != "Library"), designs[0] if designs else None)
    if design is None:
        _fail("no designs")
        return 1
    wf, files, data_dir = _workflows(api)
    ctx = wf.ensure_design_context(design.id)
    _ok(f"design {ctx.design_code} main={ctx.main_branch_id}")

    if not file_path:
        file_path = os.path.join(data_dir, "harness-part.FCStd")
        with open(file_path, "wb") as f:
            f.write(b"PK\x05\x06" + b"\x00" * 18)  # empty zip = minimal FCStd-shaped file
    branch_id, branch_name = _edit_branch(api, design.id)
    _ok(f"editing on {branch_name}" + ("" if branch_id is None else " (main is protected)"))
    try:
        created = api.create_item(CreateItemRequest(
            item_type="Part", name="FreeCAD harness part", design_id=design.id, branch_id=branch_id,
            part_type="Manufacture", commit_message="FreeCAD harness roundtrip" if branch_id else None))
    except CascadiaApiError as ex:
        _fail(f"create on {branch_name}: {ex.status} {ex.code}: {ex.message}")
        if ex.status == 403:
            _fail(f"branch work needs membership of {ctx.design_code}'s program "
                  f"- retry with --design=STD-LIB (no program)")
        return 1
    _ok(f"created {created.item_number} ({created.id})")

    # A create with branchId grants no reservation and this flow keeps editing,
    # so take one; the reservation names the working-copy row to use from here
    # on (section 2.5 invariant 1).
    item_id = created.id
    if branch_id:
        co = api.checkout_item(created.id, branch_id)
        item_id = (co.branch_item.current_item_id if co.branch_item else None) or created.id
        _ok(f"reserved working copy {item_id}" + (" (new row)" if item_id != created.id else ""))

    up = api.upload_files(item_id, branch_id, [UploadSpec(file_path, "harness upload")])
    f0 = up.files[0]
    _ok(f"uploaded {f0.display_name} v{f0.file_version} id={f0.id}")
    api.file_checkout(f0.id)
    with open(file_path, "ab") as f:
        f.write(b"\x00")
    ci = api.file_checkin(f0.id, file_path, "harness version 2")
    nv = ci.effective_new_version
    _ok(f"file checkin -> new fileId {nv.id if nv else None} v{nv.file_version if nv else '?'} "
        f"(changed={nv.id != f0.id if nv else '?'})")
    link = DocumentLink(item_id=item_id, master_id=created.master_id, item_number=created.item_number,
                        design_id=design.id, branch_id=branch_id)
    resolved = wf.resolve(link, file_path)
    _ok(f"resolved: {resolved.item.item_number if resolved.item else None}, files={len(resolved.files)}, "
        f"native={resolved.native_file.display_name if resolved.native_file else None}")
    if branch_id:  # both locks are independent: the reservation above and any file lock left behind
        wf.cancel_checkout(link, file_path, restore_server_copy=False)
        _ok("cancelled: reservation + file lock released")
    return 0


def cmd_ecoflow(base: str, key: str, item_id: str) -> int:
    api = CascadiaApiClient(base)
    api.set_api_key(key)
    item = api.get_item(item_id)
    _ok(f"item {item.item_number} rev {item.revision} state {item.state} design {item.design_id}")
    ec = api.get_edit_context(item.id)
    _ok(f"edit-context: mainProtected={ec.is_main_protected} checkedOutBy={ec.checked_out_by}")
    if not item.design_id:
        _fail("item has no designId - a change order is created against the designs it affects")
        return 1
    # POST /change-orders (the items route refuses ChangeOrder): designIds, not designId.
    eco = api.create_change_order(CreateChangeOrderRequest(design_ids=[item.design_id],
                                                           name="FreeCAD harness ECO", change_type="ECO",
                                                           reason_for_change="harness"))
    _ok(f"created {eco.item_number}")
    co = api.eco_checkout(eco.id, item.id)
    working = co.branch_item.current_item_id if co.branch_item else None
    branch_id = co.branch.id if co.branch else (co.branch_item.branch_id if co.branch_item else None)
    _ok(f"eco checkout: working copy {working} on branch {branch_id}")
    wf, files, data_dir = _workflows(api)
    local = os.path.join(data_dir, f"{item.item_number}.FCStd")
    with open(local, "wb") as f:
        f.write(b"PK\x05\x06" + b"\x00" * 18)
    link = DocumentLink(item_id=working or item.id, master_id=item.master_id, item_number=item.item_number,
                        design_id=item.design_id, branch_id=branch_id)
    result = wf.check_in(link, local, CheckInOptions(commit_message="harness commit", upload_file=True),
                         progress=lambda m: print(f"    … {m}"))
    _ok(f"check-in done: item {result.updated_link.item_id} rev {result.updated_link.revision} "
        f"newFile={result.new_file_id}")
    return 0


def main(argv) -> int:
    design_ref = next((a.split("=", 1)[1] for a in argv if a.startswith("--design=")), "")
    argv = [a for a in argv if not a.startswith("--design=")]
    if len(argv) < 3:
        print(__doc__)
        return 2
    cmd, base = argv[1], argv[2].rstrip("/")
    try:
        if cmd == "auth" and len(argv) >= 5:
            return cmd_auth(base, argv[3], argv[4])
        if cmd == "smoke" and len(argv) >= 4:
            return cmd_smoke(base, argv[3])
        if cmd == "roundtrip" and len(argv) >= 4:
            return cmd_roundtrip(base, argv[3], argv[4] if len(argv) > 4 else "", design_ref)
        if cmd == "ecoflow" and len(argv) >= 5:
            return cmd_ecoflow(base, argv[3], argv[4])
    except CascadiaApiError as ex:
        _fail(f"{ex.status} {ex.code}: {ex.message}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
