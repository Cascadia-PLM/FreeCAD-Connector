"""Orchestrates every command (port of PlmController.cs).

Gathers FreeCAD-side data on the GUI thread, drives dialogs + the protocol
(on worker threads behind a progress dialog), applies document writes
afterwards. Every ``cmd_*`` is invoked from a FreeCAD command callback (GUI
thread).
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import config as cfg
from .freecad_bridge import assembly_reader, documents, export
from .freecad_bridge.document_link_service import DocumentLinkService
from .freecad_bridge.metadata_extractor import MetadataExtractor
from .plm.assembly import AssemblyTree, build_structure_snapshot, flatten_components, set_link
from .plm.bom_push import UNAVAILABLE, UNLINKED, BomPlan, BomPush, NewItem, PushSource, is_fatal
from .plm.cancellation import CancellationToken
from .plm.client import CascadiaApiClient
from .plm.config_manager import ConfigManager
from .plm.context_catalog import ContextCatalog
from .plm.credential_store import CredentialStore
from .plm.document_link import DocumentLink
from .plm.file_manager import FileManager
from .plm.logger import Logger
from .plm.models import (CascadiaApiError, CascadiaItem, CreateItemRequest, EditContext,
                         is_working_revision)
from .plm.pdm_workflows import CheckInOptions, PdmWorkflows
from .plm import property_sync as ps


@dataclass
class _PushTarget:
    """One assembly document taking part in a Push."""

    doc: Any
    path: str
    source: PushSource
    was_dirty: bool = False
    in_sync_with_vault: bool = False
    structure: Optional[Dict[str, Any]] = None


@dataclass
class _NewPart:
    """A component document whose item Push is asked to create."""

    new: NewItem
    doc: Any
    request: Optional[CreateItemRequest] = None
    step_path: Optional[str] = None
    structure: Optional[Dict[str, Any]] = None


@dataclass
class ActiveDocState:
    """Snapshot of the active document used by the command enable callbacks.
    Refreshed on document events - callbacks must stay cheap (no HTTP)."""

    has_doc: bool = False
    is_saved: bool = False
    is_linked: bool = False
    checked_out_by_me: bool = False
    is_assembly: bool = False
    design_id: Optional[str] = None
    status_line: str = ""


class PlmController:
    def __init__(self, config: ConfigManager, logger: Logger) -> None:
        self._config = config
        self._logger = logger
        self._api = CascadiaApiClient(config.config.cascadia_url, logger)
        self._credentials = CredentialStore(fallback_dir=cfg.get_data_dir())
        self._metadata = MetadataExtractor(logger)
        self._links = DocumentLinkService(logger)
        self._files = FileManager(config, logger)
        self._workflows = PdmWorkflows(self._api, config, self._files, logger)
        self._bom_push = BomPush(self._api, self._workflows, logger)
        self._assemblies = assembly_reader.AssemblyReader(self._links, logger)
        self._catalog = ContextCatalog(self._api, config, logger)

        self.is_connected = False
        self.signed_in_as: Optional[str] = None
        self.doc_state = ActiveDocState()
        self._last_doc_state_refresh = 0.0
        self._last_published_status = ""
        # The workbench installs a sink that renders the status line (status bar label).
        self.status_sink: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------------
    # Startup / connection state
    # ------------------------------------------------------------------

    def try_auto_connect(self) -> None:
        """Silent reconnect with the stored API key (off the GUI thread)."""
        from .gui.async_task import run_in_background

        url = self._config.config.cascadia_url

        def work():
            stored = self._credentials.load(url)
            if stored is None:
                return None
            self._api.set_server(url)
            self._api.set_api_key(stored.api_key)
            return self._api.get_permissions()

        def done(perms, error):
            if error is not None:
                self._api.clear_api_key()
                self._logger.warning(f"Auto-connect skipped: {error}")
                return
            if perms is None:
                return
            self.signed_in_as = perms.user.email if perms.user else None
            self.is_connected = True
            self._logger.info(f"Auto-connected to Cascadia as {self.signed_in_as}")
            self._catalog.invalidate()
            self.refresh_status_bar()

        run_in_background(None, work, done)

    # ------------------------------------------------------------------
    # Doc state (for enable callbacks)
    # ------------------------------------------------------------------

    def maybe_refresh_doc_state(self) -> None:
        """Throttled refresh for the IsActive path: FreeCAD polls command
        enablement constantly, so recompute at most every 2 seconds."""
        if time.monotonic() - self._last_doc_state_refresh < 2.0:
            return
        self.refresh_doc_state()

    def refresh_doc_state(self) -> None:
        self._last_doc_state_refresh = time.monotonic()
        state = ActiveDocState()
        try:
            doc = documents.active_document()
            if doc is not None:
                state.has_doc = True
                path = documents.doc_path(doc)
                state.is_saved = bool(path)
                state.is_assembly = documents.is_assembly(doc)
                if path:
                    link = self._links.read(doc)
                    state.is_linked = link is not None
                    state.design_id = link.design_id if link else None
                    entry = self._files.get_entry(path)
                    state.checked_out_by_me = bool(entry and entry.checked_out_by_me)
                    state.status_line = self._build_status_line(link, state.checked_out_by_me)
                else:
                    state.status_line = "Cascadia: unsaved document"
            else:
                state.status_line = "Cascadia: not connected" if not self.is_connected else "Cascadia: no document"
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"refresh_doc_state: {ex}")
        self.doc_state = state
        self._publish_status_line(state.status_line)

    def _build_status_line(self, link: Optional[DocumentLink], checked_out_by_me: bool) -> str:
        """Built from cached labels only - runs during enable polls, never does I/O."""
        if not self.is_connected:
            return "Cascadia: not connected"
        if link is None:
            return "Cascadia: not linked"
        parts: List[str] = []
        code = self._catalog.get_design_code_cached(link.design_id)
        if code:
            parts.append(code)
        parts.append(self._catalog.get_branch_label(link.branch_id) or ("main" if link.branch_id is None else "branch"))
        if link.item_number:
            rev = "in work" if is_working_revision(link.revision) else f"Rev {link.revision}"
            parts.append(f"{link.item_number} ({rev})")
        if link.state:
            parts.append(link.state)
        parts.append("checked out by me" if checked_out_by_me else "not checked out")
        return "Cascadia: " + " · ".join(parts)

    def _publish_status_line(self, line: str) -> None:
        if not line or line == self._last_published_status:
            return
        self._last_published_status = line
        if self.status_sink is not None:
            try:
                self.status_sink(line)
            except Exception as ex:  # noqa: BLE001
                self._logger.warning(f"status sink failed: {ex}")

    def refresh_status_bar(self) -> None:
        """Re-render after an operation changed the doc's context."""
        self._last_published_status = ""
        self.refresh_doc_state()

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def dispatch(self, name: str) -> None:
        """Run a command by name with logging + a last-resort error dialog."""
        from .gui import qt

        self._logger.info(f"▶ {name}")
        try:
            getattr(self, name)()
            self._logger.info(f"◀ {name} done")
        except Exception as ex:  # noqa: BLE001
            self._logger.error(f"Command {name} failed", ex)
            qt.error(f"Cascadia command failed:\n{ex}")

    def cmd_connect(self) -> None:
        from .gui import qt
        from .gui.connect_dialog import ConnectDialog

        if self.is_connected:
            qt.info(f"Connected to {self._config.config.cascadia_url}\nSigned in as {self.signed_in_as}.\n\n"
                    "Use Settings to sign out or change servers.")
            return
        dialog = ConnectDialog(self._api, self._config, self._credentials, self._logger)
        if dialog.exec() == _ACCEPTED:
            self.signed_in_as = dialog.connected_user.email if dialog.connected_user else None
            self.is_connected = True
            self._catalog.invalidate()
            self.refresh_status_bar()

    def cmd_settings(self) -> None:
        from .gui.settings_dialog import SettingsDialog

        dialog = SettingsDialog(self._config, self._api, self._credentials, self._logger,
                                self.signed_in_as if self.is_connected else None)
        dialog.exec()
        if dialog.signed_out:
            self.is_connected = False
            self.signed_in_as = None
        self._api.set_server(self._config.config.cascadia_url)
        self.refresh_status_bar()

    def cmd_search(self) -> None:
        from .gui.search_dialog import SearchDialog

        if not self._require_connection():
            return
        dialog = SearchDialog(self._api, self._catalog, self._workflows, self._files, self._config, self._logger,
                              prefer_design_id=self.doc_state.design_id or self._config.config.last_used_design_id)
        if dialog.exec() != _ACCEPTED or not dialog.open_local_path:
            return

        working_path = dialog.open_local_path
        if dialog.open_needs_import:
            opened, working_path = self._open_imported_item(dialog.open_local_path, dialog.opened_item)
        else:
            opened = self._open_doc(dialog.open_local_path)
        self.refresh_status_bar()

        # Opening only fetched geometry - offer to actually reserve it.
        if opened is not None and dialog.opened_item is not None:
            self._offer_check_out_after_open(opened, dialog.opened_item, working_path)

    def _open_imported_item(self, imported_path: str, item: Optional[CascadiaItem]):
        """Bring an item's interchange geometry into FreeCAD: import it, save it
        as a native document, and carry the PLM link across so a later Check In
        replaces the item's primary CAD model with the native file."""
        from .gui import qt

        file_name = os.path.basename(imported_path)
        doc = documents.import_file(imported_path)
        if doc is None:
            qt.error(f"FreeCAD could not import {file_name}.\n\nThe format may need its import workbench.")
            return None, imported_path

        native_path = os.path.join(os.path.dirname(imported_path), os.path.splitext(file_name)[0] + ".FCStd")
        working_path = imported_path
        if documents.save_as(doc, native_path):
            working_path = native_path
            self._logger.info(f"Imported {file_name} -> {os.path.basename(native_path)}")
        else:
            native_path = None
            self._logger.warning(f"Could not save imported {file_name} as a native document")

        if item is not None:
            link = DocumentLink(item_id=item.id, master_id=item.master_id, item_number=item.item_number,
                                revision=item.revision, state=item.state, design_id=item.design_id)
            try:
                self._links.write(doc, link)
                self._write_display_props(doc, item, eco_number=None)
                if native_path:
                    documents.save(doc)
            except Exception as ex:  # noqa: BLE001
                self._logger.warning(f"Could not write link onto the imported document: {ex}")
            entry = self._files.get_or_create_entry(working_path)
            entry.item_id = item.id
            entry.master_id = item.master_id
            entry.item_number = item.item_number
            entry.design_id = item.design_id
            self._files.update_entry(entry)
            self._files.refresh_local_hash(working_path)

        qt.info(f"Imported {file_name} and saved it as {os.path.basename(native_path)}.\n\n"
                "Edit as usual, then Check In — the FreeCAD file becomes this part's primary CAD model."
                if native_path else
                f"Imported {file_name}.\n\nSave it as a FreeCAD document, then Check In to make it this part's "
                "primary CAD model.")
        return doc, working_path

    def cmd_new_part(self) -> None:
        from .gui import qt
        from .gui.new_part_dialog import NewPartDialog

        if not self._require_connection():
            return
        doc = self._require_saved_doc()
        if doc is None:
            return
        if self._links.read(doc) is not None:
            qt.info("This document is already linked to a Cascadia item.\nUse Status to inspect or unlink it.")
            return

        local_path = documents.doc_path(doc)
        meta = self._metadata.extract_all(doc)
        suggested = meta.properties.get("Label") or os.path.splitext(os.path.basename(local_path))[0]

        dialog = NewPartDialog(self._api, self._catalog, self._logger, os.path.basename(local_path), suggested,
                               meta.material_name,
                               prefer_design_id=self.doc_state.design_id or self._config.config.last_used_design_id,
                               default_export_step=self._config.config.export_step_on_check_in,
                               default_thumbnail=self._config.config.upload_thumbnail_on_check_in)
        if dialog.exec() != _ACCEPTED:
            return
        design = dialog.selected_design
        target = dialog.selected_branch
        if design is None or target is None:
            return

        outcome = self._run_with_progress("New Part", lambda p, ct: self._workflows.ensure_design_context(design.id, ct))
        if not outcome.ok:
            return
        ctx = outcome.result
        on_branch = bool(target.branch_id) and target.branch_id != ctx.main_branch_id
        branch_id = target.branch_id if on_branch else None

        # Export derivatives before the async phase (FreeCAD API must stay on this thread).
        step_path = export.export_step(doc, self._logger) if dialog.export_step else None
        png_path = export.export_png(doc, self._logger) if dialog.upload_thumbnail else None
        structure = self._cad_structure(doc) if dialog.upload_file else None

        weight = f"{round(meta.mass_kg, 3)}" if meta.mass_kg is not None else None
        request = CreateItemRequest(
            item_type="Part", name=dialog.item_name, item_number=dialog.item_number, design_id=design.id,
            branch_id=branch_id,
            commit_message=f"Created from FreeCAD: {os.path.basename(local_path)}" if on_branch else None,
            part_type=dialog.part_type, material=dialog.material, weight=weight,
            weight_unit="kg" if weight else None)
        upload_file = dialog.upload_file
        mesh_quality = self._config.config.step_mesh_quality

        def work(progress, ct: CancellationToken):
            progress("Creating item…")
            created = self._api.create_item(request, ct)
            convert_job_id, warning = self._workflows.upload_new_part(
                created, branch_id, local_path, upload_file, step_path, png_path, structure, mesh_quality,
                progress, ct)
            return created, convert_job_id, warning

        outcome = self._run_with_progress("New Part", work)
        if not outcome.ok or outcome.result is None:
            return
        created, convert_job_id, warning = outcome.result

        self._link_new_item(doc, local_path, created, design.id, branch_id,
                            target.change_order_number if on_branch else None)

        self._config.remember_design_use(design.id)
        if convert_job_id:
            self._watch_convert_job(convert_job_id, created.item_number)
        self.refresh_status_bar()
        qt.info(f"Created {created.item_number} — {created.name}." + (chr(10) * 2 + warning if warning else ""))

    def _link_new_item(self, doc, path: str, created: CascadiaItem, design_id: str, branch_id: Optional[str],
                       eco_number: Optional[str]) -> DocumentLink:
        """A document's item was just created: write the link into the file and the cache."""
        link = self._new_link(created, design_id, branch_id)
        self._links.write(doc, link)
        self._write_display_props(doc, created, eco_number=eco_number)
        self._save_doc_silently(doc)

        entry = self._files.get_or_create_entry(path)
        entry.item_id = created.id
        entry.master_id = created.master_id
        entry.item_number = created.item_number
        entry.design_id = design_id
        entry.branch_id = branch_id
        self._files.update_entry(entry)
        self._files.refresh_local_hash(path)
        return link

    @staticmethod
    def _new_link(created: CascadiaItem, design_id: str, branch_id: Optional[str]) -> DocumentLink:
        return DocumentLink(item_id=created.id, master_id=created.master_id, item_number=created.item_number,
                            revision=created.revision, state=created.state, design_id=design_id, branch_id=branch_id)

    def cmd_link(self) -> None:
        from .gui import qt
        from .gui.link_dialog import LinkDialog

        if not self._require_connection():
            return
        doc = self._require_saved_doc()
        if doc is None:
            return
        existing = self._links.read(doc)
        if existing is not None:
            qt.info(f"Already linked to {existing.item_number or existing.item_id}.\nUse Status to unlink first.")
            return

        local_path = documents.doc_path(doc)
        dialog = LinkDialog(self._api, self._catalog, self._config, self._logger, os.path.basename(local_path),
                            prefer_design_id=self.doc_state.design_id or self._config.config.last_used_design_id)
        if dialog.exec() != _ACCEPTED or dialog.selected_item is None:
            return

        item = dialog.selected_item
        link = DocumentLink(item_id=item.id, master_id=item.master_id, item_number=item.item_number,
                            revision=item.revision, state=item.state, design_id=item.design_id)
        self._links.write(doc, link)
        if dialog.pull_properties:
            self._write_display_props(doc, item, eco_number=None)
        self._save_doc_silently(doc)

        entry = self._files.get_or_create_entry(local_path)
        entry.item_id = item.id
        entry.master_id = item.master_id
        entry.item_number = item.item_number
        entry.design_id = item.design_id
        self._files.update_entry(entry)
        self._files.refresh_local_hash(local_path)

        if item.design_id:
            self._config.remember_design_use(item.design_id)
        self.refresh_status_bar()
        qt.info(f"Linked to {item.item_number} — {item.name}.")

    def cmd_check_out(self) -> None:
        from .gui import qt
        from .gui.eco_guide_dialog import EcoGuideDialog

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        local_path = documents.doc_path(doc)
        entry = self._files.get_entry(local_path)
        if entry is not None and entry.checked_out_by_me:
            qt.info("Already checked out by you.")
            return

        # Pre-flight: where can this item be edited?
        def preflight(progress, ct):
            progress("Checking edit context…")
            edit_context = self._api.get_edit_context(link.item_id, ct)
            design_id = edit_context.design_id or link.design_id or ""
            design_ctx = self._workflows.ensure_design_context(design_id, ct) if design_id else None
            return edit_context, design_ctx

        outcome = self._run_with_progress("Check Out", preflight)
        if not outcome.ok or outcome.result is None:
            return
        edit_context, design_ctx = outcome.result

        if edit_context.checked_out_by:
            qt.info(f"Checked out by {edit_context.checked_out_by}.\nYou can still open the file read-only via Search.")
            return

        # Decide the branch (plan section 1.6).
        branch_id: Optional[str] = None
        change_order_id: Optional[str] = None
        eco_number: Optional[str] = None
        if link.branch_id:
            branch_id = link.branch_id  # the doc already rides a branch
        elif not edit_context.is_main_protected:
            branch_id = design_ctx.main_branch_id if design_ctx else None  # pre-release: edit main directly
        else:
            guide = EcoGuideDialog(self._api, self._logger, edit_context.design_id or link.design_id or "",
                                   link.item_number or "This item")
            if guide.exec() != _ACCEPTED:
                return
            change_order_id = guide.selected_change_order_id
            eco_number = guide.selected_change_order_number
            branch_id = guide.selected_workspace_branch_id

        if branch_id is None and change_order_id is None:
            qt.info("No editable branch available — pick a context or create a change order first.")
            return
        self._execute_check_out(doc, link, local_path, branch_id, change_order_id, eco_number)

    def _execute_check_out(self, doc, link: DocumentLink, local_path: str, branch_id: Optional[str],
                           change_order_id: Optional[str], eco_number: Optional[str]) -> bool:
        """Run the checkout protocol and apply the results to the document.
        Shared by the Check Out command and the post-open prompt."""
        from .gui import qt

        # Find out whether bytes will change before touching the local file: if
        # the document has unsaved edits they would be lost on reload.
        outcome = self._run_with_progress("Check Out", lambda p, ct: (p("Checking for updates…"),
                                                                     self._workflows.peek(link, local_path, ct))[1])
        if not outcome.ok or outcome.result is None:
            return False
        plan = outcome.result
        if plan.needs_download and not self._prepare_doc_for_update(doc, local_path):
            return False

        outcome = self._run_with_progress(
            "Check Out", lambda p, ct: self._workflows.check_out(link, local_path, branch_id or "", change_order_id,
                                                                 p, ct))
        if not outcome.ok or outcome.result is None:
            return False
        result = outcome.result
        new_link = result.link

        if result.downloaded_bytes:
            self._reload_doc(doc)
        elif result.needs_import:
            self._logger.info(f"Checked out {result.file_name} (interchange format) - local FreeCAD file kept")

        self._links.write(doc, new_link)
        display = CascadiaItem(revision=new_link.revision, state=new_link.state, item_number=new_link.item_number or "")
        self._write_display_props(doc, display, eco_number)
        self._save_doc_silently(doc)
        self._files.refresh_local_hash(local_path)

        # Remember the branch's label so the status line can name it.
        if new_link.branch_id:
            self._catalog.remember_branch_label(new_link.branch_id, eco_number or "workspace")
        if new_link.design_id:
            self._catalog.invalidate_branches(new_link.design_id)
            self._config.remember_design_use(new_link.design_id)
        self.refresh_status_bar()
        qt.info(f"Checked out {new_link.item_number}" + (f" on {eco_number}." if eco_number else "."))
        return True

    def _offer_check_out_after_open(self, doc, item: CascadiaItem, local_path: str) -> None:
        """After opening a part from the server, offer to check it out. On a
        released (protected) design that means picking a change order or
        workspace - otherwise the document just opens un-checked-out with no
        explanation, which looks like the add-in did nothing."""
        from .gui import qt
        from .gui.eco_guide_dialog import EcoGuideDialog

        link = self._links.read(doc)
        if link is None:
            return
        outcome = self._run_with_progress("Check Out", lambda p, ct: (p("Checking edit context…"),
                                                                     self._api.get_edit_context(link.item_id, ct))[1])
        if not outcome.ok or outcome.result is None:
            return
        edit_context: EditContext = outcome.result
        if edit_context.checked_out_by:
            qt.info(f"{item.item_number} is checked out by {edit_context.checked_out_by}.\n"
                    "You can review it, but not check it in.")
            return
        design_id = edit_context.design_id or item.design_id or ""

        if not edit_context.is_main_protected:
            if not qt.ask_yes_no(f"Check out {item.item_number} so you can edit and check it back in?"):
                return
            outcome = self._run_with_progress("Check Out", lambda p, ct: self._workflows.ensure_design_context(design_id, ct))
            if not outcome.ok or outcome.result is None or not outcome.result.main_branch_id:
                return
            self._execute_check_out(doc, link, local_path, outcome.result.main_branch_id, None, None)
            return

        guide = EcoGuideDialog(
            self._api, self._logger, design_id, item.item_number,
            header_override=f"{item.item_number} is on a released design, so it opened read-only in Cascadia terms "
                            "— nothing is checked out yet.\n\nTo edit it and check your changes back in, pick a "
                            "change order or a personal workspace below (or create one).")
        if guide.exec() != _ACCEPTED:
            return
        self._execute_check_out(doc, link, local_path, guide.selected_workspace_branch_id,
                                guide.selected_change_order_id, guide.selected_change_order_number)

    def cmd_check_in(self) -> None:
        from .gui import qt
        from .gui.check_in_dialog import CheckInDialog

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        local_path = documents.doc_path(doc)

        entry = self._files.get_entry(local_path)
        if not (entry and entry.checked_out_by_me):
            if not qt.ask_yes_no("This document isn't checked out by you (in this workspace).\nTry to check in anyway?",
                                 title="Check In"):
                return

        on_branch = bool(link.branch_id)
        context_label = (f"{link.item_number} · " + ("change branch" if on_branch else "main")
                         + f"\nFile: {os.path.basename(local_path)}")
        dialog = CheckInDialog(context_label, self._config.config.sync_properties_on_check_in,
                               self._config.config.export_step_on_check_in,
                               self._config.config.upload_thumbnail_on_check_in)
        if dialog.exec() != _ACCEPTED:
            return

        # FreeCAD-side work first, on the GUI thread: save + derivatives +
        # property push payload. Properties are written into the file BEFORE
        # upload so the vault copy carries them.
        if not self._save_doc_silently(doc):
            qt.error("FreeCAD could not save the document.")
            return
        changes = None
        if dialog.sync_props:
            changes = ps.build_push_changes(self._metadata.extract_all(doc), self._config.config.property_mappings)
        step_path = export.export_step(doc, self._logger) if dialog.export_step else None
        png_path = export.export_png(doc, self._logger) if dialog.upload_thumbnail else None

        options = CheckInOptions(commit_message=dialog.commit_message, upload_file=dialog.upload_file,
                                 property_changes=changes, step_file_path=step_path, thumbnail_path=png_path,
                                 keep_checked_out=dialog.keep_checked_out,
                                 mesh_quality=self._config.config.step_mesh_quality,
                                 structure=self._cad_structure(doc) if dialog.upload_file else None)

        outcome = self._run_with_progress("Check In", lambda p, ct: self._workflows.check_in(link, local_path, options, p, ct))
        if not outcome.ok or outcome.result is None:
            return
        result = outcome.result

        self._links.write(doc, result.updated_link)
        if result.updated_item is not None:
            self._write_display_props(doc, result.updated_item, eco_number=None)
        self._save_doc_silently(doc)
        self._files.refresh_local_hash(local_path)

        if result.convert_job_id:
            self._watch_convert_job(result.convert_job_id, result.updated_link.item_number or "")
        self.refresh_status_bar()
        qt.info(f"Checked in {result.updated_link.item_number}."
                + (" (still checked out)" if dialog.keep_checked_out else "")
                + (f"\n\n{os.path.basename(local_path)} is now this part's primary CAD model."
                   if result.became_primary_model else ""))

    def cmd_cancel_checkout(self) -> None:
        from .gui import qt

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        local_path = documents.doc_path(doc)

        locally_modified = self._files.is_locally_modified(local_path)
        if locally_modified:
            answer = qt.ask_yes_no_cancel(
                "Cancel the checkout?\n\nYes — discard local changes and restore the server copy.\n"
                "No — release the locks but keep the local file as-is.", title="Cancel Check Out")
            if answer == "cancel":
                return
            restore = answer == "yes"
        else:
            if not qt.ask_ok_cancel("Cancel the checkout and release the locks?", title="Cancel Check Out"):
                return
            restore = False

        if restore and not self._prepare_doc_for_update(doc, local_path):
            return
        outcome = self._run_with_progress(
            "Cancel Check Out", lambda p, ct: self._workflows.cancel_checkout(link, local_path, restore, p, ct))
        if not outcome.ok:
            return
        if restore:
            self._reload_doc(doc)
        self.refresh_doc_state()
        qt.info("Checkout cancelled.")

    def cmd_get_latest(self) -> None:
        from .gui import qt

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        local_path = documents.doc_path(doc)

        if os.path.exists(local_path) and self._files.is_locally_modified(local_path):
            if not qt.ask_yes_no("The local file has changes that were never checked in.\n"
                                 "Overwrite it with the latest server version?", title="Get Latest",
                                 default_yes=False):
                return

        outcome = self._run_with_progress("Get Latest", lambda p, ct: (p("Checking for updates…"),
                                                                      self._workflows.peek(link, local_path, ct))[1])
        if not outcome.ok or outcome.result is None:
            return
        plan = outcome.result
        if plan.needs_download and not self._prepare_doc_for_update(doc, local_path):
            return

        outcome = self._run_with_progress("Get Latest", lambda p, ct: self._workflows.get_latest(link, local_path, p, ct))
        if not outcome.ok or outcome.result is None:
            return
        latest, downloaded = outcome.result
        if downloaded:
            self._reload_doc(doc)
        if latest is not None:
            refreshed = DocumentLink(item_id=latest.id, master_id=latest.master_id, item_number=latest.item_number,
                                     revision=latest.revision, state=latest.state,
                                     design_id=latest.design_id or link.design_id, branch_id=link.branch_id)
            self._links.write(doc, refreshed)
            self._write_display_props(doc, latest, eco_number=None)
            self._save_doc_silently(doc)
            self._files.refresh_local_hash(local_path)
        self.refresh_doc_state()
        qt.info("Updated to the latest server version." if downloaded else "Already up to date.")

    def cmd_sync_properties(self) -> None:
        from .gui import qt
        from .gui.sync_properties_dialog import SyncPropertiesDialog

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        local_path = documents.doc_path(doc)
        meta = self._metadata.extract_all(doc)

        def load(progress, ct):
            progress("Loading item…")
            return self._api.get_item(link.item_id, ct), self._api.get_edit_context(link.item_id, ct)

        outcome = self._run_with_progress("Sync Properties", load)
        if not outcome.ok or outcome.result is None:
            return
        item, edit_context = outcome.result

        rows = ps.build_diff_rows(meta, item, link, self._config.config.property_mappings)
        dialog = SyncPropertiesDialog(f"{item.item_number} — {item.name}", rows)
        if dialog.exec() != _ACCEPTED:
            return

        push_rows = [r for r in rows if r.apply and r.direction == "push"]
        pull_rows = [r for r in rows if r.apply and r.direction == "pull"]

        if push_rows:
            changes = ps.changes_from_rows(push_rows)
            entry = self._files.get_entry(local_path)
            checked_out_by_me = bool(entry and entry.checked_out_by_me)
            branch_id = link.branch_id if checked_out_by_me else None
            if branch_id is None and edit_context.is_main_protected:
                qt.error("This item is under change control — check it out before pushing properties.")
                return
            outcome = self._run_with_progress(
                "Sync Properties",
                lambda p, ct: (p("Updating Cascadia…"),
                               self._api.update_item(item.id, branch_id, changes,
                                                     "Property sync from FreeCAD" if branch_id else None, ct))[1])
            if not outcome.ok:
                return
            updated = outcome.result
            if updated is not None:
                link.item_id = updated.id
                self._links.write(doc, link)

        if pull_rows:
            for row in pull_rows:
                self._metadata.set_property(doc, row.cad_property, row.plm_value or "")
            self._save_doc_silently(doc)
            self._files.refresh_local_hash(local_path)

        self.refresh_doc_state()
        n = len(push_rows) + len(pull_rows)
        qt.info(f"Synced {n} propert{'y' if n == 1 else 'ies'}.")

    def cmd_status(self) -> None:
        from .gui import qt
        from .gui.status_dialog import StatusDialog

        if not self._require_connection():
            return
        doc = self._require_saved_doc()
        if doc is None:
            return
        link = self._links.read(doc)
        if link is None:
            qt.info("This document is not linked to Cascadia yet.\nUse New Part or Link to connect it.")
            return
        local_path = documents.doc_path(doc)
        outcome = self._run_with_progress("Status", lambda p, ct: (p("Resolving…"),
                                                                  self._workflows.resolve(link, local_path, ct))[1])
        if not outcome.ok or outcome.result is None:
            return
        dialog = StatusDialog(self._api, outcome.result)
        dialog.exec()
        if dialog.unlink_requested:
            self._links.clear(doc)
            self._save_doc_silently(doc)
            self._files.remove_entry(local_path)
            self.refresh_doc_state()
            qt.info("Link removed.")

    def cmd_push(self) -> None:
        """Compare the assembly and its sub-assemblies with their items' BOMs, then write what the user picks."""
        from .gui import qt
        from .gui.push_dialog import PushDialog

        if not self._require_connection():
            return
        doc, link = self._require_linked_doc()
        if doc is None or link is None:
            return
        doc = self._load_fully(doc)
        if doc is None:
            qt.error("FreeCAD loaded only part of this document. Close it, open it from its own file, then Push again.")
            return

        tree = self._assemblies.read(doc)
        if tree.broken:
            # Their instances would silently drop out of the counts.
            names = "\n".join(f"• {c.detail or c.label}" for c in tree.broken[:10])
            qt.error("Some components could not be loaded, so the BOM would be incomplete:\n\n" + names
                     + "\n\nRestore or relink these files, reopen the assembly, then Push again.")
            return
        if not tree.components:
            qt.info("This assembly has no components yet.")
            return

        targets = self._push_targets(doc, link, tree)
        outcome = self._run_with_progress(
            "Push", lambda p, ct: self._bom_push.plan_tree([t.source for t in targets], p, ct))
        if not outcome.ok or outcome.result is None:
            return
        plans = outcome.result

        for target, plan in zip(targets, plans):
            if target.in_sync_with_vault and not plan.blocked_reason:
                target.structure = self._cad_structure(target.doc, target.source.tree)
        design_id = (plans[0].item.design_id if plans[0].item else None) or link.design_id
        offered = {r.new_item.key: r.new_item for p in plans for r in p.rows if r.new_item is not None}
        for new in offered.values():
            component = documents.find_document_by_path(new.file_path)
            if component is None or not design_id:
                new.problem = "Not in Cascadia yet. Open it and use New Part or Link."
            elif documents.is_modified(component):
                new.problem = "Not in Cascadia yet, and it has unsaved changes. Save it, then Push again."
        where = " · ".join(t for t in (self._catalog.get_design_code_cached(design_id),
                                       self._catalog.get_branch_label(link.branch_id) or "main") if t)
        dialog = PushDialog(plans, self._push_notes(targets), any(t.structure is not None for t in targets),
                            self._catalog, design_id, where)
        if dialog.exec() != _ACCEPTED:
            return

        # Somewhere else always means that design's main: nothing on another
        # design's change order is visible to this assembly.
        new_design_id = dialog.new_item_design_id or design_id or ""
        new_branch_id = link.branch_id if new_design_id == design_id else None
        sent: List[str] = []
        problems: List[str] = []
        convert_jobs: List[Tuple[str, str]] = []
        with qt.wait_cursor():
            new_parts = [self._prepare_new_part(n, new_design_id, new_branch_id) for n in offered.values()
                         if n.selected]
        cad = assembly_reader.cad_system()

        def work(progress, ct):
            for part in new_parts:
                ct.check()
                job_id = self._create_new_part(part, problems, progress, ct)
                if job_id and part.new.item is not None:
                    convert_jobs.append((job_id, part.new.item.item_number))
            problems.extend(self._bom_push.use_new_items(plans))
            for part in new_parts:
                if part.new.item is not None:
                    for target in targets:
                        set_link(target.source.tree.components, part.new.key,
                                 self._new_link(part.new.item, new_design_id, new_branch_id))
            self._bom_push.execute_tree(plans, progress, ct)
            for target, plan in zip(targets, plans):
                item = plan.result.item if plan.result is not None else None
                if target.structure is None or item is None:
                    continue
                ct.check()
                progress("Sending CAD structure…")
                if new_parts:  # it names the new items too
                    target.structure = build_structure_snapshot(target.source.tree, cad, _GENERATOR) \
                        or target.structure
                if self._workflows.push_structure(item, target.source.link, target.path, target.structure, ct):
                    sent.append(item.id)

        outcome = self._run_with_progress("Push", work)
        # Also after an error or a cancel: what was written stays written.
        for target, plan in zip(targets, plans):
            self._apply_pushed_item(target, plan)
        created = [p for p in new_parts if p.new.item is not None]
        for part in created:
            with documents.unmodified_stay_so():
                self._link_new_item(part.doc, part.new.file_path, part.new.item, new_design_id, new_branch_id, None)
        for job_id, number in convert_jobs:
            self._watch_convert_job(job_id, number)
        self.refresh_doc_state()

        results = [(p, p.result) for p in plans if p.result is not None]
        lines = []
        if created:
            lines.append("Created " + ", ".join(p.new.item.item_number for p in created) + ".")
        for plan, result in results:
            done = [f"{n} {word}" for n, word in ((result.added, "added"), (result.changed, "changed"),
                                                  (result.removed, "removed")) if n]
            if done:
                lines.append(f"BOM of {plan.link.item_number}: " + ", ".join(done) + ".")
        if not outcome.ok:
            if lines:
                qt.warning("Push stopped early. This was already written:\n\n" + "\n".join(lines))
            return
        message = "\n".join(lines) or "No BOM lines changed."
        if sent:
            message += "\nCAD structure sent." if len(targets) == 1 else \
                f"\nCAD structure sent for {len(sent)} file{'' if len(sent) == 1 else 's'}."
        left_out = sum(p.count(UNLINKED) + p.count(UNAVAILABLE) for p in plans)
        if left_out:
            message += f"\n{left_out} component{' was' if left_out == 1 else 's were'} left out."
        skipped = [p.title for p in plans if p.blocked_reason and not p.in_sync]
        if skipped:
            message += "\nNot pushed: " + ", ".join(skipped) + "."
        failures = [f if len(plans) == 1 else f"{p.link.item_number}: {f}" for p, r in results for f in r.failures]
        failures = problems + failures
        if any(documents.is_assembly(p.doc) for p in created):
            message += "\nPush again to send the BOMs of the new sub-assemblies."
        if failures:
            qt.warning(message + "\n\nNot written:\n" + "\n".join(f"• {f}" for f in failures[:15]))
        else:
            qt.info(message)

    def _prepare_new_part(self, new: NewItem, design_id: str, branch_id: Optional[str]) -> "_NewPart":
        """Everything FreeCAD has to say about a component that gets an item (GUI thread)."""
        found = documents.find_document_by_path(new.file_path)
        doc = self._load_fully(found) if found is not None else None
        if doc is None:
            return _NewPart(new, None)
        meta = self._metadata.extract_all(doc)
        weight = f"{round(meta.mass_kg, 3)}" if meta.mass_kg is not None else None
        config = self._config.config
        return _NewPart(
            new, doc,
            request=CreateItemRequest(
                item_type="Part", name=new.name, design_id=design_id, branch_id=branch_id,
                commit_message=f"Created from FreeCAD: {os.path.basename(new.file_path)}" if branch_id else None,
                part_type=new.part_type, material=meta.material_name, weight=weight,
                weight_unit="kg" if weight else None),
            # Two components may share a file name: each export needs its own folder.
            step_path=export.export_step(doc, self._logger, tempfile.mkdtemp(dir=cfg.get_temp_dir()))
            if config.export_step_on_check_in else None,
            structure=self._cad_structure(doc))

    def _create_new_part(self, part: "_NewPart", problems: List[str], progress, ct) -> Optional[str]:
        """Create one component's item and upload its file (worker thread). One
        that fails is reported; the others still go through."""
        new = part.new
        if part.doc is None or part.request is None:
            problems.append(f"{new.name}: FreeCAD loaded only part of this file. Open it and use New Part.")
            return None
        try:
            progress(f"Creating {new.name}…")
            new.item = self._api.create_item(part.request, ct)
            new.branch_id = part.request.branch_id
            job_id, warning = self._workflows.upload_new_part(
                new.item, new.branch_id, new.file_path, True, part.step_path, None, part.structure,
                self._config.config.step_mesh_quality, progress, ct)
            if warning:
                problems.append(f"{new.item.item_number}: {warning}")
            return job_id
        except CascadiaApiError as ex:
            if is_fatal(ex):
                raise
            problems.append(f"{new.name}: {ex.message}" if new.item is None else
                            f"{new.item.item_number} was created, but its file was not uploaded "
                            f"({ex.message}). Use Check In on it.")
            return None

    @staticmethod
    def _load_fully(doc):
        """``documents.load_fully`` without the check-in prompt its close would trigger."""
        from . import workbench

        before = workbench.suppress_close_prompt
        workbench.suppress_close_prompt = True
        try:
            return documents.load_fully(doc)
        finally:
            workbench.suppress_close_prompt = before

    def _push_targets(self, doc, link: DocumentLink, tree: AssemblyTree) -> List["_PushTarget"]:
        """The assembly, then every linked sub-assembly below it, each before
        the ones it contains."""
        from .gui import qt

        ordered: List[_PushTarget] = []  # children first; reversed at the end
        seen = {os.path.normcase(os.path.abspath(documents.doc_path(doc)))}

        def visit(doc, link: DocumentLink, tree: AssemblyTree, problem: Optional[str]) -> None:
            for c in flatten_components(tree.components):
                key = os.path.normcase(os.path.abspath(c.file_path)) if c.file_path else None
                sub = documents.find_document_by_path(c.file_path) if c.file_path else None
                if sub is None or key in seen or not documents.is_assembly(sub):
                    continue
                seen.add(key)
                sub_problem = None
                if c.link is not None:
                    full = self._load_fully(sub)
                    if full is None:
                        sub_problem = "FreeCAD loaded only part of this file. Open it on its own and Push from there."
                    sub = full or sub
                sub_tree = self._assemblies.read(sub)
                if sub_tree.broken and sub_problem is None:
                    sub_problem = "Some of its components could not be loaded, so its BOM would be incomplete."
                # Without an item it has no BOM, but what it contains may have one.
                visit(sub, c.link, sub_tree, sub_problem)
            if link is not None and tree.components:
                ordered.append(self._push_target(doc, link, tree, problem))

        with qt.wait_cursor():
            visit(doc, link, tree, None)
        return ordered[::-1]

    def _push_target(self, doc, link: DocumentLink, tree: AssemblyTree, problem: Optional[str]) -> "_PushTarget":
        path = documents.doc_path(doc)
        entry = self._files.get_entry(path)
        was_dirty = documents.is_modified(doc)
        return _PushTarget(
            doc=doc, path=path, was_dirty=was_dirty,
            source=PushSource(link, tree, bool(entry and entry.checked_out_by_me), problem),
            # The stored structure must describe the vault's bytes, not newer local work.
            in_sync_with_vault=bool(entry and entry.server_file_id and not was_dirty
                                    and not self._files.is_locally_modified(path)))

    def _apply_pushed_item(self, target: "_PushTarget", plan: BomPlan) -> None:
        """The save gave the branch its own row: the document and the cache must name it."""
        link, item = target.source.link, plan.result.item if plan.result is not None else None
        if item is None or item.id == link.item_id:
            return
        link.item_id = item.id
        if target.was_dirty:  # never save the user's unsaved work for them
            self._links.write(target.doc, link)
        else:
            with documents.unmodified_stay_so():
                self._links.write(target.doc, link)
                saved = self._save_doc_silently(target.doc)
            if not saved:
                documents.set_modified(target.doc, True)
            elif target.in_sync_with_vault:
                self._files.refresh_local_hash(target.path)
        entry = self._files.get_entry(target.path)
        if entry is not None:
            entry.item_id = item.id
            self._files.update_entry(entry)

    @staticmethod
    def _push_notes(targets: List["_PushTarget"]) -> List[str]:
        notes = []
        local = [c for t in targets for c in t.source.tree.local_parts]
        if local:
            names = ", ".join(c.label for c in local[:5]) + (", …" if len(local) > 5 else "")
            notes.append(f"Modelled inside an assembly file, so not on the BOM: {names}. "
                         "Move a part to its own file to give it an item.")
        differs = [t.source.tree.file_name for t in targets if not t.in_sync_with_vault]
        if differs:
            names = ", ".join(differs[:5]) + (", …" if len(differs) > 5 else "")
            notes.append(f"Differs from the vault, so the CAD structure goes with the next Check In: {names}.")
        return notes

    def _cad_structure(self, doc, tree: Optional[AssemblyTree] = None) -> Optional[Dict[str, Any]]:
        """The structure snapshot of an assembly document; None for a part.
        Best-effort: it must never stop a check-in."""
        if not documents.is_assembly(doc):
            return None
        try:
            return build_structure_snapshot(tree or self._assemblies.read(doc), assembly_reader.cad_system(),
                                            _GENERATOR)
        except Exception as ex:  # noqa: BLE001
            self._logger.error("Could not read the assembly structure", ex)
            return None

    # ------------------------------------------------------------------
    # Document events (wired by the workbench's document observer)
    # ------------------------------------------------------------------

    def on_doc_changed(self) -> None:
        self.refresh_doc_state()

    def on_document_saved(self, doc, file_name: str) -> None:
        self.refresh_doc_state()
        if not (self._config.config.auto_sync_on_save and self.is_connected):
            return
        try:
            link = self._links.read(doc)
            entry = self._files.get_entry(file_name) if file_name else None
            if link is None or not (entry and entry.checked_out_by_me and link.branch_id):
                return
            changes = ps.build_push_changes(self._metadata.extract_all(doc), self._config.config.property_mappings)
            if not changes:
                return
            from .gui.async_task import run_in_background

            def work():
                return self._api.update_item(link.item_id, link.branch_id, changes, "Auto-sync on save from FreeCAD")

            def done(updated, error):
                if error is not None:
                    self._logger.warning(f"Auto-sync on save failed: {error}")
                else:
                    self._logger.info(f"Auto-synced properties for {link.item_number}")

            run_in_background(None, work, done)
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"Auto-sync on save skipped: {ex}")

    def on_document_closing(self, doc) -> None:
        """FreeCAD is about to drop the document: offer to check a held file back in."""
        from .gui import qt

        file_name = documents.doc_path(doc)
        if not file_name or not self._config.config.check_in_prompt_on_close or not self.is_connected:
            return
        try:
            entry = self._files.get_entry(file_name)
            if not (entry and entry.checked_out_by_me):
                return
            if not qt.ask_yes_no(f"{os.path.basename(file_name)} is still checked out in Cascadia.\nCheck it in now?"):
                return
            link = DocumentLink(item_id=entry.item_id, master_id=entry.master_id, item_number=entry.item_number,
                                design_id=entry.design_id, branch_id=entry.branch_id, file_id=entry.server_file_id)
            options = CheckInOptions(commit_message="Checked in on close from FreeCAD", upload_file=True,
                                     mesh_quality=self._config.config.step_mesh_quality,
                                     # The bytes on disk are what goes up: skip it when unsaved edits differ.
                                     structure=None if documents.is_modified(doc) else self._cad_structure(doc))
            self._run_with_progress("Check In", lambda p, ct: self._workflows.check_in(link, file_name, options, p, ct))
        except Exception as ex:  # noqa: BLE001
            self._logger.error("Check-in-on-close failed", ex)
        finally:
            self._last_doc_state_refresh = 0.0

    # ------------------------------------------------------------------
    # Property helpers
    # ------------------------------------------------------------------

    def _write_display_props(self, doc, item: CascadiaItem, eco_number: Optional[str]) -> None:
        """Write user-facing Revision/State/PartNo values per the configured names."""
        names = self._config.config.property_names
        if names.get("revision"):
            self._metadata.set_property(doc, names["revision"], item.display_revision(eco_number))
        if names.get("state") and item.state:
            self._metadata.set_property(doc, names["state"], item.state)
        if names.get("itemNumber") and item.item_number:
            self._metadata.set_property(doc, names["itemNumber"], item.item_number)

    # ------------------------------------------------------------------
    # FreeCAD helpers (GUI thread only)
    # ------------------------------------------------------------------

    def _require_connection(self) -> bool:
        from .gui import qt

        if self.is_connected:
            return True
        if qt.ask_yes_no("Not connected to Cascadia.\nConnect now?"):
            self.cmd_connect()
        return self.is_connected

    def _require_saved_doc(self):
        from .gui import qt

        doc = documents.active_document()
        if doc is None:
            qt.info("Open a document first.")
            return None
        if not documents.doc_path(doc):
            qt.info("Save the document locally before using Cascadia commands.")
            return None
        return doc

    def _require_linked_doc(self) -> Tuple[Any, Optional[DocumentLink]]:
        from .gui import qt

        doc = self._require_saved_doc()
        if doc is None:
            return None, None
        link = self._links.read(doc)
        if link is None:
            qt.info("This document is not linked to Cascadia yet.\nUse New Part or Link first.")
            return None, None
        return doc, link

    def _save_doc_silently(self, doc) -> bool:
        ok = documents.save(doc)
        if not ok:
            self._logger.warning("Document save failed")
        return ok

    def _open_doc(self, path: str):
        from .gui import qt

        existing = documents.find_document_by_path(path)
        if existing is not None:
            documents.reload(existing)
            documents._activate(existing)
            return existing
        doc = documents.open_document(path)
        if doc is None:
            qt.error("FreeCAD could not open the file.")
        return doc

    def _prepare_doc_for_update(self, doc, local_path: str) -> bool:
        """The local file is about to be replaced and the document reloaded;
        unsaved edits would be lost. Ask: save / discard / cancel."""
        from .gui import qt

        if not documents.is_modified(doc):
            return True
        answer = qt.ask_yes_no_cancel(
            f"{os.path.basename(local_path)} has unsaved changes and will be reloaded from the server version.\n\n"
            "Yes — save first, then update\nNo — discard changes and update\nCancel — leave it alone",
            icon="warning")
        if answer == "cancel":
            return False
        if answer == "yes" and not self._save_doc_silently(doc):
            return False
        return True

    def _reload_doc(self, doc) -> None:
        if not documents.reload(doc):
            self._logger.warning("Document reload failed - close and reopen manually")

    def _watch_convert_job(self, job_id: str, item_number: str) -> None:
        def run():
            job = self._workflows.poll_job(job_id, 12 * 60)
            if job is not None and job.status == "completed":
                self._logger.info(f"3D viewer conversion finished for {item_number}")
            else:
                self._logger.warning(f"3D viewer conversion for {item_number}: "
                                     f"{job.status if job else 'timed out'} {job.error if job else ''}")

        threading.Thread(target=run, name="CascadiaConvertWatch", daemon=True).start()

    # ------------------------------------------------------------------
    # Dialog helpers
    # ------------------------------------------------------------------

    def _run_with_progress(self, title: str, operation):
        from .gui import qt
        from .gui.progress import run_with_progress

        outcome = run_with_progress(title, operation)
        if outcome.error is not None:
            self._logger.error(f"{title} failed", outcome.error)
            qt.error(self._friendly_message(outcome.error))
        return outcome

    def _friendly_message(self, ex: BaseException) -> str:
        """Cascadia error codes -> plain-language guidance (plan section 1.15)."""
        if isinstance(ex, PermissionError):
            return f"The local file could not be replaced (permission denied).\n\n{ex}"
        if isinstance(ex, CascadiaApiError):
            if ex.code == "AUTH_REQUIRED" or ex.is_auth_failure:
                self.is_connected = False
                return "Your Cascadia session is no longer valid — use Connect to sign in again."
            if ex.code == "BRANCH_PROTECTED":
                return ("This design has released items — changes must go through a change order. "
                        "Use Check Out and pick an ECO.")
            if ex.code == "RESOURCE_LOCKED":
                return f"Locked by another user.\n\n{ex.message}"
            if ex.code == "SIGNATURE_REQUIRED":
                return "This step requires a digital signature — please continue in the Cascadia web app."
            return ex.message
        return str(ex)


# Who built a CAD structure snapshot.
_GENERATOR = f"cascadia-freecad-connector/{cfg.ADDON_VERSION}"

# QDialog.DialogCode.Accepted == 1 in both PySide2 and PySide6; keep the gui import lazy.
_ACCEPTED = 1
