"""Protocol-brain tests with a recording fake API: working-copy id discipline,
ordered check-in, both-locks cancel, branch-scoped file listing fallbacks."""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import pytest

from cascadia_plm.plm.document_link import DocumentLink
from cascadia_plm.plm.models import (
    AtContextResponse,
    Branch,
    CascadiaApiError,
    CascadiaItem,
    CheckoutResponse,
    ConvertResponse,
    Design,
    EditContext,
    FileCheckinResponse,
    FilesResponse,
    VaultFile,
)
from cascadia_plm.plm.pdm_workflows import (
    CheckInOptions,
    PdmWorkflows,
    pick_file_to_version,
    pick_native_file,
    pick_openable_file,
)


def vf(id, name, latest=True, primary=False, hash=None, version=1, checked_out=False, uploaded="2026-01-01T00:00:00Z"):
    return VaultFile(id=id, file_name=name, original_file_name=name, is_latest_version=latest, is_primary_model=primary,
                     file_hash=hash, file_version=version, is_checked_out=checked_out, uploaded_at=uploaded)


class FakeApi:
    """Records every call; returns canned data. Only the methods PdmWorkflows uses."""

    def __init__(self):
        self.calls: List[tuple] = []
        self.items: Dict[str, CascadiaItem] = {}
        self.files: Dict[str, List[VaultFile]] = {}      # item_id -> files
        self.designs = [Design(id="d1", code="TDJ", name="Robot")]
        self.branches = {"d1": [Branch(id="main1", name="main", branch_type="main", design_id="d1"),
                                Branch(id="eco1b", name="eco/ECO-1", branch_type="eco", design_id="d1",
                                       change_order_item_id="eco1")]}
        self.edit_context = EditContext(design_id="d1")
        self.released_of: Dict[str, str] = {}  # working row -> released row
        self.file_bytes = b"SERVER"
        self.update_returns_new_id: Optional[str] = None
        self.step_sources: List[Optional[str]] = []
        self.step_error: Optional[CascadiaApiError] = None
        self.structure_error: Optional[CascadiaApiError] = None

    def put_file_structure(self, file_id, snapshot, ct=None):
        self._c("structure", file_id, snapshot)
        if self.structure_error:
            raise self.structure_error

    def _c(self, *a):
        self.calls.append(a)

    def get_designs(self, ct=None):
        self._c("get_designs")
        return self.designs

    def get_branches(self, design_id, ct=None):
        self._c("get_branches", design_id)
        return self.branches.get(design_id, [])

    def get_item(self, item_id, ct=None):
        self._c("get_item", item_id)
        if item_id not in self.items:
            raise CascadiaApiError(404, "NOT_FOUND", "nope")
        return self.items[item_id]

    def get_edit_context(self, item_id, ct=None):
        self._c("get_edit_context", item_id)
        return self.edit_context

    def get_item_at_context(self, item_id, branch_id=None, released=False, ct=None):
        self._c("at_context", item_id, branch_id, released)
        if released and item_id in self.released_of:
            rid = self.released_of[item_id]
            return AtContextResponse(item=self.items.get(rid), resolved_item_id=rid, exists_at_context=True)
        item = self.items.get(item_id)
        return AtContextResponse(item=item, resolved_item_id=item.id if item else None, exists_at_context=bool(item))

    def get_item_files(self, item_id, branch_id, main_branch_id, ct=None):
        self._c("get_item_files", item_id, branch_id, main_branch_id)
        return FilesResponse(files=list(self.files.get(item_id, [])))

    def search_items(self, query, types=None, state=None, limit=50, design_ids=None, ct=None):
        self._c("search", query)
        return [i for i in self.items.values() if i.item_number == query]

    def checkout_item(self, item_id, branch_id, ct=None):
        self._c("checkout_item", item_id, branch_id)
        return CheckoutResponse()

    def eco_checkout(self, change_order_id, item_id, ct=None):
        self._c("eco_checkout", change_order_id, item_id)
        from cascadia_plm.plm.models import BranchItem
        return CheckoutResponse(branch_item=BranchItem(id="bi", branch_id="eco1b", item_master_id="m", current_item_id="wc1"),
                                branch=self.branches["d1"][1])

    def checkin_item(self, item_id, branch_id, ct=None):
        self._c("checkin_item", item_id, branch_id)

    def cancel_item_checkout(self, item_id, branch_id, ct=None):
        self._c("cancel_item_checkout", item_id, branch_id)

    def file_checkout(self, file_id, ct=None):
        self._c("file_checkout", file_id)

    def file_unlock(self, file_id, ct=None):
        self._c("file_unlock", file_id)

    def download_file(self, file_id, target, ct=None):
        self._c("download", file_id, target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(self.file_bytes)

    def file_checkin(self, file_id, path, description=None, ct=None, derivative_source_file_id=None):
        self._c("file_checkin", file_id, os.path.basename(path), description)
        if path.endswith(".step"):
            self.step_sources.append(derivative_source_file_id)
            if self.step_error:
                raise self.step_error
            return FileCheckinResponse(new_version=vf("NEWSTEP", os.path.basename(path), version=2))
        return FileCheckinResponse(new_version=vf("NEWFILE", os.path.basename(path), version=2, hash="h2"))

    def upload_files(self, item_id, branch_id, specs, ct=None):
        self.step_sources += [s.derivative_source_file_id for s in specs if s.file_path.endswith(".step")]
        self._c("upload_files", item_id, branch_id, [os.path.basename(s.file_path) for s in specs],
                [s.is_thumbnail for s in specs])
        return FilesResponse(files=[vf("UP-" + os.path.basename(s.file_path), os.path.basename(s.file_path)) for s in specs])

    def convert_file(self, file_id, quality, ct=None):
        self._c("convert_file", file_id, quality)
        return ConvertResponse(job_id="job1")

    def set_item_primary_model(self, item_id, file_id, ct=None):
        self._c("set_primary", item_id, file_id)

    def update_item(self, item_id, branch_id, changes, commit_message=None, ct=None):
        self._c("update_item", item_id, branch_id, dict(changes), commit_message)
        new_id = self.update_returns_new_id or item_id
        base = self.items.get(item_id) or CascadiaItem(id=item_id, item_number="PN-1")
        return CascadiaItem(id=new_id, master_id=base.master_id, item_number=base.item_number, revision=base.revision,
                            state=base.state, design_id=base.design_id, name=base.name)

    def get_job(self, job_id, ct=None):
        from cascadia_plm.plm.models import JobStatus
        self._c("get_job", job_id)
        return JobStatus(id=job_id, status="completed")


@pytest.fixture
def env(config_manager, file_manager, logger):
    api = FakeApi()
    wf = PdmWorkflows(api, config_manager, file_manager, logger)
    return api, wf, config_manager, file_manager


def sha(path):
    from cascadia_plm.plm.file_manager import FileManager
    return FileManager.compute_sha256(path)


# ---------------------------------------------------------------- pure pickers

def test_pick_native_prefers_exact_name_then_primary_then_newest():
    files = [vf("a", "other.FCStd", uploaded="2026-01-02T00:00:00Z"), vf("b", "Part.FCStd", primary=True),
             vf("c", "x.step"), vf("d", "old.FCStd", latest=False)]
    assert pick_native_file(files, "part.fcstd").id == "b"
    assert pick_native_file(files).id == "b"
    assert pick_native_file([files[0], files[2]]).id == "a"
    assert pick_native_file([files[2]]) is None


def test_pick_openable_falls_back_to_primary_then_best_importable():
    files = [vf("glb", "m.glb", primary=True), vf("step", "m.step")]
    o = pick_openable_file(files)
    assert o.file.id == "glb" and o.needs_import
    o2 = pick_openable_file([vf("stl", "m.stl"), vf("step", "m.step")])
    assert o2.file.id == "step"  # solids before meshes
    assert pick_openable_file([vf("pdf", "m.pdf")]) is None
    assert not pick_openable_file([vf("n", "m.FCStd"), vf("step", "m.step")]).needs_import


def test_pick_file_to_version_never_crosses_formats():
    files = [vf("step", "Part.step"), vf("fc", "Other.FCStd")]
    assert pick_file_to_version(files, r"C:\ws\Part.FCStd").id == "fc"      # by extension
    assert pick_file_to_version([files[0]], r"C:\ws\Part.FCStd") is None    # a .FCStd must not overwrite the STEP
    assert pick_file_to_version(files, r"C:\ws\other.fcstd").id == "fc"     # exact name wins, case-insensitive


# ---------------------------------------------------------------- context

def test_ensure_design_context_caches_main_branch_and_revalidates_stale(env):
    api, wf, cm, _ = env
    cm.config.context_by_design["d1"] = __import__("cascadia_plm.plm.config_manager", fromlist=["DesignContext"]).DesignContext(
        design_id="d1", design_code="OLD", main_branch_id="STALE")
    ctx = wf.ensure_design_context("d1")
    assert ctx.main_branch_id == "main1" and ctx.design_code == "TDJ"
    n = len(api.calls)
    wf.ensure_design_context("d1")  # validated this session -> no round trip
    assert len(api.calls) == n
    # persisted
    cm2 = type(cm)(os.path.dirname(cm.path))
    cm2.load()
    assert cm2.config.context_by_design["d1"].main_branch_id == "main1"


def test_list_item_files_falls_back_to_unscoped_when_scoped_empty(env):
    api, wf, _, _ = env
    api.files["i1"] = [vf("f", "p.FCStd")]

    def scoped_empty(item_id, branch_id, main_branch_id, ct=None):
        api._c("get_item_files", item_id, branch_id, main_branch_id)
        return FilesResponse(files=[] if (branch_id or main_branch_id) else api.files[item_id])
    api.get_item_files = scoped_empty
    assert [f.id for f in wf.list_item_files("i1", "b", "m")] == ["f"]
    assert ("get_item_files", "i1", None, None) in api.calls


# ---------------------------------------------------------------- resolve

def test_resolve_recovers_stale_item_id_via_master_at_context(env, tmp_path):
    api, wf, _, _ = env
    api.items["new-row"] = CascadiaItem(id="new-row", master_id="new-row", item_number="PN-1", design_id="d1", revision="A")
    link = DocumentLink(item_id="gone", master_id="new-row", item_number="PN-1", design_id="d1")
    local = tmp_path / "PN-1.FCStd"
    local.write_bytes(b"x")
    r = wf.resolve(link, str(local))
    assert r.item.id == "new-row" and link.item_id == "new-row"
    assert ("at_context", "new-row", None, True) in api.calls


def test_resolve_reports_eco_number_and_freshness(env, tmp_path, file_manager):
    api, wf, _, fm = env
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="PN-2", design_id="d1", revision="-abc")
    api.items["eco1"] = CascadiaItem(id="eco1", item_number="ECO-000001", item_type="ChangeOrder")
    api.files["wc"] = [vf("f1", "PN-2.FCStd", hash="srvhash")]
    local = tmp_path / "PN-2.FCStd"
    local.write_bytes(b"local")
    e = fm.get_or_create_entry(str(local))
    e.checked_out_by_me = True
    fm.mark_synced(e, "f0", 1, "oldhash")
    r = wf.resolve(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b"), str(local))
    assert r.eco_number == "ECO-000001"
    assert r.checked_out_by_me and r.server_file_newer and not r.locally_modified
    assert r.native_file.id == "f1"


def test_working_copy_without_files_falls_back_to_released_row(env, tmp_path):
    api, wf, _, _ = env
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="PN-3", design_id="d1")
    api.items["rel"] = CascadiaItem(id="rel", master_id="m", item_number="PN-3", design_id="d1", revision="A", state="Released")
    api.released_of["wc"] = "rel"
    api.files["rel"] = [vf("relf", "PN-3.FCStd")]
    plan = wf.peek(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b"), str(tmp_path / "PN-3.FCStd"))
    assert plan.file.id == "relf" and plan.needs_download and not plan.format_differs


# ---------------------------------------------------------------- check out

def test_check_out_via_eco_primitive_repoints_link_to_working_copy(env, tmp_path, file_manager):
    api, wf, _, fm = env
    api.items["row1"] = CascadiaItem(id="row1", master_id="m", item_number="PN-4", design_id="d1", revision="A", state="Released")
    api.items["wc1"] = CascadiaItem(id="wc1", master_id="m", item_number="PN-4", design_id="d1", revision="-x", state="Draft")
    api.released_of["wc1"] = "row1"
    api.files["row1"] = [vf("nat", "PN-4.FCStd", hash="h-server")]
    local = tmp_path / "ws" / "PN-4.FCStd"
    r = wf.check_out(DocumentLink(item_id="row1", master_id="m", design_id="d1"), str(local), "", "eco1")
    assert r.link.item_id == "wc1" and r.link.branch_id == "eco1b"       # section 2.5 invariant 1
    assert r.downloaded_bytes and local.read_bytes() == b"SERVER"
    names = [c[0] for c in api.calls]
    assert names.index("eco_checkout") < names.index("file_checkout") < names.index("download")
    e = fm.get_entry(str(local))
    assert e.checked_out_by_me and e.item_id == "wc1" and e.server_file_id == "nat"


def test_check_out_skips_download_when_local_matches_hash_or_format_differs(env, tmp_path):
    api, wf, _, _ = env
    local = tmp_path / "PN-5.FCStd"
    local.write_bytes(b"SERVER")
    api.items["i"] = CascadiaItem(id="i", master_id="m", item_number="PN-5", design_id="d1")
    api.files["i"] = [vf("nat", "PN-5.FCStd", hash=sha(str(local)))]
    r = wf.check_out(DocumentLink(item_id="i", design_id="d1"), str(local), "main1", None)
    assert not r.downloaded_bytes and ("file_checkout", "nat") in api.calls
    # interchange-only item: lock the GLB, keep the local .FCStd untouched
    api.calls.clear()
    api.files["i"] = [vf("glb", "PN-5.glb", primary=True)]
    local.write_bytes(b"MY WORK")
    r2 = wf.check_out(DocumentLink(item_id="i", design_id="d1"), str(local), "main1", None)
    assert r2.needs_import and not r2.downloaded_bytes and local.read_bytes() == b"MY WORK"
    assert ("file_checkout", "glb") in api.calls


# ---------------------------------------------------------------- check in

def test_check_in_runs_ordered_protocol_on_branch(env, tmp_path, file_manager):
    api, wf, cm, fm = env
    local = tmp_path / "PN-6.FCStd"
    local.write_bytes(b"bytes")
    step = tmp_path / "PN-6.step"
    step.write_bytes(b"ISO-10303")
    png = tmp_path / "PN-6.png"
    png.write_bytes(b"png")
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="PN-6", design_id="d1", revision="-x")
    api.files["wc"] = [vf("oldfile", "PN-6.FCStd", checked_out=False)]
    api.update_returns_new_id = "wc2"  # first save of a draft repoints the working copy

    opts = CheckInOptions(commit_message="did work", upload_file=True, property_changes={"name": "N"},
                          step_file_path=str(step), thumbnail_path=str(png), keep_checked_out=False, mesh_quality="high")
    r = wf.check_in(DocumentLink(item_id="wc", master_id="m", design_id="d1", branch_id="eco1b"), str(local), opts)

    names = [c[0] for c in api.calls]
    # 1 file version (re-lock drifted lock first) -> primary -> 2 STEP+convert -> 3 thumbnail -> 4 commit -> 5 release
    order = ["file_checkout", "file_checkin", "set_primary", "upload_files", "convert_file", "upload_files", "update_item", "checkin_item"]
    idx = [names.index(n) if names.count(n) == 1 else None for n in set(order)]
    assert names.index("file_checkin") < names.index("set_primary") < names.index("convert_file") < names.index("update_item") < names.index("checkin_item")
    assert names.count("upload_files") == 2
    assert ("update_item", "wc", "eco1b", {"name": "N"}, "did work") in api.calls
    assert ("checkin_item", "wc2", "eco1b") in api.calls              # release uses the refreshed id (invariant 2)
    assert ("set_primary", "wc", "NEWFILE") in api.calls
    assert r.new_file_id == "NEWFILE" and r.convert_job_id == "job1" and r.became_primary_model
    assert r.updated_link.item_id == "wc2" and r.updated_link.file_id == "NEWFILE"
    e = fm.get_entry(str(local))
    assert not e.checked_out_by_me and e.server_file_id == "NEWFILE" and e.item_id == "wc2"


def test_check_in_on_branch_commits_even_without_changes_and_keep_checked_out_relocks(env, tmp_path, file_manager):
    api, wf, _, fm = env
    local = tmp_path / "PN-7.FCStd"
    local.write_bytes(b"bytes")
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="PN-7", design_id="d1")
    api.files["wc"] = [vf("oldfile", "PN-7.FCStd", checked_out=True)]
    r = wf.check_in(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b"), str(local),
                    CheckInOptions(commit_message="m", keep_checked_out=True))
    assert ("update_item", "wc", "eco1b", {}, "m") in api.calls        # always commit on a branch
    assert ("file_checkout", "NEWFILE") in api.calls                   # re-lock the NEW version
    assert not any(c[0] == "checkin_item" for c in api.calls)
    assert fm.get_entry(str(local)).checked_out_by_me


def test_check_in_uploads_new_file_when_no_same_format_file_exists(env, tmp_path):
    api, wf, _, _ = env
    local = tmp_path / "PN-8.FCStd"
    local.write_bytes(b"bytes")
    api.items["i"] = CascadiaItem(id="i", master_id="m", item_number="PN-8", design_id="d1")
    api.files["i"] = [vf("step", "PN-8.step", primary=True)]
    r = wf.check_in(DocumentLink(item_id="i", design_id="d1"), str(local), CheckInOptions(commit_message="m"))
    assert ("upload_files", "i", None, ["PN-8.FCStd"], [False]) in api.calls
    assert not any(c[0] == "file_checkin" for c in api.calls)
    assert ("set_primary", "i", "UP-PN-8.FCStd") in api.calls and r.became_primary_model
    assert not any(c[0] == "update_item" for c in api.calls)           # main + no changes -> no PUT


@pytest.mark.parametrize("error", [None, CascadiaApiError(404, "NOT_FOUND", "server before 0.7")])
def test_check_in_ties_structure_and_step_to_the_new_version(env, tmp_path, error):
    api, wf, _, _ = env
    local, step = tmp_path / "A.FCStd", tmp_path / "A.step"
    local.write_bytes(b"bytes")
    step.write_bytes(b"ISO")
    api.structure_error = error
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="A", design_id="d1")
    api.files["wc"] = [vf("oldfile", "A.FCStd")]
    r = wf.check_in(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b", file_id="oldfile"), str(local),
                    CheckInOptions(commit_message="m", step_file_path=str(step), structure={"schemaVersion": 2}))
    names = [c[0] for c in api.calls]
    assert ("structure", "NEWFILE", {"schemaVersion": 2}) in api.calls
    assert names.index("structure") < names.index("checkin_item")  # needs the reservation
    assert api.step_sources == ["NEWFILE"] and r.new_file_id == "NEWFILE"


def _check_in_with_step(env, tmp_path, *step_files):
    api, wf, _, _ = env
    local, step = tmp_path / "A.FCStd", tmp_path / "A.step"
    local.write_bytes(b"bytes")
    step.write_bytes(b"ISO")
    api.items["wc"] = CascadiaItem(id="wc", master_id="m", item_number="A", design_id="d1")
    api.files["wc"] = [vf("oldfile", "A.FCStd"), *step_files]
    return wf.check_in(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b"), str(local),
                       CheckInOptions(commit_message="m", step_file_path=str(step)))


def _derived(id, name="A.step", **kw):
    f = vf(id, name, **kw)
    f.extra = {"derivativeSourceFileId": "oldfile"}
    return f


def test_check_in_versions_the_step_it_exported_before(env, tmp_path):
    r = _check_in_with_step(env, tmp_path, _derived("s1"), _derived("s2", uploaded="2026-02-01T00:00:00Z"),
                            _derived("s0", latest=False, uploaded="2026-03-01T00:00:00Z"))
    api = env[0]
    assert ("file_checkout", "s2") in api.calls                        # the newest current one
    assert [c[1] for c in api.calls if c[0] == "file_checkin"] == ["oldfile", "s2"]
    assert not any(c[0] == "upload_files" for c in api.calls)
    assert api.step_sources == ["NEWFILE"]
    assert ("convert_file", "NEWSTEP", "standard") in api.calls and r.convert_job_id == "job1"


def test_check_in_versions_a_step_from_a_server_that_records_no_source(env, tmp_path):
    old = vf("s1", "A.step")
    old.extra = {"metadata": {"description": "STEP derivative (auto-exported)"}}
    _check_in_with_step(env, tmp_path, old)
    assert any(c[:2] == ("file_checkin", "s1") for c in env[0].calls)


def test_check_in_never_versions_a_step_someone_uploaded(env, tmp_path):
    _check_in_with_step(env, tmp_path, vf("supplier", "A.step"), _derived("other", "B.step"))
    api = env[0]
    assert [c[1] for c in api.calls if c[0] == "file_checkin"] == ["oldfile"]
    assert ("upload_files", "wc", "eco1b", ["A.step"], [False]) in api.calls


def test_failed_step_version_releases_its_lock_and_does_not_stop_the_check_in(env, tmp_path):
    env[0].step_error = CascadiaApiError(500, "INTERNAL", "boom")
    r = _check_in_with_step(env, tmp_path, _derived("s1"))
    api = env[0]
    assert ("file_unlock", "s1") in api.calls and r.convert_job_id is None
    assert any(c[0] == "checkin_item" for c in api.calls)


def test_push_structure_only_goes_to_the_version_the_local_file_came_from(env, tmp_path):
    api, wf, _, fm = env
    local = tmp_path / "A.FCStd"
    local.write_bytes(b"bytes")
    item = CascadiaItem(id="i", master_id="m", item_number="A", design_id="d1")
    link = DocumentLink(item_id="i", design_id="d1")
    fm.mark_synced(fm.get_or_create_entry(str(local)), "f1", 1, "h1")
    api.files["i"] = [vf("f1", "A.FCStd", hash="h1")]
    assert wf.push_structure(item, link, str(local), {})
    api.files["i"] = [vf("f2", "A.FCStd", hash="h2", version=2)]  # someone checked in since
    assert not wf.push_structure(item, link, str(local), {})
    assert [c[1] for c in api.calls if c[0] == "structure"] == ["f1"]


def test_check_in_guards_upload_size(env, tmp_path):
    api, wf, cm, _ = env
    cm.config.max_upload_size_mb = 1
    local = tmp_path / "big.FCStd"
    local.write_bytes(b"\0" * (1024 * 1024 + 1))
    api.items["i"] = CascadiaItem(id="i", item_number="PN-9", design_id="d1")
    with pytest.raises(CascadiaApiError) as ei:
        wf.check_in(DocumentLink(item_id="i", design_id="d1"), str(local), CheckInOptions(commit_message="m"))
    assert ei.value.code == "FILE_TOO_LARGE"


# ---------------------------------------------------------------- cancel / get latest

def test_cancel_checkout_releases_both_locks_and_optionally_restores(env, tmp_path, file_manager):
    api, wf, _, fm = env
    local = tmp_path / "PN-10.FCStd"
    local.write_bytes(b"mine")
    api.items["wc"] = CascadiaItem(id="wc", item_number="PN-10", design_id="d1")
    api.files["wc"] = [vf("nat", "PN-10.FCStd", checked_out=True, hash="h")]
    e = fm.get_or_create_entry(str(local))
    e.checked_out_by_me = True
    fm.update_entry(e)
    wf.cancel_checkout(DocumentLink(item_id="wc", design_id="d1", branch_id="eco1b"), str(local), restore_server_copy=True)
    assert ("cancel_item_checkout", "wc", "eco1b") in api.calls and ("file_unlock", "nat") in api.calls
    assert local.read_bytes() == b"SERVER" and not fm.get_entry(str(local)).checked_out_by_me


def test_get_latest_downloads_only_when_server_hash_moved(env, tmp_path, file_manager):
    api, wf, _, fm = env
    local = tmp_path / "PN-11.FCStd"
    local.write_bytes(b"SERVER")
    api.items["i"] = CascadiaItem(id="i", item_number="PN-11", design_id="d1", revision="B")
    api.files["i"] = [vf("nat", "PN-11.FCStd", hash="h1")]
    e = fm.get_or_create_entry(str(local))
    fm.mark_synced(e, "nat", 1, "h1")
    item, downloaded = wf.get_latest(DocumentLink(item_id="i", design_id="d1"), str(local))
    assert item.revision == "B" and not downloaded
    api.files["i"] = [vf("nat2", "PN-11.FCStd", hash="h2", version=2)]
    _, downloaded2 = wf.get_latest(DocumentLink(item_id="i", design_id="d1"), str(local))
    assert downloaded2 and fm.get_entry(str(local)).server_file_id == "nat2"


def test_poll_job_returns_terminal(env):
    api, wf, _, _ = env
    job = wf.poll_job("job1", 5, interval=0.01)
    assert job is not None and job.status == "completed"
