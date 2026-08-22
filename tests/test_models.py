from decimal import Decimal

from cascadia_plm.plm.models import (
    CascadiaApiError,
    CascadiaItem,
    CreateChangeOrderRequest,
    CreateItemRequest,
    DesignStatusResponse,
    FileCheckinResponse,
    FileLockStatus,
    FilesResponse,
    JobStatus,
    VaultFile,
    dec_str,
    is_working_revision,
)


def test_item_parses_camel_case_and_keeps_extra():
    item = CascadiaItem.from_dict({
        "id": "row-1", "masterId": "m-1", "itemNumber": "PN-1", "revision": "A", "itemType": "Part",
        "name": "Bracket", "state": "Released", "designId": "d-1", "weight": "1.250", "weightUnit": "kg",
        "attributes": {"finish": "anodized"}, "someNewField": 42,
    })
    assert item.id == "row-1" and item.master_id == "m-1" and item.item_number == "PN-1"
    assert item.weight == Decimal("1.250")
    assert item.attributes == {"finish": "anodized"}
    assert item.extra == {"someNewField": 42}
    assert item.display_revision() == "A"
    assert not item.has_working_revision


def test_working_revisions_are_never_shown_raw():
    for rev in (None, "", "-", "DRAFT", "-a1b2c3d4"):
        item = CascadiaItem.from_dict({"id": "x", "revision": rev})
        assert item.has_working_revision
        assert item.display_revision() == "(in work)"
        assert item.display_revision("ECO-000123") == "(in work on ECO-000123)"


def test_design_status_can_edit_main_prefers_branch_options():
    s = DesignStatusResponse.from_dict({"protection": {"isMainBranchProtected": True, "phase": "post-release"},
                                        "branchOptions": {"canEditMainDirectly": True, "phase": "pre-release"}})
    assert s.can_edit_main_directly is True
    assert s.phase == "pre-release"
    s2 = DesignStatusResponse.from_dict({"protection": {"isMainBranchProtected": True}})
    assert s2.can_edit_main_directly is False
    assert DesignStatusResponse.from_dict({}).can_edit_main_directly is True


def test_files_response_tolerates_bare_array():
    r = FilesResponse.from_dict([{"id": "f1", "fileName": "a.FCStd", "isLatestVersion": True}])
    assert len(r.files) == 1 and r.files[0].display_name == "a.FCStd"
    r2 = FilesResponse.from_dict({"files": [{"id": "f2", "fileName": "b", "originalFileName": "B.FCStd"}], "count": 1})
    assert r2.files[0].display_name == "B.FCStd" and r2.count == 1


def test_file_checkin_effective_new_version_prefers_new_version():
    r = FileCheckinResponse.from_dict({"newVersion": {"id": "new"}, "file": {"id": "old"}})
    assert r.effective_new_version.id == "new"
    assert FileCheckinResponse.from_dict({"file": {"id": "only"}}).effective_new_version.id == "only"


def test_lock_status_flat_shape_and_locked_by_name():
    s = FileLockStatus.from_dict({"isLocked": True, "lockedBy": {"name": "Ada", "email": "ada@x"}, "lockedFor": "12.5"})
    assert s.is_locked and s.locked_by_name == "Ada" and s.locked_for_minutes == 12.5
    assert FileLockStatus.from_dict({"isLocked": False, "lockedBy": "bob"}).locked_by_name == "bob"


def test_create_item_request_skips_none_and_sends_the_unreleased_marker():
    req = CreateItemRequest(name="X", design_id="d", weight="1.5", weight_unit="kg")
    d = req.to_dict()
    assert d == {"itemType": "Part", "name": "X", "revision": "-", "designId": "d", "weight": "1.5", "weightUnit": "kg"}
    assert "branchId" not in d


def test_create_change_order_request_sends_design_ids_never_design_id():
    d = CreateChangeOrderRequest(design_ids=["d-1", "d-2"], name="Fix bracket", change_type="ECO",
                                 reason_for_change="cracks").to_dict()
    assert d == {"designIds": ["d-1", "d-2"], "itemType": "ChangeOrder", "name": "Fix bracket", "revision": "A",
                 "changeType": "ECO", "reasonForChange": "cracks"}
    # designId is dropped server-side; sending one would only look like it worked.
    assert "designId" not in d and "branchId" not in d


def test_the_two_create_requests_disagree_on_revision_on_purpose():
    # An item is born unreleased so its first ECO release assigns "A" rather
    # than incrementing off a revision nothing published (issue #109). No merge
    # ever revises a change order, so that one really does start at "A".
    assert CreateItemRequest(name="X").to_dict()["revision"] == "-"
    assert CreateItemRequest(item_type="Assembly", name="X").to_dict()["revision"] == "-"
    assert CreateChangeOrderRequest(design_ids=["d"], name="E").to_dict()["revision"] == "A"
    # An explicit revision still wins.
    assert CreateItemRequest(name="X", revision="C").to_dict()["revision"] == "C"


def test_is_working_revision_matches_the_server_predicate():
    for rev in (None, "", "-", "DRAFT", "-a1b2c3d4"):
        assert is_working_revision(rev)
    for rev in ("A", "B", "AA", "1", "X1"):
        assert not is_working_revision(rev)


def test_job_terminal_and_error():
    assert JobStatus.from_dict({"id": "j", "status": "completed"}).is_terminal
    assert not JobStatus.from_dict({"id": "j", "status": "processing"}).is_terminal
    e = CascadiaApiError(423, "RESOURCE_LOCKED", "locked")
    assert e.is_locked and not e.is_auth_failure and str(e) == "locked"


def test_dec_str_formats_without_exponent():
    assert dec_str(Decimal("1.250")) == "1.250"
    assert dec_str(Decimal("2")) == "2"
    assert dec_str(Decimal("1E+1")) == "10"
    assert VaultFile.from_dict({"id": "f", "fileSize": "1024"}).file_size == 1024
