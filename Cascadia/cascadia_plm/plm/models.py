"""DTOs for the Cascadia /api/v1 camelCase JSON (port of API/Models/ApiModels.cs).

Every model keeps unknown keys in ``extra`` so server additions never break
the add-in. ``from_dict`` tolerates missing keys and wrong shapes (returns
``None`` for non-dict input).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Type, TypeVar

T = TypeVar("T")


def _str(d: dict, key: str, default: Optional[str] = None) -> Optional[str]:
    v = d.get(key)
    if v is None:
        return default
    return str(v)


def _bool(d: dict, key: str, default: Optional[bool] = None) -> Optional[bool]:
    v = d.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def _int(d: dict, key: str, default: Optional[int] = None) -> Optional[int]:
    v = d.get(key)
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _num(d: dict, key: str) -> Optional[Decimal]:
    v = d.get(key)
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _list(d: dict, key: str, cls: Type[T]) -> List[T]:
    raw = d.get(key)
    if not isinstance(raw, list):
        return []
    out: List[T] = []
    for x in raw:
        obj = cls.from_dict(x)  # type: ignore[attr-defined]
        if obj is not None:
            out.append(obj)
    return out


def _extra(d: dict, known: set) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in known}


def dec_str(value: Optional[Decimal]) -> Optional[str]:
    """Decimal -> invariant string (DECIMAL columns ride as strings through zod)."""
    if value is None:
        return None
    s = format(value.normalize(), "f") if value == value.to_integral() else format(value, "f")
    return s


# --------------------------------------------------------------------------
# Envelope / errors
# --------------------------------------------------------------------------


@dataclass
class FieldError:
    field: str = ""
    message: str = ""
    code: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["FieldError"]:
        if not isinstance(d, dict):
            return None
        return cls(field=_str(d, "field", "") or "", message=_str(d, "message", "") or "", code=_str(d, "code"))


@dataclass
class ApiErrorBody:
    code: str = ""
    message: str = ""
    request_id: Optional[str] = None
    field_errors: Optional[List[FieldError]] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ApiErrorBody"]:
        if not isinstance(d, dict):
            return None
        fe = _list(d, "fieldErrors", FieldError)
        return cls(code=_str(d, "code", "") or "", message=_str(d, "message", "") or "",
                   request_id=_str(d, "requestId"), field_errors=fe or None)


class CascadiaApiError(Exception):
    """Any non-success Cascadia API response. Carries the server's error envelope."""

    def __init__(self, status: int, code: str, message: str,
                 request_id: Optional[str] = None,
                 field_errors: Optional[List[FieldError]] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code or ""
        self.message = message
        self.request_id = request_id
        self.field_errors = field_errors

    @property
    def is_auth_failure(self) -> bool:
        return self.status == 401

    @property
    def is_not_found(self) -> bool:
        return self.status == 404

    @property
    def is_branch_protected(self) -> bool:
        return self.code == "BRANCH_PROTECTED"

    @property
    def is_locked(self) -> bool:
        return self.status == 423 or self.code == "RESOURCE_LOCKED"

    @property
    def is_signature_required(self) -> bool:
        return self.code == "SIGNATURE_REQUIRED"

    def __str__(self) -> str:
        return self.message


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------


@dataclass
class UserInfo:
    id: str = ""
    email: str = ""
    name: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["UserInfo"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", email=_str(d, "email", "") or "", name=_str(d, "name"),
                   extra=_extra(d, {"id", "email", "name"}))


@dataclass
class LoginResponse:
    success: bool = False
    user: Optional[UserInfo] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["LoginResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(success=bool(_bool(d, "success", False)), user=UserInfo.from_dict(d.get("user")))


@dataclass
class PermissionsResponse:
    user: Optional[UserInfo] = None
    roles: List[Any] = field(default_factory=list)
    permissions: Dict[str, List[str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["PermissionsResponse"]:
        if not isinstance(d, dict):
            return None
        perms = d.get("permissions")
        return cls(user=UserInfo.from_dict(d.get("user")),
                   roles=list(d.get("roles") or []),
                   permissions=dict(perms) if isinstance(perms, dict) else {})


@dataclass
class ApiKeyCreated:
    id: str = ""
    name: str = ""
    key_prefix: Optional[str] = None
    key: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ApiKeyCreated"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", name=_str(d, "name", "") or "",
                   key_prefix=_str(d, "keyPrefix"), key=_str(d, "key", "") or "")


# --------------------------------------------------------------------------
# Org / context
# --------------------------------------------------------------------------


@dataclass
class ProgramInfo:
    id: str = ""
    code: str = ""
    name: str = ""
    status: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ProgramInfo"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", code=_str(d, "code", "") or "",
                   name=_str(d, "name", "") or "", status=_str(d, "status"))


@dataclass
class Design:
    id: str = ""
    code: Optional[str] = None
    name: str = ""
    design_type: Optional[str] = None
    program_id: Optional[str] = None
    default_branch_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["Design"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", code=_str(d, "code"), name=_str(d, "name", "") or "",
                   design_type=_str(d, "designType"), program_id=_str(d, "programId"),
                   default_branch_id=_str(d, "defaultBranchId"),
                   extra=_extra(d, {"id", "code", "name", "designType", "programId", "defaultBranchId"}))


@dataclass
class Branch:
    id: str = ""
    name: str = ""
    branch_type: str = ""
    design_id: Optional[str] = None
    is_locked: bool = False
    is_archived: bool = False
    change_order_item_id: Optional[str] = None
    owner_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["Branch"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", name=_str(d, "name", "") or "",
                   branch_type=_str(d, "branchType", "") or "", design_id=_str(d, "designId"),
                   is_locked=bool(_bool(d, "isLocked", False)), is_archived=bool(_bool(d, "isArchived", False)),
                   change_order_item_id=_str(d, "changeOrderItemId"), owner_id=_str(d, "ownerId"),
                   extra=_extra(d, {"id", "name", "branchType", "designId", "isLocked", "isArchived",
                                    "changeOrderItemId", "ownerId"}))


@dataclass
class DesignProtection:
    phase: Optional[str] = None  # "pre-release" | "post-release"
    is_main_branch_protected: Optional[bool] = None
    has_released_items: Optional[bool] = None
    released_item_count: Optional[int] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["DesignProtection"]:
        if not isinstance(d, dict):
            return None
        return cls(phase=_str(d, "phase"), is_main_branch_protected=_bool(d, "isMainBranchProtected"),
                   has_released_items=_bool(d, "hasReleasedItems"),
                   released_item_count=_int(d, "releasedItemCount"))


@dataclass
class DesignBranchOptions:
    phase: Optional[str] = None
    can_edit_main_directly: Optional[bool] = None
    available_branch_types: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["DesignBranchOptions"]:
        if not isinstance(d, dict):
            return None
        abt = d.get("availableBranchTypes")
        return cls(phase=_str(d, "phase"), can_edit_main_directly=_bool(d, "canEditMainDirectly"),
                   available_branch_types=[str(x) for x in abt] if isinstance(abt, list) else [])


@dataclass
class DesignStatusResponse:
    """GET /designs/{id}/status -> {protection, branchOptions}.

    canEditMainDirectly lives under branchOptions (== !isMainBranchProtected);
    protection carries the released-item counts.
    """

    protection: Optional[DesignProtection] = None
    branch_options: Optional[DesignBranchOptions] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["DesignStatusResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(protection=DesignProtection.from_dict(d.get("protection")),
                   branch_options=DesignBranchOptions.from_dict(d.get("branchOptions")))

    @property
    def can_edit_main_directly(self) -> bool:
        if self.branch_options is not None and self.branch_options.can_edit_main_directly is not None:
            return self.branch_options.can_edit_main_directly
        if self.protection is not None and self.protection.is_main_branch_protected is True:
            return False
        return True

    @property
    def phase(self) -> Optional[str]:
        if self.branch_options is not None and self.branch_options.phase:
            return self.branch_options.phase
        return self.protection.phase if self.protection is not None else None


@dataclass
class Workspace:
    id: Optional[str] = None
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None
    branch_name: Optional[str] = None
    branch_id: Optional[str] = None
    design_id: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["Workspace"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id"), workspace_id=_str(d, "workspaceId"), workspace_name=_str(d, "workspaceName"),
                   branch_name=_str(d, "branchName"), branch_id=_str(d, "branchId"), design_id=_str(d, "designId"))

    @property
    def effective_id(self) -> Optional[str]:
        return self.id or self.workspace_id


# --------------------------------------------------------------------------
# Items
# --------------------------------------------------------------------------


# The revision a create sends for an item that has never been released.
# RevisionService.isWorkingRevision() reads "-" (like "DRAFT", "" and the
# branch placeholder "-<branchId8>") as *unreleased*, and getNextRevision()
# mints "A" from it, so the first ECO release publishes A. Sending "A" on the
# create instead made that first release publish B while the never-released
# siblings still read "A" (Cascadia-Proprietary#109). Every programmatic
# create in the app (design clone, materialize, usage, import) writes "-".
WORKING_REVISION = "-"


def is_working_revision(revision: Optional[str]) -> bool:
    """Mirror of the server's ``RevisionService.isWorkingRevision``."""
    return not revision or revision == "DRAFT" or revision.startswith("-")


@dataclass
class CascadiaItem:
    id: str = ""
    master_id: Optional[str] = None
    item_number: str = ""
    revision: Optional[str] = None
    item_type: str = ""
    name: str = ""
    state: Optional[str] = None
    design_id: Optional[str] = None
    commit_id: Optional[str] = None
    is_current: Optional[bool] = None
    locked_by: Optional[str] = None
    attributes: Dict[str, Any] = field(default_factory=dict)

    # Part extension fields (merged into the item payload by the two-table pattern)
    description: Optional[str] = None
    part_type: Optional[str] = None
    material: Optional[str] = None
    weight: Optional[Decimal] = None
    weight_unit: Optional[str] = None
    cost: Optional[Decimal] = None
    cost_currency: Optional[str] = None
    lead_time_days: Optional[int] = None

    # ChangeOrder extension fields
    change_type: Optional[str] = None

    # Search results are enriched with the owning design's labels.
    design_code: Optional[str] = None
    design_name: Optional[str] = None

    extra: Dict[str, Any] = field(default_factory=dict)

    _KNOWN = {"id", "masterId", "itemNumber", "revision", "itemType", "name", "state", "designId", "commitId",
              "isCurrent", "lockedBy", "attributes", "description", "partType", "material", "weight",
              "weightUnit", "cost", "costCurrency", "leadTimeDays", "changeType", "designCode", "designName"}

    @classmethod
    def from_dict(cls, d: Any) -> Optional["CascadiaItem"]:
        if not isinstance(d, dict):
            return None
        attrs = d.get("attributes")
        return cls(
            id=_str(d, "id", "") or "", master_id=_str(d, "masterId"), item_number=_str(d, "itemNumber", "") or "",
            revision=_str(d, "revision"), item_type=_str(d, "itemType", "") or "", name=_str(d, "name", "") or "",
            state=_str(d, "state"), design_id=_str(d, "designId"), commit_id=_str(d, "commitId"),
            is_current=_bool(d, "isCurrent"), locked_by=_str(d, "lockedBy"),
            attributes=dict(attrs) if isinstance(attrs, dict) else {},
            description=_str(d, "description"), part_type=_str(d, "partType"), material=_str(d, "material"),
            weight=_num(d, "weight"), weight_unit=_str(d, "weightUnit"), cost=_num(d, "cost"),
            cost_currency=_str(d, "costCurrency"), lead_time_days=_int(d, "leadTimeDays"),
            change_type=_str(d, "changeType"), design_code=_str(d, "designCode"), design_name=_str(d, "designName"),
            extra=_extra(d, cls._KNOWN),
        )

    @property
    def has_working_revision(self) -> bool:
        """Working revisions ("-", "-xxxxxxxx", "DRAFT", empty) are placeholders, never shown raw."""
        return is_working_revision(self.revision)

    def display_revision(self, eco_number: Optional[str] = None) -> str:
        if self.has_working_revision:
            return f"(in work on {eco_number})" if eco_number else "(in work)"
        return self.revision or ""


@dataclass
class ItemsResponse:
    items: List[CascadiaItem] = field(default_factory=list)
    total: Optional[int] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ItemsResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(items=_list(d, "items", CascadiaItem), total=_int(d, "total"))


@dataclass
class AtContextResponse:
    """GET /items/{id}/at-context -> { item, existsAtContext, resolvedItemId }."""

    item: Optional[CascadiaItem] = None
    exists_at_context: Optional[bool] = None
    resolved_item_id: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["AtContextResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(item=CascadiaItem.from_dict(d.get("item")), exists_at_context=_bool(d, "existsAtContext"),
                   resolved_item_id=_str(d, "resolvedItemId"))


@dataclass
class EditContext:
    """GET /items/{id}/edit-context -> drives Check Out routing."""

    lock_branch_id: Optional[str] = None
    branch_type: Optional[str] = None
    is_branch_locked: bool = False
    is_main_protected: bool = False
    checked_out_by: Optional[str] = None
    state: Optional[str] = None
    design_id: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["EditContext"]:
        if not isinstance(d, dict):
            return None
        return cls(lock_branch_id=_str(d, "lockBranchId"), branch_type=_str(d, "branchType"),
                   is_branch_locked=bool(_bool(d, "isBranchLocked", False)),
                   is_main_protected=bool(_bool(d, "isMainProtected", False)),
                   checked_out_by=_str(d, "checkedOutBy"), state=_str(d, "state"), design_id=_str(d, "designId"),
                   extra=_extra(d, {"lockBranchId", "branchType", "isBranchLocked", "isMainProtected",
                                    "checkedOutBy", "state", "designId"}))


@dataclass
class BranchItem:
    id: str = ""
    branch_id: str = ""
    item_master_id: str = ""
    current_item_id: Optional[str] = None
    base_item_id: Optional[str] = None
    change_type: Optional[str] = None
    checked_out_by: Optional[str] = None
    checked_out_at: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BranchItem"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", branch_id=_str(d, "branchId", "") or "",
                   item_master_id=_str(d, "itemMasterId", "") or "", current_item_id=_str(d, "currentItemId"),
                   base_item_id=_str(d, "baseItemId"), change_type=_str(d, "changeType"),
                   checked_out_by=_str(d, "checkedOutBy"), checked_out_at=_str(d, "checkedOutAt"))


@dataclass
class CheckoutResponse:
    branch_item: Optional[BranchItem] = None
    branch: Optional[Branch] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["CheckoutResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(branch_item=BranchItem.from_dict(d.get("branchItem")), branch=Branch.from_dict(d.get("branch")))


@dataclass
class BatchCheckoutRow:
    item_id: Optional[str] = None
    master_id: Optional[str] = None
    branch_item_id: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BatchCheckoutRow"]:
        if not isinstance(d, dict):
            return None
        return cls(item_id=_str(d, "itemId"), master_id=_str(d, "masterId"), branch_item_id=_str(d, "branchItemId"))


@dataclass
class BatchErrorRow:
    item_id: Optional[str] = None
    file_id: Optional[str] = None
    error: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BatchErrorRow"]:
        if not isinstance(d, dict):
            return None
        return cls(item_id=_str(d, "itemId"), file_id=_str(d, "fileId"), error=_str(d, "error"))


@dataclass
class BatchCheckoutResponse:
    checked_out: List[BatchCheckoutRow] = field(default_factory=list)
    checked_in: List[BatchCheckoutRow] = field(default_factory=list)
    errors: List[BatchErrorRow] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BatchCheckoutResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(checked_out=_list(d, "checkedOut", BatchCheckoutRow),
                   checked_in=_list(d, "checkedIn", BatchCheckoutRow),
                   errors=_list(d, "errors", BatchErrorRow))


@dataclass
class MatchingFile:
    file_id: str = ""
    file_name: Optional[str] = None
    original_file_name: Optional[str] = None
    item_id: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["MatchingFile"]:
        if not isinstance(d, dict):
            return None
        return cls(file_id=_str(d, "fileId", "") or "", file_name=_str(d, "fileName"),
                   original_file_name=_str(d, "originalFileName"), item_id=_str(d, "itemId"))


@dataclass
class ByFilenameResponse:
    """GET /items/by-filename/{filename}."""

    items: List[CascadiaItem] = field(default_factory=list)
    exact_match: Optional[CascadiaItem] = None
    total_matches: int = 0
    matching_files: List[MatchingFile] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ByFilenameResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(items=_list(d, "items", CascadiaItem), exact_match=CascadiaItem.from_dict(d.get("exactMatch")),
                   total_matches=_int(d, "totalMatches", 0) or 0,
                   matching_files=_list(d, "matchingFiles", MatchingFile))


@dataclass
class WhereUsedResponse:
    item_id: Optional[str] = None
    where_used: List[Any] = field(default_factory=list)
    total_usages: int = 0

    @classmethod
    def from_dict(cls, d: Any) -> Optional["WhereUsedResponse"]:
        if not isinstance(d, dict):
            return None
        wu = d.get("whereUsed")
        return cls(item_id=_str(d, "itemId"), where_used=list(wu) if isinstance(wu, list) else [],
                   total_usages=_int(d, "totalUsages", 0) or 0)


@dataclass
class CreateItemRequest:
    item_type: str = "Part"
    name: str = ""
    # Required by every create schema (z.string().min(1)), so the client cannot
    # leave it to the server - and an item is born unreleased. See
    # WORKING_REVISION; CreateChangeOrderRequest is the one that sends "A".
    revision: str = WORKING_REVISION
    item_number: Optional[str] = None
    design_id: Optional[str] = None
    branch_id: Optional[str] = None
    commit_message: Optional[str] = None
    description: Optional[str] = None
    part_type: Optional[str] = None
    material: Optional[str] = None
    # weight/cost are DECIMAL columns - the zod schemas take them as STRINGS.
    weight: Optional[str] = None
    weight_unit: Optional[str] = None
    cost: Optional[str] = None
    cost_currency: Optional[str] = None
    attributes: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        pairs = [
            ("itemType", self.item_type), ("name", self.name), ("revision", self.revision),
            ("itemNumber", self.item_number), ("designId", self.design_id), ("branchId", self.branch_id),
            ("commitMessage", self.commit_message), ("description", self.description),
            ("partType", self.part_type), ("material", self.material), ("weight", self.weight),
            ("weightUnit", self.weight_unit), ("cost", self.cost), ("costCurrency", self.cost_currency),
            ("attributes", self.attributes),
        ]
        return {k: v for k, v in pairs if v is not None}


@dataclass
class CreateChangeOrderRequest:
    """Body for POST /api/v1/change-orders - the ONLY door to a new ECO.

    `POST /api/v1/items` refuses itemType "ChangeOrder" outright (400
    VALIDATION_FAILED, "Create change orders via POST /api/v1/change-orders"):
    an ECO is defined by the designs it affects, and a design-less one sits
    outside every program, so nothing gates who may see it. Hence `designIds`
    - plural, at least one, and NOT `designId`, which the server drops rather
    than promotes (items.designId stays NULL on change orders precisely so no
    design reads as the primary one).

    No branchId: an ECO branch is created per design as part of the link, and
    the approval workflow auto-starts from `changeType`.
    """
    design_ids: List[str] = field(default_factory=list)
    name: str = ""
    change_type: Optional[str] = None
    # Required by every create schema, same as CreateItemRequest - but "A"
    # rather than that one's WORKING_REVISION: no merge ever revises a change
    # order, so there is no first release to assign its "A" later, and the
    # app's seeds and ECO form both write them this way.
    revision: str = "A"
    item_type: str = "ChangeOrder"
    item_number: Optional[str] = None
    description: Optional[str] = None
    reason_for_change: Optional[str] = None
    priority: Optional[str] = None
    attributes: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        pairs = [
            ("designIds", list(self.design_ids)), ("itemType", self.item_type), ("name", self.name),
            ("revision", self.revision), ("itemNumber", self.item_number), ("changeType", self.change_type),
            ("description", self.description), ("reasonForChange", self.reason_for_change),
            ("priority", self.priority), ("attributes", self.attributes),
        ]
        return {k: v for k, v in pairs if v is not None}


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------


@dataclass
class VaultFile:
    id: str = ""
    item_id: Optional[str] = None
    branch_id: Optional[str] = None
    file_name: str = ""
    original_file_name: Optional[str] = None
    file_size: int = 0
    mime_type: Optional[str] = None
    file_hash: Optional[str] = None
    file_version: int = 0
    is_latest_version: bool = False
    is_checked_out: bool = False
    checked_out_by: Optional[str] = None
    file_category: Optional[str] = None
    is_primary_model: bool = False
    is_item_thumbnail: bool = False
    uploaded_at: Optional[str] = None
    cad_metadata: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)

    _KNOWN = {"id", "itemId", "branchId", "fileName", "originalFileName", "fileSize", "mimeType", "fileHash",
              "fileVersion", "isLatestVersion", "isCheckedOut", "checkedOutBy", "fileCategory", "isPrimaryModel",
              "isItemThumbnail", "uploadedAt", "cadMetadata"}

    @classmethod
    def from_dict(cls, d: Any) -> Optional["VaultFile"]:
        if not isinstance(d, dict):
            return None
        cm = d.get("cadMetadata")
        return cls(
            id=_str(d, "id", "") or "", item_id=_str(d, "itemId"), branch_id=_str(d, "branchId"),
            file_name=_str(d, "fileName", "") or "", original_file_name=_str(d, "originalFileName"),
            file_size=_int(d, "fileSize", 0) or 0, mime_type=_str(d, "mimeType"), file_hash=_str(d, "fileHash"),
            file_version=_int(d, "fileVersion", 0) or 0,
            is_latest_version=bool(_bool(d, "isLatestVersion", False)),
            is_checked_out=bool(_bool(d, "isCheckedOut", False)), checked_out_by=_str(d, "checkedOutBy"),
            file_category=_str(d, "fileCategory"), is_primary_model=bool(_bool(d, "isPrimaryModel", False)),
            is_item_thumbnail=bool(_bool(d, "isItemThumbnail", False)), uploaded_at=_str(d, "uploadedAt"),
            cad_metadata=dict(cm) if isinstance(cm, dict) else {}, extra=_extra(d, cls._KNOWN),
        )

    @property
    def display_name(self) -> str:
        return self.original_file_name or self.file_name


@dataclass
class FilesResponse:
    files: List[VaultFile] = field(default_factory=list)
    count: Optional[int] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["FilesResponse"]:
        if isinstance(d, list):  # tolerate a bare array
            return cls(files=[f for f in (VaultFile.from_dict(x) for x in d) if f is not None])
        if not isinstance(d, dict):
            return None
        return cls(files=_list(d, "files", VaultFile), count=_int(d, "count"))


@dataclass
class FileCheckinResponse:
    """POST /files/{id}/checkin - with bytes -> { newVersion }, without -> unlock ack."""

    new_version: Optional[VaultFile] = None
    file: Optional[VaultFile] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["FileCheckinResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(new_version=VaultFile.from_dict(d.get("newVersion")), file=VaultFile.from_dict(d.get("file")))

    @property
    def effective_new_version(self) -> Optional[VaultFile]:
        return self.new_version or self.file


@dataclass
class FileLockStatus:
    """GET /files/{id}/lock-status - FLAT ({isLocked, ...}); the wrapped shape belongs to the item lock endpoint."""

    is_locked: bool = False
    is_expired: Optional[bool] = None
    locked_by: Any = None
    locked_at: Optional[str] = None
    locked_for_minutes: Optional[float] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["FileLockStatus"]:
        if not isinstance(d, dict):
            return None
        lf = d.get("lockedFor")
        try:
            lfm = float(lf) if lf is not None else None
        except (TypeError, ValueError):
            lfm = None
        return cls(is_locked=bool(_bool(d, "isLocked", False)), is_expired=_bool(d, "isExpired"),
                   locked_by=d.get("lockedBy"), locked_at=_str(d, "lockedAt"), locked_for_minutes=lfm)

    @property
    def locked_by_name(self) -> Optional[str]:
        lb = self.locked_by
        if isinstance(lb, dict):
            return lb.get("name") or lb.get("email")
        return str(lb) if lb is not None else None


@dataclass
class ConvertResponse:
    job_id: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> Optional["ConvertResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(job_id=_str(d, "jobId", "") or "")


@dataclass
class JobStatus:
    id: str = ""
    type: Optional[str] = None
    status: str = ""
    progress: Optional[int] = None
    progress_message: Optional[str] = None
    result: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["JobStatus"]:
        if not isinstance(d, dict):
            return None
        r = d.get("result")
        return cls(id=_str(d, "id", "") or "", type=_str(d, "type"), status=_str(d, "status", "") or "",
                   progress=_int(d, "progress"), progress_message=_str(d, "progressMessage"),
                   result=dict(r) if isinstance(r, dict) else {}, error=_str(d, "error"))

    @property
    def is_terminal(self) -> bool:
        return self.status in ("completed", "failed", "cancelled")


# --------------------------------------------------------------------------
# Relationships
# --------------------------------------------------------------------------


@dataclass
class RelationshipCreate:
    source_id: str = ""
    target_id: str = ""
    relationship_type: str = "BOM"
    quantity: Optional[Decimal] = None
    find_number: Optional[int] = None
    reference_designator: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"sourceId": self.source_id, "targetId": self.target_id,
                               "relationshipType": self.relationship_type}
        if self.quantity is not None:
            out["quantity"] = float(self.quantity)
        if self.find_number is not None:
            out["findNumber"] = self.find_number
        if self.reference_designator is not None:
            out["referenceDesignator"] = self.reference_designator
        if self.metadata is not None:
            out["metadata"] = self.metadata
        return out


@dataclass
class BomLine:
    """One BOM edge of GET /items/{id}/relationships?type=BOM.

    ``target_id`` names one VERSION of the child and may be superseded; the
    server's ``targetItem`` is the current one. Compare lines and components by
    ``target_master_id`` only.
    """

    id: str = ""
    target_id: str = ""
    quantity: Optional[Decimal] = None
    find_number: Optional[int] = None
    reference_designator: Optional[str] = None
    target: Optional[CascadiaItem] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BomLine"]:
        if not isinstance(d, dict):
            return None
        return cls(id=_str(d, "id", "") or "", target_id=_str(d, "targetId", "") or "", quantity=_num(d, "quantity"),
                   find_number=_int(d, "findNumber"), reference_designator=_str(d, "referenceDesignator"),
                   target=CascadiaItem.from_dict(d.get("targetItem")))

    @property
    def target_master_id(self) -> str:
        return (self.target.master_id if self.target else None) or self.target_id


@dataclass
class BatchRelationshipResponse:
    created: Any = None
    skipped: Any = None
    errors: List[BatchErrorRow] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> Optional["BatchRelationshipResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(created=d.get("created"), skipped=d.get("skipped"), errors=_list(d, "errors", BatchErrorRow))

    @staticmethod
    def _count(t: Any) -> int:
        if t is None:
            return 0
        if isinstance(t, list):
            return len(t)
        try:
            return int(t)
        except (TypeError, ValueError):
            return 0

    @property
    def created_count(self) -> int:
        return self._count(self.created)

    @property
    def skipped_count(self) -> int:
        return self._count(self.skipped)


# --------------------------------------------------------------------------
# Misc
# --------------------------------------------------------------------------


@dataclass
class HealthResponse:
    status: str = ""
    timestamp: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Any) -> Optional["HealthResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(status=_str(d, "status", "") or "", timestamp=_str(d, "timestamp"))
