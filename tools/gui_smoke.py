"""In-app GUI smoke test. Run with the FreeCAD GUI executable (the workbench must be installed):

    & "C:\\Program Files\\FreeCAD 1.1\\bin\\FreeCAD.exe" tools\\gui_smoke.py

Activates the Cascadia workbench, checks every command is registered, links a
scratch document, refreshes doc state / status label, instantiates every
dialog (show + close, never exec) and runs a progress operation. Writes
%TEMP%\\CascadiaFreeCAD\\gui_smoke.log ending in "GUI SMOKE OK" or
"GUI SMOKE FAILED", then closes FreeCAD.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import traceback

LOG_DIR = os.path.join(tempfile.gettempdir(), "CascadiaFreeCAD")
os.makedirs(LOG_DIR, exist_ok=True)
LOG = os.path.join(LOG_DIR, "gui_smoke.log")
_lines = []


def log(msg: str) -> None:
    _lines.append(msg)
    with open(LOG, "w", encoding="utf-8") as f:
        f.write("\n".join(_lines) + "\n")
    try:
        import FreeCAD

        FreeCAD.Console.PrintMessage(f"[gui_smoke] {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def run() -> bool:
    import FreeCAD as App
    import FreeCADGui as Gui
    from PySide import QtCore, QtWidgets

    app = QtWidgets.QApplication.instance()

    def pump(ms: int = 150) -> None:
        end = time.monotonic() + ms / 1000.0
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    log("activating workbench")
    assert "CascadiaWorkbench" in Gui.listWorkbenches(), Gui.listWorkbenches().keys()
    Gui.activateWorkbench("CascadiaWorkbench")
    pump(300)

    from cascadia_plm import config as cfg
    from cascadia_plm import workbench as wb

    cmds = Gui.listCommands()
    expected = [c for _, group in cfg.TOOLBAR_GROUPS for c in group]
    missing = [c for c in expected if c not in cmds]
    assert not missing, f"missing commands: {missing}"
    log(f"commands registered: {len(expected)}")

    controller = wb.get_controller()
    assert wb._status_label is not None, "status label not installed"
    # A stored credential + reachable server means auto-connect may succeed in
    # the background; let it settle, then start the checks from a known state.
    pump(2000)
    controller.is_connected = False
    controller.signed_in_as = None
    controller._api.clear_api_key()
    controller.refresh_status_bar()
    pump(100)
    log(f"status label: {wb._status_label.text()!r}")

    # Scratch document with a PLM link -> doc state + status line
    from cascadia_plm.plm.document_link import DocumentLink
    from cascadia_plm.freecad_bridge import documents

    tmp = tempfile.mkdtemp(prefix="cascadia-gui-")
    doc = App.newDocument("SmokePart")
    box = doc.addObject("Part::Box", "Box")
    doc.recompute()
    path = os.path.join(tmp, "SmokePart.FCStd")
    assert documents.save_as(doc, path)
    controller._links.write(doc, DocumentLink(item_id="wc-1", master_id="m-1", item_number="PN-SMOKE", state="Draft",
                                              design_id="d-1", branch_id="b-1"))
    controller.refresh_status_bar()
    pump(100)
    st = controller.doc_state
    assert st.has_doc and st.is_saved and st.is_linked and not st.checked_out_by_me, st
    log(f"doc state ok: {st.status_line!r}")
    assert wb._status_label.text() == "Cascadia: not connected"  # not connected wins over link info

    # IsActive rules without a connection: only Connect / Settings enabled
    assert Gui.Command.get(cfg.CMD_CONNECT).isActive()
    assert Gui.Command.get(cfg.CMD_SETTINGS).isActive()
    assert not Gui.Command.get(cfg.CMD_CHECK_IN).isActive()
    controller.is_connected = True
    controller.refresh_status_bar()
    pump(50)
    log(f"status line connected: {wb._status_label.text()!r}")
    assert "PN-SMOKE" in wb._status_label.text() and "not checked out" in wb._status_label.text()
    assert Gui.Command.get(cfg.CMD_CHECK_OUT).isActive()
    assert not Gui.Command.get(cfg.CMD_CHECK_IN).isActive()
    assert Gui.Command.get(cfg.CMD_SYNC_PROPERTIES).isActive()
    log("enable rules ok")

    # Metadata extraction on the live doc
    meta = controller._metadata.extract_all(doc)
    assert meta.properties.get("Label") == "SmokePart" and meta.document_type == "Part"
    png = __import__("cascadia_plm.freecad_bridge.export", fromlist=["export_png"]).export_png(doc, controller._logger, tmp)
    log(f"png export: {png}")
    assert png and os.path.getsize(png) > 0

    # Successful Connect end-to-end (the path that once crashed FreeCAD): an
    # in-process stub answers /auth/permissions; the modal dialog is driven
    # from a timer; afterwards the event loop must survive (deleteLater /
    # wrapper-lifetime hazards show up here, not inside cmd_connect).
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    ROUTES = {
        ("GET", "/api/v1/auth/permissions"): (200, {"data": {"user": {"id": "u1", "email": "smoke@example"},
                                                            "roles": [], "permissions": {"parts": ["create", "read", "update"]}}}),
        ("GET", "/api/v1/programs"): (200, {"data": {"programs": [{"id": "p1", "code": "PGM", "name": "Program"}]}}),
        ("GET", "/api/v1/designs"): (200, {"data": {"designs": [{"id": "d1", "code": "TDJ", "name": "Robot",
                                                                  "programId": "p1", "designType": "Engineering"}]}}),
        ("GET", "/api/v1/designs/d1/branches"): (200, {"data": {"branches": [{"id": "main1", "name": "main",
                                                                              "branchType": "main", "designId": "d1"}]}}),
        ("GET", "/api/v1/designs/d1/status"): (200, {"data": {"protection": {"isMainBranchProtected": False},
                                                              "branchOptions": {"canEditMainDirectly": True}}}),
        ("GET", "/api/v1/change-orders"): (200, {"data": {"changeOrders": []}}),
        ("GET", "/api/v1/change-orders/editable"): (200, {"data": {"changeOrders": []}}),
        ("POST", "/api/v1/items"): (201, {"data": {"item": {"id": "i1", "masterId": "m1", "itemNumber": "PN-SMOKE-1",
                                                           "name": "Smoke", "revision": "-", "state": "Draft",
                                                           "designId": "d1", "itemType": "Part"}}}),
        ("POST", "/api/v1/items/i1/files/upload"): (201, {"data": {"files": [{"id": "f1", "fileName": "SmokePart.FCStd",
                                                                              "isLatestVersion": True, "fileVersion": 1}]}}),
        # The real server answered exactly this when RabbitMQ was down (conversion queue unreachable).
        ("POST", "/api/v1/files/f1/convert"): (500, {"error": {"code": "DB_QUERY_FAILED",
                                                              "message": "Database operation failed"}}),
    }

    sent_json = []

    class _Stub(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            path = self.path.split("?", 1)[0]
            if (self.headers.get("Content-Type") or "").startswith("application/json"):
                sent_json.append((self.command, path, json.loads(body or b"{}")))
            status, payload = ROUTES.get((self.command, path), (404, {"error": {"code": "NOT_FOUND", "message": path}}))
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = _handle

    httpd = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    stub_base = f"http://127.0.0.1:{httpd.server_port}"
    from cascadia_plm.plm.credential_store import CredentialStore

    controller._credentials = CredentialStore(fallback_dir=tempfile.mkdtemp(prefix="cascadia-cred-"), force_file=True)
    controller.is_connected = False

    def drive_connect():
        from cascadia_plm.gui.connect_dialog import ConnectDialog
        dlgs = [w for w in app.topLevelWidgets() if isinstance(w, ConnectDialog) and w.isVisible()]
        if not dlgs:
            QtCore.QTimer.singleShot(100, drive_connect)
            return
        d = dlgs[0]
        d._server.setText(stub_base)
        d._tabs.setCurrentIndex(1)
        d._api_key.setText("csc_" + "b" * 40)
        d._connect_btn.click()

    QtCore.QTimer.singleShot(300, drive_connect)
    controller.cmd_connect()
    assert controller.is_connected and controller.signed_in_as == "smoke@example", controller.signed_in_as
    pump(2500)  # crash window: event loop after the modal dialog returned
    log("connect success path ok (event loop survived)")

    # New Part end-to-end against the stub on an unlinked document. The convert
    # step fails like the real server without RabbitMQ - the command must still
    # link the document and report the skipped conversion.
    controller._links.clear(doc)
    documents.save(doc)
    controller.refresh_status_bar()
    seen_boxes = []

    def auto_accept_boxes():
        for w in app.topLevelWidgets():
            if isinstance(w, QtWidgets.QMessageBox) and w.isVisible():
                seen_boxes.append(w.text())
                w.accept()

    box_timer = QtCore.QTimer()
    box_timer.timeout.connect(auto_accept_boxes)
    box_timer.start(100)

    def drive_new_part():
        from cascadia_plm.gui.new_part_dialog import NewPartDialog
        dlgs = [w for w in app.topLevelWidgets() if isinstance(w, NewPartDialog) and w.isVisible()]
        if not dlgs or dlgs[0]._branch.count() == 0:
            QtCore.QTimer.singleShot(100, drive_new_part)
            return
        d = dlgs[0]
        d._name.setText("Smoke part")
        d._export_step.setChecked(True)
        d._thumbnail.setChecked(True)
        d._on_create()

    QtCore.QTimer.singleShot(300, drive_new_part)
    controller.cmd_new_part()
    pump(500)
    box_timer.stop()
    link_after = controller._links.read(doc)
    assert link_after is not None and link_after.item_id == "i1", link_after
    assert any("Created PN-SMOKE-1" in t and "conversion could not be queued" in t for t in seen_boxes), seen_boxes
    log("new part ok (linked despite failed convert; warning reported)")

    # Push end-to-end: a real assembly with one linked and one unlinked
    # component, against a BOM that also has a line CAD knows nothing about.
    other = App.newDocument("SmokeOther")
    other.addObject("Part::Box", "Box")
    other.recompute()
    assert documents.save_as(other, os.path.join(tmp, "SmokeOther.FCStd"))
    asm_doc = App.newDocument("SmokeAsm")
    assert documents.save_as(asm_doc, os.path.join(tmp, "SmokeAsm.FCStd"))
    asm = asm_doc.addObject("Assembly::AssemblyObject", "Assembly")
    for target, n in ((box, 3), (other.Box, 0)):
        lk = asm.newObject("App::Link", "Link")
        lk.LinkedObject = target
        if n:
            lk.ElementCount = n
    sub_doc = App.newDocument("SmokeSub")
    assert documents.save_as(sub_doc, os.path.join(tmp, "SmokeSub.FCStd"))
    sub_asm = sub_doc.addObject("Assembly::AssemblyObject", "Assembly")
    sub_asm.newObject("App::Link", "Link").LinkedObject = box
    sub_doc.addObject("Part::Box", "Loose")
    sub_doc.recompute()
    controller._links.write(sub_doc, DocumentLink(item_id="s1", master_id="ms1", item_number="PN-SUB", design_id="d1",
                                                  branch_id="b1"))
    assert documents.save(sub_doc)
    sub_path = sub_doc.FileName
    asm.newObject("App::Link", "Link").LinkedObject = sub_asm
    asm_doc.recompute()
    controller._links.write(asm_doc, DocumentLink(item_id="a1", master_id="ma1", item_number="PN-ASM", design_id="d1"))
    assert documents.save(asm_doc)
    # Reopen: FreeCAD now loads the sub-assembly only partially, as in real use.
    asm_path = asm_doc.FileName
    wb.suppress_close_prompt = True
    App.closeDocument("SmokeAsm")
    App.closeDocument("SmokeSub")
    wb.suppress_close_prompt = False
    asm_doc = App.openDocument(asm_path)
    assert App.getDocument("SmokeSub").Partial
    controller._files.get_or_create_entry(sub_path).checked_out_by_me = True
    documents._activate(asm_doc)
    part_json = {"id": "i1", "masterId": "m1", "itemNumber": "PN-SMOKE-1", "name": "Smoke", "designId": "d1"}
    glue_json = {"id": "g1", "masterId": "mg1", "itemNumber": "PN-GLUE", "name": "Glue", "designId": "d1"}
    sub_json = {"id": "s1", "masterId": "ms1", "itemNumber": "PN-SUB", "name": "Sub", "designId": "d1"}
    ROUTES.update({
        ("GET", "/api/v1/items/a1"): (200, {"data": {"item": {"id": "a1", "masterId": "ma1", "itemNumber": "PN-ASM",
                                                              "name": "Assembly", "designId": "d1"}}}),
        ("GET", "/api/v1/items/a1/edit-context"): (200, {"data": {"editContext": {"isMainProtected": False}}}),
        ("GET", "/api/v1/items/a1/relationships"): (200, {"data": {"relationships": [
            {"id": "r1", "targetId": "g1", "quantity": "1", "findNumber": 1, "targetItem": glue_json}]}}),
        ("GET", "/api/v1/items/i1/at-context"): (200, {"data": {"item": part_json, "existsAtContext": True}}),
        ("POST", "/api/v1/relationships/batch-create"): (201, {"data": {"created": 1, "skipped": 0, "errors": []}}),
        # The sub-assembly is checked out on a branch; its first save gives it a new row there.
        ("GET", "/api/v1/items/s1"): (200, {"data": {"item": sub_json}}),
        ("GET", "/api/v1/items/s1/at-context"): (200, {"data": {"item": sub_json, "existsAtContext": True}}),
        ("GET", "/api/v1/items/s1/relationships"): (200, {"data": {"relationships": []}}),
        ("PUT", "/api/v1/items/s1"): (200, {"data": {"item": {**sub_json, "id": "s2"}}}),
        ("GET", "/api/v1/items/s2/relationships"): (200, {"data": {"relationships": []}}),
    })
    controller.refresh_status_bar()
    pump(100)
    assert Gui.Command.get(cfg.CMD_PUSH).isActive()
    seen_boxes.clear()
    seen_rows = []

    def drive_push():
        from cascadia_plm.gui.push_dialog import PushDialog
        dlgs = [w for w in app.topLevelWidgets() if isinstance(w, PushDialog) and w.isVisible()]
        if not dlgs:
            QtCore.QTimer.singleShot(100, drive_push)
            return
        d = dlgs[0]
        for i in range(d._tree.topLevelItemCount()):
            node = d._tree.topLevelItem(i)
            for it in [node] + [node.child(k) for k in range(node.childCount())]:
                seen_rows.append([it.text(c) for c in range(5)])
        d.grab().save(os.path.join(LOG_DIR, "push_dialog.png"))
        assert d._push_btn.text() == "Push 3 changes", d._push_btn.text()
        d._push_btn.click()

    box_timer.start(100)
    QtCore.QTimer.singleShot(300, drive_push)
    controller.cmd_push()
    pump(300)
    box_timer.stop()
    assert seen_rows == [["", "PN-ASM", "Assembly", "", ""],
                         ["Create item", "", "SmokeOther", "", "1"], ["Add", "PN-SMOKE-1", "Smoke", "", "3"],
                         ["Add", "PN-SUB", "Sub", "", "1"], ["Remove", "PN-GLUE", "Glue", "1", ""],
                         ["", "PN-SUB", "Sub", "", ""], ["Add", "PN-SMOKE-1", "Smoke", "", "1"]], seen_rows
    assert any("BOM of PN-ASM: 1 added" in t and "BOM of PN-SUB: 1 added" in t and "1 component was left out" in t
               for t in seen_boxes), seen_boxes
    assert App.ActiveDocument.Name == "SmokeAsm" and not documents.is_modified(asm_doc)
    wb.suppress_close_prompt = True
    App.closeDocument("SmokeAsm")
    App.closeDocument("SmokeSub")
    pump(500)  # FreeCAD finishes closing from the event loop, by name: it would take a reopened one along
    assert controller._links.read(App.openDocument(sub_path)).item_id == "s2"  # saved, although it was partial
    App.closeDocument("SmokeSub")
    pump(500)
    log("push ok (tree preview, writes, summary, sub-assembly saved)")

    # Again, now ticking the component without an item: it is created, uploaded, linked and added.
    other_json = {"id": "o1", "masterId": "mo1", "itemNumber": "PN-OTHER", "name": "SmokeOther", "designId": "d1",
                  "revision": "-", "state": "Draft", "itemType": "Part"}
    ROUTES.update({
        ("GET", "/api/v1/items/s2"): (200, {"data": {"item": {**sub_json, "id": "s2"}}}),
        ("GET", "/api/v1/items/s2/at-context"): (200, {"data": {"item": {**sub_json, "id": "s2"},
                                                               "existsAtContext": True}}),
        ("PUT", "/api/v1/items/s2"): (200, {"data": {"item": {**sub_json, "id": "s2"}}}),
        ("POST", "/api/v1/items"): (201, {"data": {"item": other_json}}),
        ("POST", "/api/v1/items/o1/files/upload"): (201, {"data": {"files": [
            {"id": "f9", "fileName": "SmokeOther.FCStd", "isLatestVersion": True, "fileVersion": 1}]}}),
    })
    assert documents.save(other)
    asm_doc = App.openDocument(asm_path)
    documents._activate(asm_doc)
    wb.suppress_close_prompt = False
    sent_json.clear()
    seen_boxes.clear()

    def drive_create():
        dlgs = [w for w in app.topLevelWidgets() if type(w).__name__ == "PushDialog" and w.isVisible()]
        if not dlgs or dlgs[0]._place.count() != 1 + len(dlgs[0]._designs):
            QtCore.QTimer.singleShot(100, drive_create)
            return
        d = dlgs[0]
        cell, row = next((c, r) for c, r in d._cells if r.new_item is not None)
        assert cell.checkState(0) == QtCore.Qt.CheckState.Unchecked and not d._place.isEnabled()
        cell.setCheckState(0, QtCore.Qt.CheckState.Checked)
        picker = d._types[row.new_item.key][0]
        assert picker.isEnabled() and d._place.isEnabled()
        picker.setCurrentText("Purchase")
        d.grab().save(os.path.join(LOG_DIR, "push_create_dialog.png"))
        seen_rows.append(d._push_btn.text())
        d._push_btn.click()

    box_timer.start(100)
    QtCore.QTimer.singleShot(300, drive_create)
    controller.cmd_push()
    pump(300)
    box_timer.stop()
    assert seen_rows[-1].startswith("Create 1 item and push "), seen_rows[-1]
    created = [b for m, p, b in sent_json if (m, p) == ("POST", "/api/v1/items")]
    assert len(created) == 1 and created[0]["partType"] == "Purchase" and created[0]["designId"] == "d1", created
    added = [r["targetId"] for m, p, b in sent_json if p.endswith("/batch-create") for r in b["relationships"]]
    assert "o1" in added, added
    assert any("Created PN-OTHER" in t and "left out" not in t for t in seen_boxes), seen_boxes
    assert controller._links.read(App.getDocument("SmokeOther")).item_number == "PN-OTHER"
    log("push ok (creates an item on request, links its file, adds it to the BOM)")
    wb.suppress_close_prompt = True
    App.closeDocument("SmokeAsm")
    App.closeDocument("SmokeSub")
    pump(500)
    wb.suppress_close_prompt = False
    httpd.shutdown()
    controller._config.config.cascadia_url = "http://127.0.0.1:9"

    # Dialogs: construct + show + close. Background loads hit an unreachable
    # server and must surface as status text, never as exceptions.
    from cascadia_plm.gui.connect_dialog import ConnectDialog
    from cascadia_plm.gui.settings_dialog import SettingsDialog
    from cascadia_plm.gui.search_dialog import SearchDialog
    from cascadia_plm.gui.link_dialog import LinkDialog
    from cascadia_plm.gui.new_part_dialog import NewPartDialog
    from cascadia_plm.gui.new_eco_dialog import NewEcoDialog
    from cascadia_plm.gui.eco_guide_dialog import EcoGuideDialog
    from cascadia_plm.gui.check_in_dialog import CheckInDialog
    from cascadia_plm.gui.sync_properties_dialog import SyncPropertiesDialog
    from cascadia_plm.gui.push_dialog import PushDialog
    from cascadia_plm.gui.status_dialog import StatusDialog
    from cascadia_plm.gui.text_prompt import TextPromptDialog
    from cascadia_plm.plm.bom_push import BomPlan, BomRow
    from cascadia_plm.plm.models import CascadiaItem, EditContext, VaultFile
    from cascadia_plm.plm.pdm_workflows import ResolvedDocument
    from cascadia_plm.plm import property_sync as ps

    c = controller
    c._api.set_server("http://127.0.0.1:9")  # unreachable on purpose
    item = CascadiaItem(id="wc-1", item_number="PN-SMOKE", name="Smoke", revision="-x", state="Draft", item_type="Part")
    resolved = ResolvedDocument(link=DocumentLink(item_id="wc-1", branch_id="b-1"), local_path=path, item=item,
                                edit_context=EditContext(), files=[VaultFile(id="f", file_name="SmokePart.FCStd",
                                                                            is_latest_version=True, file_size=2048,
                                                                            file_version=3)])
    rows = ps.build_diff_rows(meta, item, resolved.link, c._config.config.property_mappings)
    dialogs = [
        ("Connect", lambda: ConnectDialog(c._api, c._config, c._credentials, c._logger)),
        ("Settings", lambda: SettingsDialog(c._config, c._api, c._credentials, c._logger, "smoke@example")),
        ("Search", lambda: SearchDialog(c._api, c._catalog, c._workflows, c._files, c._config, c._logger, None)),
        ("Link", lambda: LinkDialog(c._api, c._catalog, c._config, c._logger, "SmokePart.FCStd", None)),
        ("NewPart", lambda: NewPartDialog(c._api, c._catalog, c._logger, "SmokePart.FCStd", "Smoke", "Steel", None, True, True)),
        ("NewEco", lambda: NewEcoDialog()),
        ("EcoGuide", lambda: EcoGuideDialog(c._api, c._logger, "d-1", "PN-SMOKE")),
        ("CheckIn", lambda: CheckInDialog("PN-SMOKE · change branch\nFile: SmokePart.FCStd", True, True, True)),
        ("SyncProps", lambda: SyncPropertiesDialog("PN-SMOKE — Smoke", rows)),
        ("Push (blocked)", lambda: PushDialog([BomPlan(item=item, rows=[BomRow("add", "Smoke", selected=True)],
                                                       blocked_reason="Check out PN-SMOKE to push its BOM.")], [], False)),
        ("Status", lambda: StatusDialog(c._api, resolved)),
        ("TextPrompt", lambda: TextPromptDialog("New Workspace", "Workspace name:")),
    ]
    for name, factory in dialogs:
        dlg = factory()
        dlg.show()
        pump(400)  # let background loads fail + deliver on the GUI thread
        dlg.close()
        dlg.deleteLater()
        pump(50)
        log(f"dialog ok: {name}")

    # Progress dialog with a real worker + progress messages
    from cascadia_plm.gui.progress import run_with_progress

    def op(progress, ct):
        progress("step 1")
        time.sleep(0.15)
        ct.check()
        progress("step 2")
        return 42

    outcome = run_with_progress("Smoke progress", op)
    assert outcome.ok and outcome.result == 42, outcome
    log("progress dialog ok")

    # Error path must be reported as a friendly message, not raised
    from cascadia_plm.plm.models import CascadiaApiError

    def boom(progress, ct):
        raise CascadiaApiError(503, "UNREACHABLE", "Cannot reach Cascadia at http://127.0.0.1:9")

    QtCore.QTimer.singleShot(600, lambda: [w.accept() for w in app.topLevelWidgets()
                                           if isinstance(w, QtWidgets.QMessageBox)])
    outcome = c._run_with_progress("Smoke error", boom)
    assert not outcome.ok and isinstance(outcome.error, CascadiaApiError)
    log("error path ok")

    return True


def _close_all_documents_silently() -> None:
    """Save-or-discard every open document so FreeCAD's exit never prompts."""
    try:
        import FreeCAD as App

        for name, doc in list(App.listDocuments().items()):
            try:
                if doc.FileName:
                    doc.save()
            except Exception:  # noqa: BLE001
                pass
            try:
                App.closeDocument(name)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    ok = False
    try:
        ok = run()
    except Exception:  # noqa: BLE001
        log("EXCEPTION:\n" + traceback.format_exc())
    finally:
        _close_all_documents_silently()
    log("GUI SMOKE OK" if ok else "GUI SMOKE FAILED")
    try:
        import FreeCADGui as Gui
        from PySide import QtCore

        QtCore.QTimer.singleShot(300, lambda: Gui.getMainWindow().close())
    except Exception:  # noqa: BLE001
        pass


main()
