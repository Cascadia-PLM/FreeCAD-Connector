"""Synchronous HTTP client for the Cascadia PLM /api/v1 surface (port of CascadiaApiClient.cs).

Auth is a Bearer API key on every request (no cookies, no CSRF). The one
exception is the sign-in bootstrap, which uses a short-lived cookie-jar opener
to log in, mint an API key, and log out.

Branch addressing is per-endpoint (name vs UUID, query vs body) and is
hard-coded per method here - check each method's comment before "fixing" a
param spelling (plan section 2.6).

Blocking; call from worker threads (never the FreeCAD GUI thread for anything
that can take a while).
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import multipart
from .cancellation import NONE, CancellationToken
from .logger import Logger, NullLogger
from .models import (
    ApiErrorBody,
    ApiKeyCreated,
    AtContextResponse,
    BatchCheckoutResponse,
    BatchRelationshipResponse,
    BomLine,
    Branch,
    ByFilenameResponse,
    CascadiaApiError,
    CascadiaItem,
    CheckoutResponse,
    ConvertResponse,
    CreateChangeOrderRequest,
    CreateItemRequest,
    Design,
    DesignStatusResponse,
    EditContext,
    FileCheckinResponse,
    FileLockStatus,
    FilesResponse,
    HealthResponse,
    ItemsResponse,
    JobStatus,
    LoginResponse,
    PermissionsResponse,
    ProgramInfo,
    RelationshipCreate,
    UserInfo,
    VaultFile,
    WhereUsedResponse,
    Workspace,
)

DEFAULT_TIMEOUT = 100      # seconds, like the .NET client's per-call CTS
TRANSFER_TIMEOUT = 30 * 60  # uploads / downloads


@dataclass
class UploadSpec:
    file_path: str
    description: Optional[str] = None
    is_thumbnail: bool = False
    # The vault file (of the same item) this one was exported from, e.g. the
    # .FCStd behind a STEP. The server stores its id + version on the new file.
    derivative_source_file_id: Optional[str] = None


def _q(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


class CascadiaApiClient:
    def __init__(self, base_url: str, logger: Optional[Logger] = None) -> None:
        self._logger = logger or NullLogger()
        self._base_url = base_url.rstrip("/")
        self._api_key: Optional[str] = None
        # No cookies on the steady-state opener: API-key auth only, so a stale
        # session cookie can never shadow the Bearer header.
        self._opener = urllib.request.build_opener(_NoCookieHandler())

    # ------------------------------------------------------------------
    # Connection state
    # ------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def has_api_key(self) -> bool:
        return bool(self._api_key)

    def set_server(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    def set_api_key(self, api_key: str) -> None:
        self._api_key = api_key

    def clear_api_key(self) -> None:
        self._api_key = None

    # ------------------------------------------------------------------
    # Bootstrap (session cookie -> API key)
    # ------------------------------------------------------------------

    def login_and_mint_key(self, email: str, password: str, key_name: str,
                           ct: CancellationToken = NONE) -> Tuple[str, str, Optional[UserInfo]]:
        """Login with email/password, mint a named API key, log the session out.

        Returns (api_key, key_id, user).
        """
        jar = http.cookiejar.CookieJar()
        bootstrap = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        # 1. Login - the JSON field is `username` but carries the email.
        login_data = self._send_raw(bootstrap, "POST", f"{self._base_url}/api/v1/auth/login",
                                    {"username": email, "password": password}, ct)
        login = LoginResponse.from_dict(login_data) or LoginResponse()

        # 2. Mint the key.
        key_data = self._send_raw(bootstrap, "POST", f"{self._base_url}/api/v1/auth/api-keys",
                                  {"name": key_name}, ct)
        key = ApiKeyCreated.from_dict(key_data)
        if key is None or not key.key:
            raise CascadiaApiError(200, "EMPTY_RESPONSE", "API key creation returned no key")

        # 3. Kill the session (login rotates sessions anyway; be tidy).
        try:
            self._send_raw(bootstrap, "POST", f"{self._base_url}/api/v1/auth/logout", {}, ct)
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"Bootstrap logout failed (non-fatal): {ex}")

        return key.key, key.id, login.user

    # ------------------------------------------------------------------
    # Auth (steady state)
    # ------------------------------------------------------------------

    def get_permissions(self, ct: CancellationToken = NONE) -> PermissionsResponse:
        """Validates the stored key and returns the caller's effective permissions."""
        return PermissionsResponse.from_dict(self._get("/api/v1/auth/permissions", ct)) or PermissionsResponse()

    def revoke_api_key(self, key_id: str, ct: CancellationToken = NONE) -> None:
        self._send("DELETE", f"/api/v1/auth/api-keys/{_q(key_id)}", None, ct)

    def get_health(self, ct: CancellationToken = NONE) -> HealthResponse:
        return HealthResponse.from_dict(self._get("/api/v1/health", ct)) or HealthResponse()

    # ------------------------------------------------------------------
    # Programs / designs / branches / context
    # ------------------------------------------------------------------

    def get_programs(self, ct: CancellationToken = NONE) -> List[ProgramInfo]:
        return self._extract_list(self._get("/api/v1/programs", ct), ProgramInfo, "programs")

    def get_designs(self, ct: CancellationToken = NONE) -> List[Design]:
        return self._extract_list(self._get("/api/v1/designs", ct), Design, "designs")

    def get_branches(self, design_id: str, ct: CancellationToken = NONE) -> List[Branch]:
        return self._extract_list(self._get(f"/api/v1/designs/{_q(design_id)}/branches", ct), Branch, "branches")

    def get_design_status(self, design_id: str, ct: CancellationToken = NONE) -> DesignStatusResponse:
        return DesignStatusResponse.from_dict(self._get(f"/api/v1/designs/{_q(design_id)}/status", ct)) \
            or DesignStatusResponse()

    def get_change_orders(self, design_id: str, ct: CancellationToken = NONE) -> List[CascadiaItem]:
        return self._extract_list(self._get(f"/api/v1/change-orders?designId={_q(design_id)}", ct),
                                  CascadiaItem, "changeOrders", "items")

    def get_editable_change_orders(self, design_id: str, ct: CancellationToken = NONE) -> List[CascadiaItem]:
        """ECOs still accepting new scope (separate endpoint, not a filter)."""
        return self._extract_list(self._get(f"/api/v1/change-orders/editable?designId={_q(design_id)}", ct),
                                  CascadiaItem, "changeOrders", "items")

    def create_change_order(self, request: CreateChangeOrderRequest,
                            ct: CancellationToken = NONE) -> CascadiaItem:
        """Create a change order. This endpoint - never POST /api/v1/items,
        which refuses itemType "ChangeOrder" (see CreateChangeOrderRequest for
        why designIds is the whole point of the route).

        Returns the ECO under "changeOrder", not "item". The designs are linked
        and their ECO branches created before this returns, and the approval
        workflow auto-starts when changeType is one of the known ones - a
        workflow that fails to start is logged server-side and does NOT undo
        the change order.
        """
        if not request.design_ids:
            raise CascadiaApiError(400, "VALIDATION_FAILED",
                                   "A change order must be created against at least one design")
        data = self._post("/api/v1/change-orders", request.to_dict(), ct)
        item = self._item_from(data, "changeOrder", "item")
        if item is None:
            raise CascadiaApiError(200, "EMPTY_RESPONSE", "Create change order returned no item")
        return item

    def get_workspaces(self, ct: CancellationToken = NONE) -> List[Workspace]:
        return self._extract_list(self._get("/api/v1/workspaces", ct), Workspace, "workspaces")

    def create_workspace(self, design_id: str, workspace_name: str, ct: CancellationToken = NONE) -> Workspace:
        data = self._post("/api/v1/workspaces", {"designId": design_id, "workspaceName": workspace_name}, ct)
        return Workspace.from_dict(data) or Workspace()

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------

    def get_item(self, item_id: str, ct: CancellationToken = NONE) -> CascadiaItem:
        data = self._get(f"/api/v1/items/{_q(item_id)}", ct)
        item = CascadiaItem.from_dict(data.get("item") if isinstance(data, dict) else None)
        if item is None:
            raise CascadiaApiError(200, "EMPTY_RESPONSE", "Item payload missing")
        return item

    def get_item_at_context(self, item_id: str, branch_id: Optional[str] = None, released: bool = False,
                            ct: CancellationToken = NONE) -> AtContextResponse:
        query = "released=true" if released else f"branchId={_q(branch_id or '')}"
        return AtContextResponse.from_dict(self._get(f"/api/v1/items/{_q(item_id)}/at-context?{query}", ct)) \
            or AtContextResponse()

    def get_edit_context(self, item_id: str, ct: CancellationToken = NONE) -> EditContext:
        data = self._get(f"/api/v1/items/{_q(item_id)}/edit-context", ct)
        ec = EditContext.from_dict(data.get("editContext") if isinstance(data, dict) else None)
        return ec or EditContext()

    def get_items_by_filename(self, filename: str, ct: CancellationToken = NONE) -> ByFilenameResponse:
        return ByFilenameResponse.from_dict(self._get(f"/api/v1/items/by-filename/{_q(filename)}", ct)) \
            or ByFilenameResponse()

    def search_items(self, query: str, types: Optional[str] = None, state: Optional[str] = None,
                     limit: int = 50, design_ids: Optional[Iterable[str]] = None,
                     ct: CancellationToken = NONE) -> List[CascadiaItem]:
        """Item-number/name search. `design_ids` scopes to specific designs
        (comma-separated server-side, wins over any designScope); None/empty
        searches everything the user can see. Results carry designCode/designName.
        """
        qs = f"/api/v1/items/search?q={_q(query)}&limit={int(limit)}"
        if types:
            qs += f"&types={_q(types)}"
        if state:
            qs += f"&state={_q(state)}"
        joined = ",".join(design_ids) if design_ids else ""
        if joined:
            qs += f"&designIds={_q(joined)}"
        return self._extract_list(self._get(qs, ct), CascadiaItem, "items", "results")

    def browse_items(self, item_type: str, design_ids: Optional[Iterable[str]] = None, limit: int = 100,
                     ct: CancellationToken = NONE) -> List[CascadiaItem]:
        """Browse items of one type across designs (no text filter).

        That path accepts a `query` param but the service filters on
        `globalSearch`, so `query` is silently IGNORED there - text search must
        go through search_items (the `q` path).
        """
        qs = f"/api/v1/items/search?itemType={_q(item_type)}&limit={int(limit)}"
        joined = ",".join(design_ids) if design_ids else ""
        if joined:
            qs += f"&designIds={_q(joined)}"
        return self._extract_list(self._get(qs, ct), CascadiaItem, "items", "results")

    def list_items(self, design_id: str, branch_name: Optional[str] = None, item_type: Optional[str] = None,
                   search: Optional[str] = None, limit: int = 100, offset: int = 0,
                   ct: CancellationToken = NONE) -> ItemsResponse:
        """List items in a design. `branch` is the branch NAME on this endpoint."""
        qs = f"/api/v1/items?designId={_q(design_id)}&limit={int(limit)}&offset={int(offset)}"
        if branch_name:
            qs += f"&branch={_q(branch_name)}"
        if item_type:
            qs += f"&itemType={_q(item_type)}"
        if search:
            qs += f"&search={_q(search)}"
        return ItemsResponse.from_dict(self._get(qs, ct)) or ItemsResponse()

    def create_item(self, request: CreateItemRequest, ct: CancellationToken = NONE) -> CascadiaItem:
        """Create an item. Include branch_id to create on a branch (no
        reservation is granted - check out afterwards if the user keeps
        editing).

        NOT for change orders: this route rejects itemType "ChangeOrder" with
        400 VALIDATION_FAILED and points at create_change_order. The guard
        below only says so one round-trip earlier.
        """
        if request.item_type == "ChangeOrder":
            raise CascadiaApiError(400, "VALIDATION_FAILED",
                                   "Change orders are created with create_change_order() "
                                   "(POST /api/v1/change-orders), which takes the designs they affect")
        data = self._post("/api/v1/items", request.to_dict(), ct)
        item = self._item_from(data)
        if item is None:
            raise CascadiaApiError(200, "EMPTY_RESPONSE", "Create item returned no item")
        return item

    def update_item(self, item_id: str, branch_id: Optional[str], changes: Dict[str, Any],
                    commit_message: Optional[str] = None, ct: CancellationToken = NONE) -> CascadiaItem:
        """Versioned update: branchId goes in the QUERY, changes + commitMessage
        in the body. Requires the caller's checkout on that branch. The
        returned item id is authoritative - the first save of a draft item
        repoints the working copy (plan section 2.5 invariant 2).
        """
        body = dict(changes)
        if commit_message:
            body["commitMessage"] = commit_message
        path = f"/api/v1/items/{_q(item_id)}" + (f"?branchId={_q(branch_id)}" if branch_id else "")
        data = self._send("PUT", path, body, ct)
        item = self._item_from(data)
        if item is None:
            raise CascadiaApiError(200, "EMPTY_RESPONSE", "Update returned no item")
        return item

    @staticmethod
    def _item_from(data: Any, *keys: str) -> Optional[CascadiaItem]:
        """Unwrap an item from its envelope key ("item", or "changeOrder" on
        the change-order routes), falling back to a bare item payload."""
        if not isinstance(data, dict):
            return None
        for key in keys or ("item",):
            if isinstance(data.get(key), dict):
                return CascadiaItem.from_dict(data[key])
        item = CascadiaItem.from_dict(data)
        return item if item and item.id else None

    # ------------------------------------------------------------------
    # Reservations (item checkout)
    # ------------------------------------------------------------------

    def checkout_item(self, item_id: str, branch_id: str, ct: CancellationToken = NONE) -> CheckoutResponse:
        data = self._post(f"/api/v1/items/{_q(item_id)}/checkout", {"branchId": branch_id}, ct)
        return CheckoutResponse.from_dict(data) or CheckoutResponse()

    def checkin_item(self, item_id: str, branch_id: str, ct: CancellationToken = NONE) -> None:
        self._post(f"/api/v1/items/{_q(item_id)}/checkin", {"branchId": branch_id}, ct)

    def cancel_item_checkout(self, item_id: str, branch_id: str, ct: CancellationToken = NONE) -> None:
        self._post(f"/api/v1/items/{_q(item_id)}/cancel-checkout", {"branchId": branch_id}, ct)

    def batch_checkout(self, item_ids: Iterable[str], branch_id: str,
                       ct: CancellationToken = NONE) -> BatchCheckoutResponse:
        data = self._post("/api/v1/items/batch-checkout", {"itemIds": list(item_ids), "branchId": branch_id}, ct)
        return BatchCheckoutResponse.from_dict(data) or BatchCheckoutResponse()

    def batch_checkin(self, item_ids: Iterable[str], branch_id: str,
                      ct: CancellationToken = NONE) -> BatchCheckoutResponse:
        data = self._post("/api/v1/items/batch-checkin", {"itemIds": list(item_ids), "branchId": branch_id}, ct)
        return BatchCheckoutResponse.from_dict(data) or BatchCheckoutResponse()

    def eco_checkout(self, change_order_id: str, item_id: str, ct: CancellationToken = NONE) -> CheckoutResponse:
        """The one-call ECO primitive: adds the item (a version row id) to the
        ECO's scope, lazily creates the eco/ branch, creates the working copy,
        and takes the reservation. Returns { branchItem, branch }.
        """
        data = self._post(f"/api/v1/change-orders/{_q(change_order_id)}/checkout", {"itemId": item_id}, ct)
        return CheckoutResponse.from_dict(data) or CheckoutResponse()

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------

    def get_item_files(self, item_id: str, branch_id: Optional[str], main_branch_id: Optional[str],
                       ct: CancellationToken = NONE) -> FilesResponse:
        """List an item's files. Both branch UUIDs are required for correct
        scoping - omitting them leaks other branches' in-flight files.
        """
        qs: List[str] = []
        if branch_id:
            qs.append(f"branchId={_q(branch_id)}")
        if main_branch_id:
            qs.append(f"mainBranchId={_q(main_branch_id)}")
        suffix = ("?" + "&".join(qs)) if qs else ""
        return FilesResponse.from_dict(self._get(f"/api/v1/items/{_q(item_id)}/files{suffix}", ct)) \
            or FilesResponse()

    def upload_files(self, item_id: str, branch_id: Optional[str], files: List[UploadSpec],
                     ct: CancellationToken = NONE) -> FilesResponse:
        """Multipart upload of one or more files to an item. branchId rides as a form field."""
        fields: List[multipart.MultipartField] = []
        if branch_id:
            fields.append(("branchId", branch_id))
        for i, spec in enumerate(files):
            key = f"file{i}"
            with open(spec.file_path, "rb") as f:
                content = f.read()
            fields.append((key, multipart.FileField(os.path.basename(spec.file_path), content,
                                                    multipart.mime_type_for(spec.file_path))))
            if spec.description:
                fields.append((f"{key}_description", spec.description))
            if spec.is_thumbnail:
                fields.append((f"{key}_isThumbnail", "true"))
            if spec.derivative_source_file_id:
                fields.append((f"{key}_derivativeSourceFileId", spec.derivative_source_file_id))
        body, content_type = multipart.build_multipart(fields)
        data = self._send("POST", f"/api/v1/items/{_q(item_id)}/files/upload", None, ct,
                          raw_body=body, content_type=content_type, timeout=TRANSFER_TIMEOUT)
        return FilesResponse.from_dict(data) or FilesResponse()

    def download_file(self, file_id: str, target_path: str, ct: CancellationToken = NONE) -> None:
        """Stream a file to disk. Downloads to a temp sibling then moves - never leaves a torn file."""
        url = f"{self._base_url}/api/v1/files/{_q(file_id)}/download"
        req = urllib.request.Request(url, method="GET", headers=self._headers())
        try:
            resp = self._opener.open(req, timeout=TRANSFER_TIMEOUT)
        except urllib.error.HTTPError as e:
            raise self._to_api_error(e.code, _read_body(e))
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as e:
            raise self._unreachable(e)

        target_dir = os.path.dirname(target_path)
        if target_dir:
            os.makedirs(target_dir, exist_ok=True)
        tmp = target_path + ".cascadia-download"
        try:
            with resp, open(tmp, "wb") as dst:
                while True:
                    ct.check()
                    chunk = resp.read(81920)
                    if not chunk:
                        break
                    dst.write(chunk)
            if os.path.exists(target_path):
                _clear_readonly(target_path)
                os.remove(target_path)
            os.replace(tmp, target_path)
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise

    def file_checkout(self, file_id: str, ct: CancellationToken = NONE) -> None:
        self._post(f"/api/v1/files/{_q(file_id)}/checkout", None, ct)

    def file_checkin(self, file_id: str, file_path: str, description: Optional[str] = None,
                     ct: CancellationToken = NONE,
                     derivative_source_file_id: Optional[str] = None) -> FileCheckinResponse:
        """Check in WITH bytes -> new version (new fileId!)."""
        with open(file_path, "rb") as f:
            content = f.read()
        fields: List[multipart.MultipartField] = [
            ("file", multipart.FileField(os.path.basename(file_path), content, multipart.mime_type_for(file_path))),
        ]
        if description:
            fields.append(("description", description))
        if derivative_source_file_id:
            fields.append(("derivativeSourceFileId", derivative_source_file_id))
        body, content_type = multipart.build_multipart(fields)
        data = self._send("POST", f"/api/v1/files/{_q(file_id)}/checkin", None, ct,
                          raw_body=body, content_type=content_type, timeout=TRANSFER_TIMEOUT)
        return FileCheckinResponse.from_dict(data) or FileCheckinResponse()

    def file_unlock(self, file_id: str, ct: CancellationToken = NONE) -> None:
        """Check in WITHOUT bytes -> unlock only."""
        self._post(f"/api/v1/files/{_q(file_id)}/checkin", None, ct)

    def batch_file_checkout(self, file_ids: Iterable[str], ct: CancellationToken = NONE) -> BatchCheckoutResponse:
        data = self._post("/api/v1/files/batch-checkout", {"fileIds": list(file_ids)}, ct)
        return BatchCheckoutResponse.from_dict(data) or BatchCheckoutResponse()

    def batch_file_checkin(self, file_ids: Iterable[str], ct: CancellationToken = NONE) -> BatchCheckoutResponse:
        """Unlock-only in bulk. Version-creating check-ins must go one at a time."""
        data = self._post("/api/v1/files/batch-checkin", {"fileIds": list(file_ids)}, ct)
        return BatchCheckoutResponse.from_dict(data) or BatchCheckoutResponse()

    def get_file_lock_status(self, file_id: str, ct: CancellationToken = NONE) -> FileLockStatus:
        """File lock status - the response is flat ({isLocked, ...}), unlike the item lock endpoint."""
        return FileLockStatus.from_dict(self._get(f"/api/v1/files/{_q(file_id)}/lock-status", ct)) \
            or FileLockStatus()

    def convert_file(self, file_id: str, mesh_quality: str = "standard",
                     ct: CancellationToken = NONE) -> ConvertResponse:
        """STEP/IGES only. Returns a job id to poll."""
        data = self._post(f"/api/v1/files/{_q(file_id)}/convert", {"meshQuality": mesh_quality}, ct)
        return ConvertResponse.from_dict(data) or ConvertResponse()

    def get_job(self, job_id: str, ct: CancellationToken = NONE) -> JobStatus:
        return JobStatus.from_dict(self._get(f"/api/v1/jobs/{_q(job_id)}", ct)) or JobStatus()

    def set_item_primary_model(self, item_id: str, file_id: str, ct: CancellationToken = NONE) -> None:
        """Designate an uploaded file as the item's primary CAD model. The
        server validates the file belongs to this item, so pass the same item
        id the file was uploaded against (the working-copy id on a branch).
        """
        self._send("PUT", f"/api/v1/items/{_q(item_id)}/files/primary", {"fileId": file_id}, ct)

    def set_item_thumbnail(self, item_id: str, file_id: str, ct: CancellationToken = NONE) -> None:
        self._send("PUT", f"/api/v1/items/{_q(item_id)}/files/thumbnail", {"fileId": file_id}, ct)

    def put_file_structure(self, file_id: str, snapshot: Dict[str, Any], ct: CancellationToken = NONE) -> None:
        """Store the CAD file's own structure on ONE native file version
        (replaces the whole snapshot; see plm/assembly.py for the contract).
        A check-in returns a new fileId that starts without one, so this goes
        to the id the check-in returned. 409 = that version was superseded.
        Servers before 0.7 have no such route (404).
        """
        self._send("PUT", f"/api/v1/files/{_q(file_id)}/structure", snapshot, ct)

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------

    def get_bom_lines(self, item_id: str, ct: CancellationToken = NONE) -> List[BomLine]:
        """The BOM lines OF ONE VERSION ROW - pass the working-copy id on a branch."""
        return self._extract_list(self._get(f"/api/v1/items/{_q(item_id)}/relationships?type=BOM", ct),
                                  BomLine, "relationships")

    def update_relationship(self, relationship_id: str, changes: Dict[str, Any],
                            ct: CancellationToken = NONE) -> None:
        """Only the keys sent change; an explicit null clears."""
        self._send("PUT", f"/api/v1/relationships/{_q(relationship_id)}", changes, ct)

    def delete_relationship(self, relationship_id: str, ct: CancellationToken = NONE) -> None:
        """Needs parts:delete (adding and editing lines need parts:update)."""
        self._send("DELETE", f"/api/v1/relationships/{_q(relationship_id)}", None, ct)

    def batch_create_relationships(self, relationships: List[RelationshipCreate], replace_existing: bool,
                                   ct: CancellationToken = NONE) -> BatchRelationshipResponse:
        """BOM push. With replaceExisting the server deletes-then-inserts per
        (sourceId, type) PER REQUEST - never split one parent's lines across
        requests (plan section 1.10).
        """
        body = {"relationships": [r.to_dict() for r in relationships], "replaceExisting": replace_existing}
        data = self._post("/api/v1/relationships/batch-create", body, ct)
        return BatchRelationshipResponse.from_dict(data) or BatchRelationshipResponse()

    def get_where_used(self, item_id: str, ct: CancellationToken = NONE) -> WhereUsedResponse:
        return WhereUsedResponse.from_dict(self._get(f"/api/v1/items/{_q(item_id)}/where-used", ct)) \
            or WhereUsedResponse()

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    def _headers(self, content_type: Optional[str] = None) -> Dict[str, str]:
        h = {"Accept": "application/json", "User-Agent": "Cascadia-FreeCAD/0.1"}
        if self._api_key:
            h["Authorization"] = f"Bearer {self._api_key}"
        if content_type:
            h["Content-Type"] = content_type
        return h

    def _get(self, path: str, ct: CancellationToken) -> Any:
        return self._send("GET", path, None, ct)

    def _post(self, path: str, body: Optional[Dict[str, Any]], ct: CancellationToken) -> Any:
        return self._send("POST", path, body if body is not None else {}, ct)

    def _send(self, method: str, path: str, json_body: Optional[Dict[str, Any]], ct: CancellationToken,
              raw_body: Optional[bytes] = None, content_type: Optional[str] = None,
              timeout: int = DEFAULT_TIMEOUT) -> Any:
        ct.check()
        url = self._base_url + path
        data: Optional[bytes] = None
        if raw_body is not None:
            data = raw_body
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            content_type = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=self._headers(content_type))
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise self._to_api_error(e.code, _read_body(e))
        except socket.timeout:
            raise CascadiaApiError(408, "TIMEOUT", f"Request timed out: {method} {path}")
        except (urllib.error.URLError, ssl.SSLError, OSError) as e:
            raise self._unreachable(e)
        return self._parse_envelope(status, text)

    def _send_raw(self, opener: Any, method: str, url: str, body: Dict[str, Any], ct: CancellationToken) -> Any:
        """Bootstrap-path variant that runs on a supplied (cookie-jar) opener."""
        ct.check()
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method=method,
                                     headers={"Accept": "application/json", "Content-Type": "application/json",
                                              "User-Agent": "Cascadia-FreeCAD/0.1"})
        try:
            with opener.open(req, timeout=60) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise self._to_api_error(e.code, _read_body(e))
        except socket.timeout:
            raise CascadiaApiError(408, "TIMEOUT", f"Request timed out: {method} {url}")
        except (urllib.error.URLError, ssl.SSLError, OSError) as e:
            raise self._unreachable(e)
        return self._parse_envelope(status, text)

    def _parse_envelope(self, status: int, text: str) -> Any:
        # Batch endpoints return 207 with a success-shaped envelope.
        if not (200 <= status < 300 or status == 207):
            raise self._to_api_error(status, text)
        if not text.strip():
            return None
        try:
            payload = json.loads(text)
        except ValueError as ex:
            self._logger.error(f"Failed to parse API response: {ex}\n{text[:500]}")
            raise CascadiaApiError(status, "PARSE_ERROR", "Unexpected response from Cascadia server")
        if isinstance(payload, dict) and ("data" in payload or "error" in payload):
            if payload.get("error") is not None and payload.get("data") is None:
                raise self._to_api_error(status, text)
            return payload.get("data")
        return payload

    def _to_api_error(self, status: int, body: str) -> CascadiaApiError:
        try:
            token = json.loads(body) if body and body.strip() else None
        except ValueError:
            token = None
        err = token.get("error") if isinstance(token, dict) else None
        if isinstance(err, dict):
            parsed = ApiErrorBody.from_dict(err)
            if parsed is not None:
                return CascadiaApiError(status, parsed.code or f"HTTP_{status}", parsed.message or f"HTTP {status}",
                                        parsed.request_id, parsed.field_errors)
        if isinstance(err, str):  # branch-items.ts style: { error: "message" }
            return CascadiaApiError(status, "ERROR", err)
        if status == 401:
            return CascadiaApiError(status, "AUTH_REQUIRED", "Authentication required")
        snippet = f": {body[:300]}" if body and body.strip() else ""
        return CascadiaApiError(status, f"HTTP_{status}", f"Cascadia request failed ({status}){snippet}")

    def _unreachable(self, ex: BaseException) -> CascadiaApiError:
        reason = getattr(ex, "reason", None) or ex
        return CascadiaApiError(503, "UNREACHABLE", f"Cannot reach Cascadia at {self._base_url}: {reason}")

    @staticmethod
    def _extract_list(data: Any, cls: Any, *candidate_keys: str) -> list:
        if isinstance(data, list):
            return [o for o in (cls.from_dict(x) for x in data) if o is not None]
        if not isinstance(data, dict):
            return []
        for key in candidate_keys:
            if isinstance(data.get(key), list):
                return [o for o in (cls.from_dict(x) for x in data[key]) if o is not None]
        # Some list endpoints return the array under a key we didn't anticipate
        # - fall back to the first array-valued property.
        for v in data.values():
            if isinstance(v, list):
                return [o for o in (cls.from_dict(x) for x in v) if o is not None]
        return []


class _NoCookieHandler(urllib.request.BaseHandler):
    """Marker handler; build_opener without HTTPCookieProcessor already ignores cookies."""


def _read_body(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read()
        return raw.decode("utf-8", "replace") if raw else ""
    except Exception:  # noqa: BLE001
        return ""


def _clear_readonly(path: str) -> None:
    try:
        import stat

        mode = os.stat(path).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass
