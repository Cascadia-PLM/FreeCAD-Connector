"""The Cascadia PDM protocols (port of PdmWorkflows.cs) - no FreeCAD in here.

Implements, exactly per the verified plan: working-copy id discipline
(section 2.5), item-reservation + file-lock independence, the ordered
check-in sequence (section 1.7), and branch-scoped file listing. Callers pass
paths/links and apply document-side writes themselves.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .. import config as cfg
from .cancellation import NONE, CancellationToken, ProgressFn, report
from .client import CascadiaApiClient, UploadSpec
from .config_manager import ConfigManager, DesignContext
from .document_link import DocumentLink
from .file_manager import FileManager
from .logger import Logger
from .models import Branch, CascadiaApiError, CascadiaItem, EditContext, JobStatus, VaultFile


@dataclass
class ResolvedDocument:
    """Everything the server needs to know about the active document, resolved in one pass."""

    link: DocumentLink = field(default_factory=DocumentLink)
    local_path: str = ""
    item: Optional[CascadiaItem] = None
    edit_context: Optional[EditContext] = None
    files: List[VaultFile] = field(default_factory=list)
    native_file: Optional[VaultFile] = None
    context: DesignContext = field(default_factory=DesignContext)
    checked_out_by_me: bool = False
    locally_modified: bool = False
    server_file_newer: bool = False
    eco_number: Optional[str] = None


@dataclass
class CheckInOptions:
    commit_message: str = ""
    upload_file: bool = True
    property_changes: Optional[Dict[str, Any]] = None  # None = no property sync
    step_file_path: Optional[str] = None               # exported STEP to upload + convert
    thumbnail_path: Optional[str] = None               # preview PNG to upload as item thumbnail
    keep_checked_out: bool = False
    mesh_quality: str = "standard"
    # The assembly's own structure (plm/assembly.py build_structure_snapshot);
    # stored on the new native file version. None = not an assembly.
    structure: Optional[Dict[str, Any]] = None


@dataclass
class CheckInResult:
    new_file_id: Optional[str] = None
    convert_job_id: Optional[str] = None
    updated_item: Optional[CascadiaItem] = None
    updated_link: DocumentLink = field(default_factory=DocumentLink)
    # The uploaded FreeCAD file was promoted to the item's primary CAD model.
    became_primary_model: bool = False


@dataclass
class CheckOutResult:
    link: DocumentLink
    # True when the checkout replaced the local file (caller reloads the open doc).
    downloaded_bytes: bool = False
    # True when the checked-out file is an interchange format the caller must import.
    needs_import: bool = False
    # Server-side name of the file the checkout resolved to.
    file_name: Optional[str] = None


@dataclass
class OpenableFile:
    """A file chosen to open, and how FreeCAD should take it."""

    file: VaultFile
    needs_import: bool = False

    @property
    def file_name(self) -> str:
        return self.file.display_name


@dataclass
class FilePlan:
    """What a Check Out / Get Latest would fetch, without fetching it."""

    item: Optional[CascadiaItem] = None
    file: Optional[VaultFile] = None
    # Server bytes differ from the local file (or it is missing).
    needs_download: bool = False
    # The server file is interchange geometry, not a native FreeCAD file.
    needs_import: bool = False
    # The server file's format differs from the local document's - never overwrite in place.
    format_differs: bool = False


STEP_DERIVATIVE_PREFIX = "STEP derivative (auto-exported"


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def is_native_file(path: str) -> bool:
    return _ext(path) in cfg.NATIVE_EXTENSIONS


def is_importable_cad_file(path: str) -> bool:
    return _ext(path) in cfg.IMPORTABLE_EXTENSIONS


def _format_rank(file_name: str) -> int:
    e = _ext(file_name)
    return cfg.IMPORTABLE_EXTENSIONS.index(e) if e in cfg.IMPORTABLE_EXTENSIONS else -1


def pick_native_file(files: List[VaultFile], prefer_name: Optional[str] = None) -> Optional[VaultFile]:
    """Latest native CAD file, preferring an exact filename match."""
    natives = [f for f in files if f.is_latest_version
               and (is_native_file(f.file_name) or (f.original_file_name and is_native_file(f.original_file_name)))]
    if not natives:
        return None
    if prefer_name:
        pn = prefer_name.lower()
        for f in natives:
            if (f.original_file_name or "").lower() == pn or f.file_name.lower() == pn:
                return f
    # primary first, then newest upload
    natives.sort(key=lambda f: (0 if f.is_primary_model else 1, -_ts(f.uploaded_at)))
    return natives[0]


def _ts(iso: Optional[str]) -> float:
    if not iso:
        return 0.0
    try:
        import datetime

        s = iso.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


def pick_openable_file(files: List[VaultFile], prefer_name: Optional[str] = None) -> Optional[OpenableFile]:
    """What to open for an item: its native FreeCAD file when there is one,
    otherwise the primary CAD model (or the best importable interchange file)
    so engineers can bring STEP/STL/GLB geometry into FreeCAD, edit it, and
    save it back as a native document.
    """
    native = pick_native_file(files, prefer_name)
    if native is not None:
        return OpenableFile(native, needs_import=False)

    latest = [f for f in files if f.is_latest_version]
    primary = next((f for f in latest if f.is_primary_model and is_importable_cad_file(f.display_name)), None)
    if primary is not None:
        return OpenableFile(primary, needs_import=True)

    ranked = [(f, _format_rank(f.display_name)) for f in latest]
    ranked = [(f, r) for f, r in ranked if r >= 0]
    if not ranked:
        return None
    ranked.sort(key=lambda fr: (fr[1], -_ts(fr[0].uploaded_at)))
    return OpenableFile(ranked[0][0], needs_import=True)


def pick_file_to_version(files: List[VaultFile], local_path: str) -> Optional[VaultFile]:
    """The vault file a local file should be checked in AGAINST - matched by
    name, else by extension. Never crosses formats: checking in a .FCStd must
    not overwrite the item's STEP or GLB (it uploads as a new file instead,
    and becomes the primary model).
    """
    name = os.path.basename(local_path).lower()
    ext = _ext(local_path)
    latest = [f for f in files if f.is_latest_version]
    for f in latest:
        if f.display_name.lower() == name:
            return f
    for f in latest:
        if _ext(f.display_name) == ext:
            return f
    return None


def pick_step_to_version(files: List[VaultFile], step_path: str) -> Optional[VaultFile]:
    """The auto-exported STEP a new export replaces, or None to upload a new file.

    Only a STEP this connector derived from a native file qualifies: one that a
    person uploaded (a supplier's model, say) must not gain our export as its
    next version just because the names match. Servers before 0.7 do not record
    the source, so the description we upload with counts too.
    """
    name = os.path.basename(step_path).lower()

    def ours(f: VaultFile) -> bool:
        metadata = f.extra.get("metadata")
        description = metadata.get("description") if isinstance(metadata, dict) else None
        return bool(f.extra.get("derivativeSourceFileId")) \
            or str(description or "").startswith(STEP_DERIVATIVE_PREFIX)

    # Newest first: earlier connector versions uploaded a new STEP every time.
    matches = [f for f in files if f.is_latest_version and f.display_name.lower() == name and ours(f)]
    return max(matches, key=lambda f: _ts(f.uploaded_at), default=None)


class PdmWorkflows:
    def __init__(self, api: CascadiaApiClient, config: ConfigManager, files: FileManager, logger: Logger) -> None:
        self._api = api
        self._config = config
        self._files = files
        self._logger = logger
        # Designs whose cached branch ids have been checked against the server
        # this session. The cache lives in config.json and outlives the server
        # it came from: a stale main-branch id is actively harmful because the
        # file APIs take it as a filter and silently return nothing.
        self._validated_designs: set = set()

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------

    def ensure_design_context(self, design_id: str, ct: CancellationToken = NONE) -> DesignContext:
        """Ensure we know a design's code and main-branch id (cached in config)."""
        cached = self._config.config.context_by_design.get(design_id)
        if cached is not None and cached.main_branch_id and design_id in self._validated_designs:
            return cached

        ctx = cached or DesignContext(design_id=design_id)
        design = next((d for d in self._api.get_designs(ct) if d.id == design_id), None)
        if design is not None:
            ctx.design_code = design.code or design.name
            ctx.design_name = design.name

        branches = self._api.get_branches(design_id, ct)
        main = next((b for b in branches if b.branch_type == "main"), None) \
            or next((b for b in branches if b.name == "main"), None)
        if ctx.main_branch_id and ctx.main_branch_id != (main.id if main else None):
            self._logger.warning(f"Cached main branch for {ctx.design_code or design_id} was stale "
                                 f"({ctx.main_branch_id} -> {main.id if main else 'none'}) - refreshed")
        ctx.main_branch_id = main.id if main else None
        self._validated_designs.add(design_id)

        self._config.config.context_by_design[design_id] = ctx
        self._config.save()
        return ctx

    def list_item_files(self, item_id: str, branch_id: Optional[str], main_branch_id: Optional[str],
                        ct: CancellationToken = NONE) -> List[VaultFile]:
        """List an item's files scoped to a branch context, falling back to an
        unscoped listing when the scoped one is empty: branch filters that
        match nothing are indistinguishable from "no files", and silently
        hiding files is the worse failure."""
        scoped = self._api.get_item_files(item_id, branch_id, main_branch_id, ct)
        if scoped.files or (branch_id is None and main_branch_id is None):
            return scoped.files
        unscoped = self._api.get_item_files(item_id, None, None, ct)
        if unscoped.files:
            self._logger.warning(f"Branch-scoped file listing for item {item_id} was empty but the item has "
                                 f"{len(unscoped.files)} file(s) - branch context may be stale")
        return unscoped.files

    def get_branch(self, design_id: str, branch_id: str, ct: CancellationToken = NONE) -> Optional[Branch]:
        return next((b for b in self._api.get_branches(design_id, ct) if b.id == branch_id), None)

    # ------------------------------------------------------------------
    # Resolve
    # ------------------------------------------------------------------

    def resolve(self, link: DocumentLink, local_path: str, ct: CancellationToken = NONE) -> ResolvedDocument:
        """Full server-state resolution for a linked document. Falls back to
        masterId + at-context when the stored item id no longer resolves."""
        result = ResolvedDocument(link=link, local_path=local_path)

        # 1. The item row. at-context takes a ROW id (any row of the lineage)
        #    and resolves the master internally - a bare masterId only resolves
        #    when it happens to equal the first row's id.
        result.item = self.current_item(link, ct)

        if result.item is None:
            return result
        design_id = result.item.design_id or link.design_id or ""
        if design_id:
            result.context = self.ensure_design_context(design_id, ct)

        # 2. Edit context (drives Check Out routing).
        result.edit_context = self._api.get_edit_context(result.item.id, ct)

        # 3. Files at the document's branch context.
        branch_id = link.branch_id
        files = self._list_files_with_fallback(result.item, branch_id, result.context.main_branch_id, ct)
        result.files = files
        result.native_file = pick_native_file(files, os.path.basename(local_path))

        # 4. Freshness & lock state.
        entry = self._files.get_entry(local_path)
        result.locally_modified = os.path.exists(local_path) and self._files.is_locally_modified(local_path)
        result.server_file_newer = (entry is not None and result.native_file is not None
                                    and (entry.server_hash or "").lower() != (result.native_file.file_hash or "").lower())
        result.checked_out_by_me = bool(entry and entry.checked_out_by_me)

        # 5. ECO number for display, when the doc rides an ECO branch.
        if branch_id and design_id:
            branch = self.get_branch(design_id, branch_id, ct)
            if branch is not None and branch.change_order_item_id:
                try:
                    result.eco_number = self._api.get_item(branch.change_order_item_id, ct).item_number
                except CascadiaApiError:
                    pass  # display nicety only
        return result

    def current_item(self, link: DocumentLink, ct: CancellationToken = NONE) -> Optional[CascadiaItem]:
        """The row the link names, recovering (and repairing ``link``) when
        that row id no longer resolves."""
        try:
            return self._api.get_item(link.item_id, ct)
        except CascadiaApiError as ex:
            if not ex.is_not_found:
                raise
        self._logger.warning(f"Stored item id stale for {link.item_number}; recovering")
        item = self._recover_item(link, ct)
        if item is not None:
            link.item_id = item.id
        return item

    def _recover_item(self, link: DocumentLink, ct: CancellationToken) -> Optional[CascadiaItem]:
        """Recovery when a stored row id no longer resolves: at-context on the
        masterId covers the common first-revision case (masterId == first row
        id); otherwise search by item number within the linked design."""
        if link.master_id:
            try:
                at = self._api.get_item_at_context(link.master_id, branch_id=link.branch_id,
                                                   released=link.branch_id is None, ct=ct)
                if at.item is not None:
                    return at.item
            except CascadiaApiError:
                pass  # masterId is not a row id - fall through
        if link.item_number:
            hits = self._api.search_items(link.item_number, limit=10, ct=ct)
            for i in hits:
                if i.item_number == link.item_number \
                        and (link.master_id is None or i.master_id == link.master_id) \
                        and (link.design_id is None or i.design_id == link.design_id):
                    return i
        return None

    def _list_files_with_fallback(self, item: CascadiaItem, branch_id: Optional[str],
                                  main_branch_id: Optional[str], ct: CancellationToken) -> List[VaultFile]:
        """List files for the working-copy row; when that row has none (fresh
        working copies do NOT inherit the released row's files - section 2.5
        invariant 6), fall back to the released row so Check Out can still
        find the native file to download."""
        files = self.list_item_files(item.id, branch_id, main_branch_id, ct)
        if files:
            return files
        try:
            released = self._api.get_item_at_context(item.id, released=True, ct=ct)
            base_id = released.resolved_item_id or (released.item.id if released.item else None)
            if base_id and base_id != item.id:
                return self.list_item_files(base_id, None, main_branch_id, ct)
        except CascadiaApiError:
            pass  # no released version (draft item) - nothing to fall back to
        return files

    # ------------------------------------------------------------------
    # Peek (what would an update do?)
    # ------------------------------------------------------------------

    def peek(self, link: DocumentLink, local_path: str, ct: CancellationToken = NONE) -> FilePlan:
        plan = FilePlan()
        at = self._api.get_item_at_context(link.item_id, branch_id=link.branch_id,
                                           released=link.branch_id is None, ct=ct)
        plan.item = at.item or self._api.get_item(link.item_id, ct)
        if plan.item is None:
            return plan

        design_id = plan.item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()
        files = self._list_files_with_fallback(plan.item, link.branch_id, context.main_branch_id, ct)
        openable = pick_openable_file(files, os.path.basename(local_path))
        if openable is None:
            return plan

        plan.file = openable.file
        plan.needs_import = openable.needs_import
        plan.format_differs = _ext(openable.file_name) != _ext(local_path)
        if plan.format_differs:
            plan.needs_download = False  # a GLB never overwrites a .FCStd
        elif not os.path.exists(local_path):
            plan.needs_download = True
        else:
            try:
                plan.needs_download = (plan.file.file_hash is None
                                       or FileManager.compute_sha256(local_path).lower() != plan.file.file_hash.lower())
            except OSError:
                plan.needs_download = True  # unreadable locally - assume stale
        return plan

    # ------------------------------------------------------------------
    # Check out
    # ------------------------------------------------------------------

    def check_out(self, link: DocumentLink, local_path: str, branch_id: str, change_order_id: Optional[str],
                  progress: ProgressFn = None, ct: CancellationToken = NONE) -> CheckOutResult:
        """Reserve the item (+working copy) on the branch, lock the vault file,
        download. Returns the refreshed link - item_id becomes the working-copy
        row id (section 2.5 invariant 1)."""
        # 1. Reservation (+ lazy ECO branch + working copy via the one-call primitive).
        report(progress, "Reserving item…")
        if change_order_id:
            checkout = self._api.eco_checkout(change_order_id, link.item_id, ct)
            branch_id = (checkout.branch.id if checkout.branch else None) \
                or (checkout.branch_item.branch_id if checkout.branch_item else None) or branch_id
        else:
            checkout = self._api.checkout_item(link.item_id, branch_id, ct)

        working_item_id = (checkout.branch_item.current_item_id if checkout.branch_item else None) or link.item_id
        working_item = self._api.get_item(working_item_id, ct)

        design_id = working_item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()

        # 2. Locate + lock the file to work on - native when present, otherwise
        #    the primary/importable CAD model.
        report(progress, "Locking file…")
        files = self._list_files_with_fallback(working_item, branch_id, context.main_branch_id, ct)
        openable = pick_openable_file(files, os.path.basename(local_path))
        native = openable.file if openable else None
        downloaded = False
        if native is not None:
            self._api.file_checkout(native.id, ct)

            # 3. Download the latest bytes - but only over a local file of the
            #    SAME format. When the item holds only interchange geometry and
            #    the user works in a native doc saved from it, lock the vault
            #    file and leave their work untouched. Skipped too when the local
            #    copy already matches the server hash (lock only, no reload).
            same_format = _ext(native.display_name) == _ext(local_path)
            local_current = (os.path.exists(local_path) and native.file_hash is not None
                             and FileManager.compute_sha256(local_path).lower() == native.file_hash.lower())
            if same_format and not local_current:
                report(progress, f"Downloading {native.display_name}…")
                self._api.download_file(native.id, local_path, ct)
                downloaded = True
            elif not same_format:
                self._logger.info(f"Locked {native.display_name} but kept the local {_ext(local_path)} file "
                                  f"- formats differ")
            FileManager.set_read_only(local_path, False)
        else:
            self._logger.warning(f"Item {working_item.item_number} has no native CAD file yet "
                                 f"- checkout is metadata-only")

        # 4. Cache + refreshed link.
        entry = self._files.get_or_create_entry(local_path)
        entry.item_id = working_item_id
        entry.master_id = working_item.master_id
        entry.item_number = working_item.item_number
        entry.design_id = design_id
        entry.branch_id = branch_id
        entry.checked_out_by_me = True
        entry.is_read_only_dependency = False
        if native is not None:
            self._files.mark_synced(entry, native.id, native.file_version, native.file_hash)
        else:
            self._files.update_entry(entry)

        refreshed = DocumentLink(item_id=working_item_id, master_id=working_item.master_id,
                                 item_number=working_item.item_number, revision=working_item.revision,
                                 state=working_item.state, design_id=design_id, branch_id=branch_id,
                                 file_id=native.id if native else None)
        return CheckOutResult(link=refreshed, downloaded_bytes=downloaded,
                              needs_import=bool(openable and openable.needs_import),
                              file_name=openable.file_name if openable else None)

    # ------------------------------------------------------------------
    # Check in
    # ------------------------------------------------------------------

    def check_in(self, link: DocumentLink, local_path: str, options: CheckInOptions,
                 progress: ProgressFn = None, ct: CancellationToken = NONE) -> CheckInResult:
        """The ordered check-in protocol (section 1.7):
          1. new file version (file checkin with bytes -> NEW fileId)
          2. optional STEP derivative (next version of the last one) + convert job
          3. optional thumbnail upload
          4. PUT metadata commit - ALWAYS on a branch, even with no field
             changes, so the merge assigns a revision
          5. release the item reservation (unless keep-checked-out, which
             re-locks the new file version instead)
        """
        result = CheckInResult()
        item_id = link.item_id
        branch_id = link.branch_id

        item = self._api.get_item(item_id, ct)
        design_id = item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()

        # 1. File version.
        new_file_id: Optional[str] = None
        new_version: Optional[VaultFile] = None
        if options.upload_file:
            self._guard_upload_size(local_path)
            files = self._api.get_item_files(item_id, branch_id, context.main_branch_id, ct)
            # Match by name/extension only - a .FCStd saved from an imported
            # STEP must not overwrite that STEP's version chain.
            native = pick_file_to_version(files.files, local_path)
            if native is not None:
                if not native.is_checked_out:  # re-acquire the lock if it drifted (expired or never taken)
                    try:
                        self._api.file_checkout(native.id, ct)
                    except CascadiaApiError as ex:
                        if ex.is_locked:
                            raise CascadiaApiError(ex.status, ex.code,
                                                   "The file is locked by another user — cannot check in.",
                                                   ex.request_id)
                        raise
                report(progress, "Uploading new file version…")
                checkin = self._api.file_checkin(native.id, local_path, options.commit_message, ct)
                new_version = checkin.effective_new_version
                new_file_id = new_version.id if new_version else None
            else:
                report(progress, "Uploading file…")
                uploaded = self._api.upload_files(item_id, branch_id,
                                                  [UploadSpec(local_path, options.commit_message)], ct)
                new_version = uploaded.files[0] if uploaded.files else None
                new_file_id = new_version.id if new_version else None
            result.new_file_id = new_file_id

            # A native FreeCAD file becomes the item's primary CAD model - this
            # is what makes "import a STEP/GLB, edit, save as .FCStd, check in"
            # replace the interchange file as the part's model of record.
            if (new_version is not None and new_file_id and is_native_file(local_path)
                    and self._config.config.make_freecad_file_primary and not new_version.is_primary_model):
                try:
                    report(progress, "Setting as primary CAD model…")
                    self._api.set_item_primary_model(item_id, new_file_id, ct)
                    result.became_primary_model = True
                except CascadiaApiError as ex:
                    self._logger.warning(f"Could not set primary model (non-fatal): {ex}")

        if options.structure and new_file_id:
            report(progress, "Sending CAD structure…")
            self.send_structure(new_file_id, options.structure, ct)

        # 2. STEP derivative -> conversion job (GLB + thumbnail for the web viewer).
        if options.step_file_path and os.path.exists(options.step_file_path):
            report(progress, "Uploading STEP for web viewer…")
            try:
                # Only the version uploaded just now: link.file_id may be
                # stale, and a STEP of unsaved-to-vault work has no source.
                source_id = new_file_id if is_native_file(local_path) else None
                step_id = self._send_step(item_id, branch_id, context.main_branch_id, options.step_file_path,
                                          source_id, ct)
                if step_id:
                    convert = self._api.convert_file(step_id, options.mesh_quality, ct)
                    result.convert_job_id = convert.job_id or None
            except CascadiaApiError as ex:
                self._logger.warning(f"STEP upload/convert failed (non-fatal): {ex}")

        # 3. Thumbnail.
        if options.thumbnail_path and os.path.exists(options.thumbnail_path):
            try:
                report(progress, "Uploading thumbnail…")
                self._api.upload_files(item_id, branch_id,
                                       [UploadSpec(options.thumbnail_path, is_thumbnail=True)], ct)
            except CascadiaApiError as ex:
                self._logger.warning(f"Thumbnail upload failed (non-fatal): {ex}")

        # 4. Metadata commit. On a branch this must run even with no changes:
        #    it marks the item modified so the ECO merge assigns a revision
        #    (file-only uploads alone don't).
        updated: Optional[CascadiaItem] = None
        if branch_id:
            report(progress, "Committing…")
            updated = self._api.update_item(item_id, branch_id, options.property_changes or {},
                                            options.commit_message, ct)
            item_id = updated.id  # first save of a draft repoints the working copy (section 2.5 invariant 2)
        elif options.property_changes:
            report(progress, "Updating properties…")
            updated = self._api.update_item(item_id, None, options.property_changes, None, ct)
            item_id = updated.id
        result.updated_item = updated

        # 5. Reservation.
        if branch_id:
            if options.keep_checked_out:
                if new_file_id:
                    try:
                        self._api.file_checkout(new_file_id, ct)
                    except CascadiaApiError as ex:
                        self._logger.warning(f"Re-lock of new file version failed: {ex}")
            else:
                report(progress, "Releasing reservation…")
                self._api.checkin_item(item_id, branch_id, ct)

        # Cache + link refresh.
        entry = self._files.get_or_create_entry(local_path)
        entry.item_id = item_id
        entry.master_id = (updated.master_id if updated else None) or item.master_id
        entry.item_number = (updated.item_number if updated else None) or item.item_number
        entry.design_id = design_id
        entry.branch_id = branch_id
        entry.checked_out_by_me = options.keep_checked_out
        if new_version is not None:
            self._files.mark_synced(entry, new_file_id, new_version.file_version, new_version.file_hash)
        else:
            self._files.update_entry(entry)

        final_item = updated or item
        result.updated_link = DocumentLink(item_id=item_id, master_id=final_item.master_id,
                                           item_number=final_item.item_number, revision=final_item.revision,
                                           state=final_item.state, design_id=design_id, branch_id=branch_id,
                                           file_id=new_file_id or link.file_id)
        return result

    def _send_step(self, item_id: str, branch_id: Optional[str], main_branch_id: Optional[str], step_path: str,
                   source_id: Optional[str], ct: CancellationToken) -> Optional[str]:
        """Store the exported STEP and return its file id: the next version of
        the STEP exported last time, or a new file the first time."""
        description = STEP_DERIVATIVE_PREFIX + " by FreeCAD add-in)"
        listing = self._api.get_item_files(item_id, branch_id, main_branch_id, ct)
        previous = pick_step_to_version(listing.files, step_path)
        if previous is None:
            uploaded = self._api.upload_files(
                item_id, branch_id, [UploadSpec(step_path, description, derivative_source_file_id=source_id)], ct)
            return uploaded.files[0].id if uploaded.files else None
        if not previous.is_checked_out:
            self._api.file_checkout(previous.id, ct)
        try:
            version = self._api.file_checkin(previous.id, step_path, description, ct,
                                             derivative_source_file_id=source_id).effective_new_version
        except CascadiaApiError:
            if not previous.is_checked_out:  # don't leave our lock behind on a file nobody opens
                try:
                    self._api.file_unlock(previous.id, ct)
                except CascadiaApiError as ex:
                    self._logger.warning(f"STEP unlock: {ex}")
            raise
        return version.id if version else None

    def upload_new_part(self, item: CascadiaItem, branch_id: Optional[str], local_path: str, upload_file: bool,
                        step_path: Optional[str], thumbnail_path: Optional[str], structure: Optional[Dict[str, Any]],
                        mesh_quality: str, progress: ProgressFn = None,
                        ct: CancellationToken = NONE) -> Tuple[Optional[str], Optional[str]]:
        """Give a just-created item its files: (convert job id, warning).

        Creating on a branch reserves nothing, and the server takes files there
        only from whoever has the item checked out: hold it for the uploads.
        Released with a check-in - a cancel may withdraw the item's changes."""
        if not branch_id or not (upload_file or step_path):
            return self._upload_new_part(item, branch_id, local_path, upload_file, step_path, thumbnail_path,
                                         structure, mesh_quality, progress, ct)
        report(progress, "Reserving item…")
        held = self._api.checkout_item(item.id, branch_id, ct).branch_item
        item.id = (held.current_item_id if held else None) or item.id
        try:
            return self._upload_new_part(item, branch_id, local_path, upload_file, step_path, thumbnail_path,
                                         structure, mesh_quality, progress, ct)
        finally:
            try:
                self._api.checkin_item(item.id, branch_id)  # also after a cancel: no token
            except CascadiaApiError as ex:
                self._logger.warning(f"Could not release {item.item_number}: {ex}")

    def _upload_new_part(self, item: CascadiaItem, branch_id: Optional[str], local_path: str, upload_file: bool,
                         step_path: Optional[str], thumbnail_path: Optional[str],
                         structure: Optional[Dict[str, Any]], mesh_quality: str, progress: ProgressFn,
                         ct: CancellationToken) -> Tuple[Optional[str], Optional[str]]:
        native_file_id = None
        if upload_file:
            report(progress, "Uploading FreeCAD file…")
            specs = [UploadSpec(local_path, "Native FreeCAD file")]
            if thumbnail_path:
                specs.append(UploadSpec(thumbnail_path, is_thumbnail=True))
            uploaded = self._api.upload_files(item.id, branch_id, specs, ct)
            native_file_id = next((f.id for f in uploaded.files if is_native_file(f.display_name)), None)
            if structure and native_file_id:
                self.send_structure(native_file_id, structure, ct)
        # The web-viewer derivative is best-effort, exactly as in Check In:
        # the item and its native file already exist server-side, so a
        # failure here (e.g. the conversion queue being down) must not
        # abort the command and leave the document unlinked.
        if step_path:
            try:
                report(progress, "Uploading STEP for the web viewer…")
                step_upload = self._api.upload_files(
                    item.id, branch_id, [UploadSpec(step_path, "STEP derivative (auto-exported)",
                                                    derivative_source_file_id=native_file_id)], ct)
                if step_upload.files:
                    return self._api.convert_file(step_upload.files[0].id, mesh_quality, ct).job_id, None
            except CascadiaApiError as ex:
                self._logger.warning(f"STEP upload/convert failed (non-fatal): {ex.code} {ex.message}")
                return None, f"3D viewer conversion could not be queued ({ex.message}) — the item and file are saved."
        return None, None

    def send_structure(self, file_id: str, snapshot: Dict[str, Any], ct: CancellationToken = NONE) -> bool:
        """Store the CAD structure on a native file version. Best-effort: the
        file and the BOM stand without it, and servers before 0.7 lack the route."""
        try:
            self._api.put_file_structure(file_id, snapshot, ct)
            return True
        except CascadiaApiError as ex:
            self._logger.warning(f"CAD structure not stored (non-fatal): {ex.code} {ex.message}")
            return False

    def push_structure(self, item: CascadiaItem, link: DocumentLink, local_path: str, snapshot: Dict[str, Any],
                       ct: CancellationToken = NONE) -> bool:
        """Outside a check-in: store the structure on the vault version the
        local file was last synced with - and only if that is still current."""
        entry = self._files.get_entry(local_path)
        design_id = item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()
        files = self.list_item_files(item.id, link.branch_id, context.main_branch_id, ct)
        native = pick_native_file(files, os.path.basename(local_path))
        if entry is None or native is None or not native.file_hash \
                or native.file_hash.lower() != (entry.server_hash or "").lower():
            self._logger.info("CAD structure not sent: the vault holds a different version of this file")
            return False
        return self.send_structure(native.id, snapshot, ct)

    def _guard_upload_size(self, path: str) -> None:
        max_mb = self._config.config.max_upload_size_mb
        if os.path.exists(path):
            size = os.path.getsize(path)
            if size > max_mb * 1024 * 1024:
                raise CascadiaApiError(413, "FILE_TOO_LARGE",
                                       f"{os.path.basename(path)} is {size // (1024 * 1024)} MB — "
                                       f"the Cascadia server accepts at most {max_mb} MB.")

    # ------------------------------------------------------------------
    # Cancel / get latest
    # ------------------------------------------------------------------

    def cancel_checkout(self, link: DocumentLink, local_path: str, restore_server_copy: bool,
                        progress: ProgressFn = None, ct: CancellationToken = NONE) -> None:
        """Release BOTH locks (independent server-side): the item reservation and the vault file lock."""
        branch_id = link.branch_id
        if branch_id:
            report(progress, "Releasing reservation…")
            try:
                self._api.cancel_item_checkout(link.item_id, branch_id, ct)
            except CascadiaApiError as ex:
                self._logger.warning(f"Item cancel-checkout: {ex}")

        # Unlock the file - resolve the current fileId, never trust the cached one.
        report(progress, "Releasing file lock…")
        item = self._api.get_item(link.item_id, ct)
        design_id = item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()
        files = self._list_files_with_fallback(item, branch_id, context.main_branch_id, ct)
        native = pick_native_file(files, os.path.basename(local_path))
        if native is not None and native.is_checked_out:
            try:
                self._api.file_unlock(native.id, ct)
            except CascadiaApiError as ex:
                self._logger.warning(f"File unlock: {ex}")

        if restore_server_copy and native is not None:
            report(progress, "Restoring server copy…")
            self._api.download_file(native.id, local_path, ct)

        entry = self._files.get_or_create_entry(local_path)
        entry.checked_out_by_me = False
        if restore_server_copy and native is not None:
            self._files.mark_synced(entry, native.id, native.file_version, native.file_hash)
        else:
            self._files.update_entry(entry)

    def get_latest(self, link: DocumentLink, local_path: str, progress: ProgressFn = None,
                   ct: CancellationToken = NONE) -> Tuple[Optional[CascadiaItem], bool]:
        """Download the latest server version (no locks). Returns (item, downloaded).
        Caller confirms overwrite of locally-modified files first."""
        report(progress, "Checking server…")
        at = self._api.get_item_at_context(link.item_id, branch_id=link.branch_id,
                                           released=link.branch_id is None, ct=ct)
        item = at.item or self._api.get_item(link.item_id, ct)

        design_id = item.design_id or link.design_id or ""
        context = self.ensure_design_context(design_id, ct) if design_id else DesignContext()
        files = self._list_files_with_fallback(item, link.branch_id, context.main_branch_id, ct)
        native = pick_native_file(files, os.path.basename(local_path))
        if native is None:
            return item, False

        entry = self._files.get_or_create_entry(local_path)
        changed = ((entry.server_hash or "").lower() != (native.file_hash or "").lower()
                   or not os.path.exists(local_path))
        if changed:
            report(progress, f"Downloading {native.display_name}…")
            self._api.download_file(native.id, local_path, ct)
            entry.item_id = item.id
            entry.master_id = item.master_id
            entry.design_id = design_id
            entry.branch_id = link.branch_id
            self._files.mark_synced(entry, native.id, native.file_version, native.file_hash)
        return item, changed

    # ------------------------------------------------------------------
    # Conversion polling
    # ------------------------------------------------------------------

    def poll_job(self, job_id: str, timeout_seconds: float, ct: CancellationToken = NONE,
                 interval: float = 3.0) -> Optional[JobStatus]:
        """Background-poll a conversion job to completion (fire-and-forget friendly)."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and not ct.is_cancelled:
            try:
                job = self._api.get_job(job_id, ct)
                if job.is_terminal:
                    return job
            except CascadiaApiError as ex:
                self._logger.warning(f"Job poll failed: {ex}")
            if ct.wait(interval):
                break
        return None
