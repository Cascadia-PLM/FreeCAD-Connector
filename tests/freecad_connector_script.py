"""Runs INSIDE FreeCADCmd (headless): the connector's real method table against real documents.

    FreeCADCmd -c "exec(open('tests/freecad_connector_script.py').read())"

Nothing here is a stand-in: ConnectorServer answers over real HTTP, ConnectorMethods does the
work, and the threads are arranged as in FreeCAD's GUI - the "bridge" (each scenario below) talks
HTTP from a worker thread, and every method body runs on the main thread, the only one that ever
touches FreeCAD. Part 1 drains the hand-off queue by hand; part 2 puts the real QTimer pump under
a Qt event loop and starts the connector the way InitGui.py does.

Prints CONNECTOR OK on success; any assertion error exits non-zero.
"""
import contextlib
import datetime
import glob
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
ROOT = os.path.dirname(HERE) if os.path.basename(HERE) == "tests" else HERE
sys.path.insert(0, os.path.join(ROOT, "Cascadia"))

tmp = tempfile.mkdtemp(prefix="cascadia-connector-")
# The plugin's data dir - config, logs and the discovery file of a FreeCAD that may be running
# right now - hangs off %APPDATA%. Point it into the sandbox before anything can write there.
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
for switch in ("CASCADIA_FREECAD_CONNECTOR", "CASCADIA_FREECAD_CONNECTOR_PORT"):
    os.environ.pop(switch, None)

import FreeCAD as App  # noqa: E402

from cascadia_plm import config as cfg  # noqa: E402
from cascadia_plm.connector import autostart, server  # noqa: E402
from cascadia_plm.connector.methods import ConnectorMethods  # noqa: E402
from cascadia_plm.freecad_bridge import documents  # noqa: E402
from cascadia_plm.plm.logger import NullLogger  # noqa: E402

assert cfg.get_data_dir().startswith(tmp), cfg.get_data_dir()

MAIN_THREAD = threading.get_ident()
FREECAD_VERSION = ".".join(App.Version()[:3])
BRACKET = os.path.join(tmp, "work space", "Bracket.FCStd")  # its folder does not exist yet
LINK = {"itemId": "item-1", "masterId": "master-1", "itemNumber": "PN-0001", "revision": "A", "state": "Draft",
        "designId": "design-1", "branchId": "branch-1", "fileId": "file-1"}
log = NullLogger()


# ----------------------------------------------------------------------
# The bridge's side
# ----------------------------------------------------------------------

class Bridge:
    """The Cascadia CAD Bridge's end of the wire, as far as these scenarios need it."""

    _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, never a proxy

    def __init__(self, port, token):
        self.url, self.token = f"http://127.0.0.1:{port}/rpc", token

    def call(self, method, params=None, **top_level):
        body = json.dumps({"id": method, "method": method, "params": params or {}, **top_level}).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, method="POST",
                                         headers={"Authorization": f"Bearer {self.token}",
                                                  "Content-Type": "application/json"})
        with self._opener.open(request, timeout=120) as response:
            answer = json.loads(response.read().decode("utf-8"))
        assert answer["id"] == method, answer
        return answer

    def ok(self, method, **params):
        answer = self.call(method, params)
        assert answer["ok"] is True, (method, params, answer)
        return answer["result"]

    def err(self, method, code, **params):
        answer = self.call(method, params)
        assert answer["ok"] is False and answer["error"]["code"] == code, (method, params, code, answer)
        return answer["error"]["message"]


def run(scenario, serve):
    """Run ``scenario`` on a worker thread - the bridge - while ``serve(worker)`` keeps the main
    thread running the calls it makes. A failure over there fails the script."""
    failure = []

    def body():
        try:
            scenario()
        except BaseException:  # noqa: BLE001
            failure.append(traceback.format_exc())

    worker = threading.Thread(target=body, name="bridge", daemon=True)
    worker.start()
    serve(worker)
    worker.join()
    if failure:
        raise AssertionError("the scenario failed on the bridge thread:\n" + failure[0])


def read(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def just_now(iso):
    age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(iso)
    return abs(age.total_seconds()) < 60


def respelled(path):
    """The same file as another program might spell it: Windows compares paths without regard to
    case or to the direction of the slashes."""
    return path.upper().replace("\\", "/") if os.name == "nt" else path


# ----------------------------------------------------------------------
# FreeCAD's side - main thread only, so a scenario reaches these through on_main()
# ----------------------------------------------------------------------

def add_object(doc_name, type_id, object_name):
    doc = App.getDocument(doc_name)
    doc.addObject(type_id, object_name)
    doc.recompute()


def new_document(name, type_id, object_name):
    doc = App.newDocument(name)
    add_object(doc.Name, type_id, object_name)
    return doc.Name


def object_names(doc_name):
    return sorted(o.Name for o in App.getDocument(doc_name).Objects)


def set_meta(doc_name, key, value):
    doc = App.getDocument(doc_name)
    meta = doc.Meta
    meta[key] = value
    doc.Meta = meta


def meta_of(doc_name):
    return dict(App.getDocument(doc_name).Meta)


# ----------------------------------------------------------------------
# Part 1: every method, over HTTP, against real documents
# ----------------------------------------------------------------------

events = []  # what the workbench's two hooks were told, and what FreeCAD announced as "document deleted"


@contextlib.contextmanager
def quiet():
    events.append("quiet on")
    try:
        yield
    finally:
        events.append("quiet off")


class DeletionObserver:
    """Hears what the standalone workbench's observer hears: FreeCAD announces a close - and a
    reload - as a deleted document, which is what the workbench's check-in prompt hangs on."""

    def slotDeletedDocument(self, doc):  # noqa: N802
        events.append("deleted")


def on_main_thread_only(method):
    def guarded(params):
        assert threading.get_ident() == MAIN_THREAD, "a method body ran off the main thread"
        return method(params)

    return guarded


observer = DeletionObserver()
App.addDocumentObserver(observer)
dispatcher = server.QueueDispatcher()
methods = ConnectorMethods(log, on_changed=lambda: events.append("changed"), quiet=quiet)
listener = server.ConnectorServer({name: on_main_thread_only(method) for name, method in methods.table().items()},
                                  dispatcher, log)
bridge = Bridge(listener.start([0]), listener.token)


def on_main(fn):
    """Run ``fn`` on the main thread: the only way a scenario may touch FreeCAD itself."""
    return dispatcher.call(fn, 60)


def drain_by_hand(worker):
    while worker.is_alive():
        dispatcher.drain()
        time.sleep(0.002)


def documents_scenario():
    path = BRACKET

    # ---- an empty session ----
    assert bridge.ok("app.info") == {
        "app": "freecad", "protocol": 1, "connectorVersion": cfg.ADDON_VERSION, "freecadVersion": FREECAD_VERSION,
        "pid": os.getpid(), "guiUp": False, "activeDocument": None, "nativeExtensions": [".fcstd"],
        "importableExtensions": list(cfg.IMPORTABLE_EXTENSIONS)}
    assert bridge.ok("documents.list") == {"documents": []}
    bridge.err("document.save", "not_found")  # no active document to fall back on
    bridge.err("document.getLink", "not_found", name="Nope")
    bridge.err("document.close", "not_found", path=path)
    bridge.err("document.activate", "invalid_params", path="Bracket.FCStd")  # a path is absolute
    bridge.err("document.activate", "invalid_params", name=7)
    assert bridge.call("document.explode")["error"]["code"] == "unknown_method"

    # ---- a new document: listed, active, not on disk ----
    name = on_main(lambda: new_document("Probe", "Part::Box", "Box"))
    # ("modified" is the GUI's unsaved-changes flag; headless FreeCAD only knows "needs a recompute".)
    unsaved = {"name": name, "label": "Probe", "path": None, "modified": False, "active": True, "kind": "Part",
               "link": None}
    assert bridge.ok("documents.list") == {"documents": [unsaved]}
    assert bridge.ok("app.info")["activeDocument"] == name
    bridge.err("document.save", "not_saved")
    bridge.err("document.reload", "not_saved", name=name)

    # ---- saveAs: the first save names the file, and creates the folder it goes in ----
    bridge.err("document.saveAs", "invalid_params")  # target is required ...
    bridge.err("document.saveAs", "invalid_params", target="Bracket.FCStd")  # ... absolute ...
    bridge.err("document.saveAs", "invalid_params", target=os.path.join(tmp, "Bracket.step"))  # ... and a .FCStd
    saved = bridge.ok("document.saveAs", target=path)["document"]
    # FreeCAD relabels a document after its file; the name it is addressed by stays.
    assert saved == dict(unsaved, path=path, label="Bracket"), saved
    assert zipfile.is_zipfile(path)
    assert bridge.ok("documents.list") == {"documents": [saved]}
    for address in ({}, {"name": name}, {"path": path}, {"path": respelled(path)}):
        assert bridge.ok("document.activate", **address) == {"document": saved}, address

    # ---- the PLM link ----
    assert bridge.ok("document.getLink") == {"link": None}
    bridge.err("document.setLink", "invalid_params")  # no link ...
    bridge.err("document.setLink", "invalid_params", link={"itemNumber": "PN-0001"})  # ... no itemId ...
    bridge.err("document.setLink", "invalid_params", link=dict(LINK, revision=3))  # ... not a string
    assert bridge.ok("document.getLink") == {"link": None}  # and none of them wrote anything
    on_main(lambda: set_meta(name, "Vendor", "ACME"))  # somebody else's metadata, to be left alone
    on_disk = read(path)
    events.clear()
    link = bridge.ok("document.setLink", link=dict(LINK, lastSync="1999-12-31T00:00:00Z"))["link"]
    assert {key: link[key] for key in LINK} == LINK and set(link) == set(LINK) | {"lastSync"}, link
    assert just_now(link["lastSync"]), link  # stamped by the write: whatever the caller sends for it is ignored
    assert events == ["changed"], events
    assert bridge.ok("document.getLink", path=path) == {"link": link}
    assert bridge.ok("documents.list") == {"documents": [dict(saved, link=link)]}
    stored = on_main(lambda: meta_of(name))
    assert stored[cfg.META_PREFIX + "ItemId"] == "item-1" and stored["Vendor"] == "ACME", stored
    # A Link replaces the stored one whole: what the new one leaves out, nulls or blanks is gone.
    link = bridge.ok("document.setLink", link={"itemId": "item-2", "itemNumber": " PN-0002 ", "revision": None,
                                               "state": "", "lastSync": 0})["link"]
    assert link == {"itemId": "item-2", "masterId": None, "itemNumber": "PN-0002", "revision": None, "state": None,
                    "designId": None, "branchId": None, "fileId": None, "lastSync": link["lastSync"]}, link
    assert just_now(link["lastSync"]), link
    assert bridge.ok("document.clearLink") == {"link": None}
    assert bridge.ok("document.getLink") == {"link": None}
    assert on_main(lambda: meta_of(name)) == {"Vendor": "ACME"}
    link = bridge.ok("document.setLink", link={"itemId": "item-2", "itemNumber": "PN-0002"})["link"]

    # ---- save: only now does the link reach the file - the connector never saves on its own ----
    assert read(path) == on_disk
    assert bridge.ok("document.save") == {"document": dict(saved, link=link)}
    assert read(path) != on_disk

    # ---- close, and open again ----
    events.clear()
    assert bridge.ok("document.close", path=path) == {"closed": True}
    assert events == ["quiet on", "deleted", "quiet off", "changed"], events
    bridge.err("document.close", "not_found", path=path)
    assert bridge.ok("documents.list") == {"documents": []}
    events.clear()
    opened = bridge.ok("document.open", path=path)
    name = opened["document"]["name"]  # FreeCAD names an opened document itself
    assert opened == {"document": dict(saved, name=name, link=link), "imported": False}, opened
    assert events == ["changed"], events
    # Already open - under any spelling of its path - it is activated, never opened a second time.
    for spelling in (path, respelled(path)):
        assert bridge.ok("document.open", path=spelling) == opened, spelling
    assert len(bridge.ok("documents.list")["documents"]) == 1
    bridge.err("document.open", "invalid_params")  # path is required ...
    bridge.err("document.open", "invalid_params", path="Bracket.FCStd")  # ... and absolute
    bridge.err("document.open", "not_found", path=os.path.join(tmp, "missing.FCStd"))
    bridge.err("document.open", "invalid_params", path=write(os.path.join(tmp, "notes.txt"), b"not CAD"))
    bridge.err("document.open", "failed", path=write(os.path.join(tmp, "broken.FCStd"), b"half a download"))
    # A refused file leaves the session as it was: no extra document, the same one active.
    assert bridge.ok("documents.list") == {"documents": [opened["document"]]}

    # ---- derivatives, written to exactly the path asked for ----
    derived = os.path.join(tmp, "derived")  # does not exist yet either
    step = os.path.join(derived, "bracket rev A.step")
    bridge.err("document.exportStep", "invalid_params")
    bridge.err("document.exportStep", "invalid_params", target="bracket.step")
    bridge.err("document.exportStep", "invalid_params", target=os.path.join(derived, "bracket.iges"))
    assert bridge.ok("document.exportStep", target=step) == {"exported": True, "path": step}
    assert read(step).startswith(b"ISO-10303-21") and os.path.getsize(step) > 1000
    # ... again, over the file that is there now:
    assert bridge.ok("document.exportStep", path=path, target=step) == {"exported": True, "path": step}
    stp = os.path.join(derived, "bracket.stp")
    assert bridge.ok("document.exportStep", name=name, target=stp) == {"exported": True, "path": stp}
    assert sorted(os.listdir(derived)) == ["bracket rev A.step", "bracket.stp"]
    png = os.path.join(derived, "bracket.png")
    bridge.err("document.exportThumbnail", "invalid_params", target=os.path.join(derived, "bracket.jpg"))
    bridge.err("document.exportThumbnail", "invalid_params", target=png, size="large")
    # Headless there is no 3D view to render, and a document without solids has nothing to export:
    # both are answers, not errors, and neither leaves a file.
    assert bridge.ok("document.exportThumbnail", target=png, size=256) == {"exported": False, "path": None}
    empty = on_main(lambda: App.newDocument("Empty").Name)
    nothing = os.path.join(derived, "empty.step")
    assert bridge.ok("document.exportStep", name=empty, target=nothing) == {"exported": False, "path": None}
    assert sorted(os.listdir(derived)) == ["bracket rev A.step", "bracket.stp"]

    # ---- two documents: one is active, each has its address ----
    listed = {info["name"]: info for info in bridge.ok("documents.list")["documents"]}
    assert set(listed) == {name, empty} and listed[empty]["active"] and not listed[name]["active"], listed
    assert bridge.ok("document.activate", path=path) == {"document": opened["document"]}
    assert bridge.ok("app.info")["activeDocument"] == name
    assert bridge.ok("document.getLink", name=empty) == {"link": None}
    # Two documents on one file would make every later ``path`` ambiguous.
    bridge.err("document.saveAs", "failed", name=empty, target=path)
    assert bridge.ok("document.close", name=empty) == {"closed": True}

    # ---- reload: what is on disk replaces what is in memory ----
    bridge.ok("document.setLink", link={"itemId": "never saved"})
    on_main(lambda: add_object(name, "Part::Cylinder", "Extra"))
    events.clear()
    assert bridge.ok("document.reload", path=path) == {"document": opened["document"]}
    assert events == ["quiet on", "deleted", "quiet off", "changed"], events
    assert on_main(lambda: object_names(name)) == ["Box"]
    # The bridge's "get latest": it replaces the file, then asks for the reload.
    newer = on_main(lambda: new_document("Newer", "Part::Cylinder", "Cylinder"))
    download = os.path.join(tmp, "download", "Bracket.FCStd")
    bridge.ok("document.setLink", name=newer, link={"itemId": "item-3"})
    bridge.ok("document.saveAs", name=newer, target=download)
    bridge.ok("document.close", path=download)
    shutil.copyfile(download, path)
    latest = bridge.ok("document.reload", path=path)["document"]
    assert latest["name"] == name and latest["path"] == path and latest["link"]["itemId"] == "item-3", latest
    assert on_main(lambda: object_names(name)) == ["Cylinder"]
    # FreeCAD empties a document before it reads the file, so a file that is missing or still
    # being written must be refused before it costs the user the document they have open.
    not_a_document = io.BytesIO()
    with zipfile.ZipFile(not_a_document, "w") as archive:
        archive.writestr("readme.txt", "a zip archive, but no FreeCAD document")
    for unreadable in (b"half a download", not_a_document.getvalue(), None):
        if unreadable is None:
            os.remove(path)
        else:
            write(path, unreadable)
        bridge.err("document.reload", "failed", path=path)
        assert on_main(lambda: object_names(name)) == ["Cylinder"], "a refused reload emptied the document"
    shutil.copyfile(download, path)
    assert bridge.ok("document.reload", path=path) == {"document": latest}

    # ---- interchange files are imported into a new, unsaved document ----
    events.clear()
    imported = bridge.ok("document.open", path=step)
    part = imported["document"]
    assert imported["imported"] is True and part["name"] != name, imported
    assert part["path"] is None and part["active"] and part["kind"] == "Part" and part["link"] is None, part
    assert events == ["changed"], events
    assert on_main(lambda: len(documents.top_level_shape_objects(App.getDocument(part["name"])))) >= 1
    bridge.err("document.save", "not_saved", name=part["name"])
    # Nothing ties an unsaved document to the file it was imported from: asking again imports again.
    again = bridge.ok("document.open", path=respelled(step))
    assert again["imported"] is True and again["document"]["name"] not in (name, part["name"]), again
    before = bridge.ok("documents.list")
    bridge.err("document.open", "failed", path=write(os.path.join(tmp, "broken.step"), b"ISO-10303-21; cut short"))
    assert bridge.ok("documents.list") == before  # the importer's empty document is gone again
    assert len(before["documents"]) == 3 and bridge.ok("app.info")["activeDocument"] == again["document"]["name"]

    for info in bridge.ok("documents.list")["documents"]:
        assert bridge.ok("document.close", name=info["name"]) == {"closed": True}
    assert bridge.ok("documents.list") == {"documents": []}
    assert bridge.ok("app.info")["activeDocument"] is None


run(documents_scenario, drain_by_hand)
listener.stop()
App.removeDocumentObserver(observer)


# ----------------------------------------------------------------------
# Part 2: under a Qt event loop - the pump, and autostart as InitGui.py uses it
# ----------------------------------------------------------------------

def qt_part():
    try:
        from cascadia_plm.connector.pump import GuiPump
        from cascadia_plm.gui.qt import QtCore, QtWidgets
    except ImportError as ex:  # a FreeCAD built without its PySide shim: part 1 stands on its own
        print(f"Qt part skipped: {ex}")
        return
    app = QtCore.QCoreApplication.instance()
    if app is None:
        # Not FreeCAD's GUI: a Qt application of our own - off screen where this FreeCAD ships the
        # platform for it, so that the dialog and the cursor the pump looks out for are real ones.
        offscreen = glob.glob(os.path.join(App.getHomePath(), "lib", "qt*", "plugins", "platforms", "*qoffscreen*"))
        if offscreen:
            os.environ.update(QT_QPA_PLATFORM="offscreen", QT_QPA_PLATFORM_PLUGIN_PATH=os.path.dirname(offscreen[0]))
            app = QtWidgets.QApplication([])
        else:
            app = QtCore.QCoreApplication([])
    this_thread = QtCore.QThread.currentThread()
    discovery = os.path.join(cfg.get_data_dir(), server.DISCOVERY_FILE_NAME)

    def idle(seconds):
        """Process events the way FreeCAD does while it starts up: no event loop is running."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            app.processEvents()
            time.sleep(0.005)

    def spin(done, quit_application=False, timeout_s=120.0):
        """Run an event loop on this (the main) thread until ``done()``. ``quit_application`` runs
        and quits the application's own loop - which is what tells everyone it is about to quit."""
        loop = app if quit_application else QtCore.QEventLoop()
        give_up = time.monotonic() + timeout_s
        poll = QtCore.QTimer()
        poll.setInterval(5)
        poll.timeout.connect(lambda: (done() or time.monotonic() > give_up) and loop.quit())
        poll.start()
        loop.exec()
        poll.stop()
        assert done(), "timed out waiting on the Qt event loop"

    def served_by_qt(worker):
        spin(lambda: not worker.is_alive())

    # ---- the pump: calls run on the main thread, and only from the idle event loop ----
    ran = []

    def probe(params):
        ran.append(threading.get_ident())
        return {"documents": len(App.listDocuments())}

    pump = GuiPump()
    pumped = server.ConnectorServer({"probe": probe}, pump, log)
    client = Bridge(pumped.start([0]), pumped.token)
    pump.start()

    def turned_away(looping=True):
        """What a call gets that arrives now and gives up after a moment, while events keep
        being processed and the pump keeps ticking: the reason FreeCAD could not take it."""
        outcome = []

        def caller():
            try:
                pump.call(lambda: ran.append("ran after all"), 0.3)
                outcome.append("it ran")
            except server.DispatchBusy as ex:
                outcome.append(str(ex))

        worker = threading.Thread(target=caller, name="bridge", daemon=True)
        worker.start()
        if looping:
            spin(lambda: not worker.is_alive())
        while worker.is_alive():
            idle(0.01)
        return outcome[0]

    # Events processed with no loop running: FreeCAD is still starting up, not ready to be driven.
    refusal = turned_away(looping=False)
    assert "not running yet" in refusal and "will not run" in refusal, refusal
    # A loop inside the loop is how a dialog or a menu waits for the user.
    inside = []
    QtCore.QTimer.singleShot(0, lambda: inside.append(turned_away()))
    spin(lambda: inside)
    assert "menu" in inside[0] and "will not run" in inside[0], inside
    if isinstance(app, QtWidgets.QApplication):
        dialog = QtWidgets.QDialog()
        dialog.setModal(True)
        dialog.show()
        refusal = turned_away()
        assert "modal dialog" in refusal, refusal
        dialog.close()
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)  # up for as long as FreeCAD's progress bar
        refusal = turned_away()
        assert "FreeCAD is busy" in refusal, refusal
        QtWidgets.QApplication.restoreOverrideCursor()
    else:
        print("no off-screen Qt platform found: the modal-dialog and busy-cursor guards were not exercised")
    run(lambda: client.ok("probe"), served_by_qt)
    # Idle again, the loop runs what is asked of it on this thread - and none of the calls that gave up.
    assert ran == [MAIN_THREAD], ran
    pump.stop()
    pumped.stop()

    # ---- autostart: scheduled from InitGui.py, started only once the event loop runs ----
    starts, looks = [], []
    real_start, real_look = autostart.start, autostart._start_when_loop_runs

    def counted_look():
        looks.append(this_thread.loopLevel())
        real_look()

    autostart.start = lambda: starts.append("start") or True
    autostart._start_when_loop_runs = counted_look
    try:
        os.environ[autostart.ENV_SWITCH] = "off"
        autostart.autostart()
        idle(0.2)
        assert not looks and not starts, (looks, starts)  # switched off: nothing was even scheduled
        del os.environ[autostart.ENV_SWITCH]
        autostart.autostart()
        idle(0.8)
        # FreeCAD still starting up (events are processed, no loop runs): it looked, and looked again.
        assert len(looks) >= 2 and set(looks) == {0} and not starts, (looks, starts)
        spin(lambda: starts)
        assert starts == ["start"] and looks[-1] >= 1, (looks, starts)
    finally:
        autostart.start, autostart._start_when_loop_runs = real_start, real_look

    # ---- the connector as FreeCAD runs it: discovery file, real pump, gone when the application quits ----
    assert autostart.start(ports=[0], logger=log) is True
    found = json.loads(read(discovery))
    assert list(found) == ["protocol", "port", "token", "pid", "version", "freecadVersion", "startedAt"], found
    assert (found["protocol"], found["pid"], found["version"], found["freecadVersion"]) == (
        1, os.getpid(), cfg.ADDON_VERSION, FREECAD_VERSION), found
    assert re.fullmatch(r"[0-9a-f]{64}", found["token"]), found
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", found["startedAt"]), found
    assert autostart.start(ports=[0], logger=log) is True and json.loads(read(discovery)) == found  # idempotent
    live = Bridge(found["port"], found["token"])

    def live_scenario():
        info = live.ok("app.info")
        assert info["pid"] == os.getpid() and info["guiUp"] is False and info["activeDocument"] is None, info
        opened = live.ok("document.open", path=BRACKET)  # the file part 1 left behind
        assert opened["imported"] is False and opened["document"]["link"]["itemId"] == "item-3", opened
        assert live.ok("document.exportStep", target=os.path.join(tmp, "derived", "live.step"))["exported"] is True
        assert live.ok("document.close", path=BRACKET) == {"closed": True}
        assert live.ok("documents.list") == {"documents": []}
        try:
            Bridge(found["port"], "0" * 64).call("app.info")
            raise AssertionError("a wrong token was served")
        except urllib.error.HTTPError as refusal:
            assert refusal.code == 401, refusal.code

    run(live_scenario, lambda worker: spin(lambda: not worker.is_alive(), quit_application=True))
    assert not os.path.exists(discovery), "quitting the application left the discovery file behind"
    try:
        socket.create_connection(("127.0.0.1", found["port"]), timeout=5).close()
        raise AssertionError("still listening after the application quit")
    except OSError:
        pass

    # ---- a forced port: that one or none ----
    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", 0))
        squatter.listen()
        taken = squatter.getsockname()[1]
        os.environ[autostart.ENV_PORT] = str(taken)
        assert autostart.start(logger=log) is False  # logged, and the connector stays off
        assert not os.path.exists(discovery)
    assert autostart.start(logger=log) is True  # the port is free now
    ours = json.loads(read(discovery))
    assert ours["port"] == taken and ours["token"] != found["token"], ours  # and every launch has its own token
    del os.environ[autostart.ENV_PORT]

    # ---- stopping withdraws the discovery file - unless a FreeCAD started later has made it its own ----
    theirs = dict(ours, pid=os.getpid() + 1, port=1, token="f" * 64)
    write(discovery, json.dumps(theirs).encode("utf-8"))
    autostart.stop()
    autostart.stop()  # idempotent
    assert json.loads(read(discovery)) == theirs
    assert autostart.start(ports=[0], logger=log) is True and json.loads(read(discovery))["pid"] == os.getpid()
    autostart.stop()
    assert not os.path.exists(discovery)


qt_part()
shutil.rmtree(tmp, ignore_errors=True)
print("CONNECTOR OK")
