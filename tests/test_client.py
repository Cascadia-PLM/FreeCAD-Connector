"""Client plumbing against an in-process http.server stub: envelope, errors,
bootstrap cookies, strict multipart, per-endpoint branch addressing, download."""
from __future__ import annotations

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from cascadia_plm.plm.client import CascadiaApiClient, UploadSpec
from cascadia_plm.plm.models import CascadiaApiError, CreateChangeOrderRequest, CreateItemRequest


class Stub(BaseHTTPRequestHandler):
    requests = []  # (method, path, headers, body)
    routes = {}

    def log_message(self, *a):  # silence
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        Stub.requests.append((self.command, self.path, dict(self.headers), body))
        for (method, pattern), handler in Stub.routes.items():
            if method == self.command and re.fullmatch(pattern, self.path):
                status, payload, extra_headers = handler(self, body)
                self.send_response(status)
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                if isinstance(payload, (bytes, bytearray)):
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    data = json.dumps(payload).encode() if payload is not None else b""
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(data)
                return
        self.send_response(404)
        self.end_headers()
        self.wfile.write(json.dumps({"error": {"code": "NOT_FOUND", "message": f"no route {self.path}"}}).encode())

    do_GET = do_POST = do_PUT = do_DELETE = _handle


@pytest.fixture
def server():
    Stub.requests = []
    Stub.routes = {}
    httpd = HTTPServer(("127.0.0.1", 0), Stub)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    yield base
    httpd.shutdown()


def route(method, pattern):
    def deco(fn):
        Stub.routes[(method, pattern)] = fn
        return fn
    return deco


def test_bearer_header_and_envelope_unwrap(server):
    @route("GET", r"/api/v1/items/abc")
    def _get(h, body):
        assert h.headers["Authorization"] == "Bearer csc_key"
        return 200, {"data": {"item": {"id": "abc", "itemNumber": "PN-1", "name": "n"}}}, None

    api = CascadiaApiClient(server)
    api.set_api_key("csc_key")
    item = api.get_item("abc")
    assert item.item_number == "PN-1"


def test_error_envelope_maps_code_message_and_field_errors(server):
    @route("POST", r"/api/v1/items")
    def _post(h, body):
        return 400, {"error": {"code": "VALIDATION_ERROR", "message": "bad", "requestId": "r1",
                               "fieldErrors": [{"field": "name", "message": "required"}]}}, None

    api = CascadiaApiClient(server)
    with pytest.raises(CascadiaApiError) as ei:
        api.create_item(CreateItemRequest(name=""))
    e = ei.value
    assert e.status == 400 and e.code == "VALIDATION_ERROR" and e.message == "bad" and e.request_id == "r1"
    assert e.field_errors[0].field == "name"


def test_string_error_and_401_without_body(server):
    @route("POST", r"/api/v1/items/x/checkout")
    def _co(h, body):
        return 400, {"error": "Branch is locked"}, None

    @route("GET", r"/api/v1/auth/permissions")
    def _perm(h, body):
        return 401, None, None

    api = CascadiaApiClient(server)
    with pytest.raises(CascadiaApiError) as ei:
        api.checkout_item("x", "b")
    assert ei.value.code == "ERROR" and ei.value.message == "Branch is locked"
    with pytest.raises(CascadiaApiError) as ei2:
        api.get_permissions()
    assert ei2.value.is_auth_failure and ei2.value.code == "AUTH_REQUIRED"


def test_unreachable_maps_to_unreachable():
    api = CascadiaApiClient("http://127.0.0.1:9")  # discard port, nothing listens
    with pytest.raises(CascadiaApiError) as ei:
        api.get_health()
    assert ei.value.code == "UNREACHABLE"


def test_bootstrap_uses_cookie_jar_then_mints_and_logs_out(server):
    @route("POST", r"/api/v1/auth/login")
    def _login(h, body):
        b = json.loads(body)
        assert b == {"username": "a@b", "password": "pw"}  # field is `username` but carries the email
        return 200, {"data": {"success": True, "user": {"id": "u1", "email": "a@b"}}}, {"Set-Cookie": "sid=xyz; Path=/"}

    @route("POST", r"/api/v1/auth/api-keys")
    def _mint(h, body):
        assert "sid=xyz" in h.headers.get("Cookie", "")
        assert json.loads(body)["name"].startswith("FreeCAD")
        return 201, {"data": {"id": "k1", "name": "FreeCAD", "key": "csc_" + "0" * 40}}, None

    @route("POST", r"/api/v1/auth/logout")
    def _logout(h, body):
        return 200, {"data": {}}, None

    @route("GET", r"/api/v1/auth/permissions")
    def _perm(h, body):
        # Steady state must NOT send the bootstrap cookie
        assert "Cookie" not in h.headers
        assert h.headers["Authorization"] == "Bearer csc_" + "0" * 40
        return 200, {"data": {"user": {"id": "u1", "email": "a@b"}}}, None

    api = CascadiaApiClient(server)
    key, key_id, user = api.login_and_mint_key("a@b", "pw", "FreeCAD harness")
    assert key_id == "k1" and user.email == "a@b"
    api.set_api_key(key)
    assert api.get_permissions().user.email == "a@b"
    assert [r[1] for r in Stub.requests] == ["/api/v1/auth/login", "/api/v1/auth/api-keys", "/api/v1/auth/logout",
                                             "/api/v1/auth/permissions"]


def test_multipart_upload_is_undici_strict(server, tmp_path):
    f = tmp_path / "part.FCStd"
    f.write_bytes(b"PK\x03\x04hello")
    png = tmp_path / "thumb.png"
    png.write_bytes(b"\x89PNG")

    @route("POST", r"/api/v1/items/i1/files/upload")
    def _up(h, body):
        ct = h.headers["Content-Type"]
        m = re.fullmatch(r"multipart/form-data; boundary=([^\s\";]+)", ct)
        assert m, ct  # boundary UNQUOTED
        boundary = m.group(1).encode()
        assert body.count(b"--" + boundary) >= 5
        assert b'Content-Disposition: form-data; name="branchId"' in body
        assert b'Content-Disposition: form-data; name="file0"; filename="part.FCStd"' in body  # QUOTED
        assert b'name="file0_description"' in body and b"Native FreeCAD file" in body
        assert b'name="file1_isThumbnail"' in body and b"\r\n\r\ntrue\r\n" in body
        assert b"PK\x03\x04hello" in body
        assert body.endswith(b"--" + boundary + b"--\r\n")
        return 201, {"data": {"files": [{"id": "f-new", "fileName": "part.FCStd", "fileVersion": 1}]}}, None

    api = CascadiaApiClient(server)
    resp = api.upload_files("i1", "branch-1", [UploadSpec(str(f), "Native FreeCAD file"), UploadSpec(str(png), is_thumbnail=True)])
    assert resp.files[0].id == "f-new"


def test_file_checkin_with_bytes_and_unlock_without(server, tmp_path):
    f = tmp_path / "p.FCStd"
    f.write_bytes(b"data")

    @route("POST", r"/api/v1/files/f1/checkin")
    def _ci(h, body):
        if body not in (b"", b"{}"):  # multipart -> new version
            assert b'name="file"; filename="p.FCStd"' in body and b'name="description"' in body
            return 200, {"data": {"newVersion": {"id": "f2", "fileVersion": 2, "fileHash": "h2"}}}, None
        return 200, {"data": {"unlocked": True}}, None

    api = CascadiaApiClient(server)
    r = api.file_checkin("f1", str(f), "msg")
    assert r.effective_new_version.id == "f2"
    api.file_unlock("f1")
    assert Stub.requests[-1][3] == b"{}"  # empty JSON post (no file part) -> unlock only, like the SW client


def test_update_item_puts_branch_in_query_and_commit_in_body(server):
    @route("PUT", r"/api/v1/items/wc1\?branchId=b9")
    def _put(h, body):
        b = json.loads(body)
        assert b == {"name": "New", "commitMessage": "why"}
        return 200, {"data": {"item": {"id": "wc1-new", "itemNumber": "PN-9", "name": "New"}}}, None

    api = CascadiaApiClient(server)
    item = api.update_item("wc1", "b9", {"name": "New"}, "why")
    assert item.id == "wc1-new"


def test_search_scopes_by_design_ids_and_list_fallback(server):
    @route("GET", r"/api/v1/items/search\?.*")
    def _search(h, body):
        assert "designIds=d1%2Cd2" in h.path and "q=brack" in h.path and "types=Part%2CDocument" in h.path
        return 200, {"data": {"results": [{"id": "i", "itemNumber": "PN-2", "designCode": "TDJ"}]}}, None

    api = CascadiaApiClient(server)
    items = api.search_items("brack", types="Part,Document", design_ids=["d1", "d2"])
    assert items[0].design_code == "TDJ"


def test_item_files_addressing_and_207_batch(server):
    @route("GET", r"/api/v1/items/i1/files\?branchId=b1&mainBranchId=m1")
    def _files(h, body):
        return 200, {"data": {"files": [{"id": "f", "fileName": "x.FCStd", "isLatestVersion": True}], "count": 1}}, None

    @route("POST", r"/api/v1/items/batch-checkout")
    def _batch(h, body):
        return 207, {"data": {"checkedOut": [{"itemId": "a"}], "errors": [{"itemId": "b", "error": "locked"}]}}, None

    api = CascadiaApiClient(server)
    assert api.get_item_files("i1", "b1", "m1").files[0].id == "f"
    r = api.batch_checkout(["a", "b"], "b1")
    assert len(r.checked_out) == 1 and r.errors[0].error == "locked"


def test_download_is_atomic_and_replaces_readonly(server, tmp_path):
    @route("GET", r"/api/v1/files/f1/download")
    def _dl(h, body):
        return 200, b"NEWBYTES" * 1000, None

    target = tmp_path / "sub" / "part.FCStd"
    api = CascadiaApiClient(server)
    api.download_file("f1", str(target))
    assert target.read_bytes() == b"NEWBYTES" * 1000
    assert not (tmp_path / "sub" / "part.FCStd.cascadia-download").exists()
    os.chmod(target, 0o444)
    api.download_file("f1", str(target))  # overwrite a read-only local file
    assert target.read_bytes() == b"NEWBYTES" * 1000


def test_eco_checkout_and_primary_model(server):
    @route("POST", r"/api/v1/change-orders/eco1/checkout")
    def _eco(h, body):
        assert json.loads(body) == {"itemId": "row1"}
        return 200, {"data": {"branchItem": {"id": "bi", "branchId": "b-eco", "itemMasterId": "m", "currentItemId": "wc"},
                              "branch": {"id": "b-eco", "name": "eco/ECO-1", "branchType": "eco"}}}, None

    @route("PUT", r"/api/v1/items/wc/files/primary")
    def _primary(h, body):
        assert json.loads(body) == {"fileId": "f9"}
        return 200, {"data": {"ok": True}}, None

    api = CascadiaApiClient(server)
    co = api.eco_checkout("eco1", "row1")
    assert co.branch_item.current_item_id == "wc" and co.branch.id == "b-eco"
    api.set_item_primary_model("wc", "f9")


def test_create_change_order_posts_to_change_orders_and_unwraps_change_order(server):
    @route("POST", r"/api/v1/change-orders")
    def _create(h, body):
        assert json.loads(body) == {"designIds": ["d-1"], "itemType": "ChangeOrder", "name": "Fix bracket",
                                    "revision": "A", "changeType": "ECO", "reasonForChange": "cracks"}
        return 201, {"data": {"changeOrder": {"id": "eco-1", "itemNumber": "ECO-000302", "name": "Fix bracket",
                                              "itemType": "ChangeOrder", "state": "Draft", "changeType": "ECO"}}}, None

    api = CascadiaApiClient(server)
    eco = api.create_change_order(CreateChangeOrderRequest(design_ids=["d-1"], name="Fix bracket",
                                                           change_type="ECO", reason_for_change="cracks"))
    assert eco.id == "eco-1" and eco.item_number == "ECO-000302" and eco.change_type == "ECO"
    assert Stub.requests[-1][1] == "/api/v1/change-orders"


def test_change_order_never_goes_through_the_items_route(server):
    """POST /items answers 400 for itemType ChangeOrder - don't spend the round-trip."""
    api = CascadiaApiClient(server)
    with pytest.raises(CascadiaApiError) as ei:
        api.create_item(CreateItemRequest(item_type="ChangeOrder", name="Fix bracket"))
    assert ei.value.status == 400 and "create_change_order" in ei.value.message
    assert not Stub.requests
    with pytest.raises(CascadiaApiError) as ei2:
        api.create_change_order(CreateChangeOrderRequest(name="No designs"))
    assert ei2.value.status == 400 and not Stub.requests


def test_step_upload_names_its_source_file(server, tmp_path):
    Stub.routes[("POST", r"/api/v1/items/i/files/upload")] = lambda h, b: (201, {"data": {"files": []}}, None)
    f = tmp_path / "a.step"
    f.write_bytes(b"ISO")
    api = CascadiaApiClient(server)
    api.upload_files("i", None, [UploadSpec(str(f), derivative_source_file_id="native-1"), UploadSpec(str(f))])
    body = Stub.requests[-1][3]
    assert b'name="file0_derivativeSourceFileId"' in body and b"native-1" in body
    assert b"file1_derivativeSourceFileId" not in body


def test_step_version_names_its_source_file(server, tmp_path):
    Stub.routes[("POST", r"/api/v1/files/s/checkin")] = lambda h, b: (200, {"data": {"newVersion": {"id": "s2"}}}, None)
    f = tmp_path / "a.step"
    f.write_bytes(b"ISO")
    api = CascadiaApiClient(server)
    done = api.file_checkin("s", str(f), derivative_source_file_id="native-1")
    body = Stub.requests[-1][3]
    assert b'name="derivativeSourceFileId"' in body and b"native-1" in body
    assert done.effective_new_version.id == "s2"
    api.file_checkin("s", str(f))
    assert b"derivativeSourceFileId" not in Stub.requests[-1][3]


def test_bom_line_and_structure_routes(server):
    Stub.routes[("GET", r"/api/v1/items/a/relationships\?type=BOM")] = lambda h, b: (200, {"data": {"relationships": [
        {"id": "r", "targetId": "old-row", "quantity": "2.000", "findNumber": 3,
         "targetItem": {"id": "new-row", "masterId": "m", "itemNumber": "PN-1"}}]}}, None)
    for method, path in (("PUT", r"/api/v1/relationships/r"), ("DELETE", r"/api/v1/relationships/r"),
                         ("PUT", r"/api/v1/files/f/structure")):
        Stub.routes[(method, path)] = lambda h, b: (200, {"data": {}}, None)
    api = CascadiaApiClient(server)
    line, = api.get_bom_lines("a")
    assert (line.target_id, line.target_master_id, line.quantity, line.find_number) == ("old-row", "m", 2, 3)
    api.update_relationship("r", {"quantity": "5"})
    assert json.loads(Stub.requests[-1][3]) == {"quantity": "5"}
    api.delete_relationship("r")
    api.put_file_structure("f", {"schemaVersion": 2})
    assert json.loads(Stub.requests[-1][3]) == {"schemaVersion": 2}  # the contract has no envelope
