"""Talks to a running FreeCAD through its connector, the way the Cascadia CAD Bridge does.

Runs under plain Python (3.9+). Start FreeCAD first - the GUI, normally: the connector comes up
with it and publishes %APPDATA%\\Cascadia\\FreeCAD\\connector.json, which is all this needs.

    python tools/connector_probe.py info
    python tools/connector_probe.py call <method> ['<params as JSON>'] [--timeout-ms=N]
    python tools/connector_probe.py smoke

info   the discovery file, app.info and the open documents.
call   one call, answered as JSON, e.g.
           call document.exportThumbnail "{\\"target\\": \\"C:/tmp/view.png\\", \\"size\\": 256}"
smoke  what no headless test can show, on a scratch document that it imports and closes again:
       the unsaved-changes flag across setLink / save / reload, a thumbnail at the path asked
       for, a close that asks nothing. Your own documents are not touched.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "Cascadia"))

from cascadia_plm import config as cfg  # noqa: E402
from cascadia_plm.connector.server import DISCOVERY_FILE_NAME  # noqa: E402

# One triangle-sided solid, as a mesh: the smallest file FreeCAD imports without help.
SCRATCH_STL = "solid probe\n" + "".join(
    f"facet normal 0 0 0\nouter loop\nvertex {a}\nvertex {b}\nvertex {c}\nendloop\nendfacet\n"
    for a, b, c in (("0 0 0", "0 10 0", "10 0 0"), ("0 0 0", "10 0 0", "0 0 10"),
                    ("0 0 0", "0 0 10", "0 10 0"), ("10 0 0", "0 10 0", "0 0 10"))) + "endsolid probe\n"


class Connector:
    def __init__(self) -> None:
        self.discovery_path = os.path.join(cfg.get_data_dir(), DISCOVERY_FILE_NAME)
        with open(self.discovery_path, "r", encoding="utf-8") as f:
            self.discovery: Dict[str, Any] = json.load(f)
        self._url = f"http://127.0.0.1:{self.discovery['port']}/rpc"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, never a proxy

    def call(self, method: str, params: Optional[Dict[str, Any]] = None,
             timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """One request -> the answer's envelope (HTTP-level refusals come back in the same shape)."""
        envelope: Dict[str, Any] = {"id": 1, "method": method, "params": params or {}}
        if timeout_ms is not None:
            envelope["timeoutMs"] = timeout_ms
        request = urllib.request.Request(self._url, data=json.dumps(envelope).encode("utf-8"), method="POST",
                                         headers={"Authorization": f"Bearer {self.discovery['token']}",
                                                  "Content-Type": "application/json"})
        try:
            # A little longer than the call's own deadline, so that the connector's answer wins.
            with self._opener.open(request, timeout=(timeout_ms or 120000) / 1000.0 + 10) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as refusal:
            return json.loads(refusal.read().decode("utf-8"))

    def result(self, method: str, **params: Any) -> Dict[str, Any]:
        answer = self.call(method, params)
        if not answer.get("ok"):
            raise RuntimeError(f"{method} -> {answer.get('error')}")
        return answer["result"]


def cmd_info(connector: Connector) -> int:
    print(f"discovery file: {connector.discovery_path}")
    print(json.dumps({**connector.discovery, "token": connector.discovery["token"][:8] + "..."}, indent=2))
    print(json.dumps(connector.result("app.info"), indent=2))
    print(json.dumps(connector.result("documents.list"), indent=2))
    return 0


def cmd_call(connector: Connector, method: str, params: str, timeout_ms: Optional[int]) -> int:
    answer = connector.call(method, json.loads(params), timeout_ms)
    print(json.dumps(answer, indent=2))
    return 0 if answer.get("ok") else 1


def cmd_smoke(connector: Connector) -> int:
    gui = connector.result("app.info")["guiUp"]
    failures = []

    def check(what: str, passed: bool, gui_only: bool = False) -> None:
        if gui_only and not gui:
            print(f"  [skip] {what} (FreeCAD is running without its GUI)")
            return
        print(f"  [{'ok' if passed else 'FAIL'}]   {what}")
        if not passed:
            failures.append(what)

    scratch = tempfile.mkdtemp(prefix="cascadia-connector-probe-")
    name = None
    try:
        stl, fcstd, png = (os.path.join(scratch, f"probe.{ext}") for ext in ("stl", "FCStd", "png"))
        with open(stl, "w", encoding="ascii") as f:
            f.write(SCRATCH_STL)
        opened = connector.result("document.open", path=stl)
        name = opened["document"]["name"]
        check("document.open imports into a new, active, unsaved document",
              opened["imported"] and opened["document"]["active"] and opened["document"]["path"] is None)
        saved = connector.result("document.saveAs", name=name, target=fcstd)["document"]
        check("document.saveAs names the file and leaves nothing unsaved",
              os.path.isfile(fcstd) and saved["path"] == fcstd and not saved["modified"])
        connector.result("document.setLink", name=name, link={"itemId": "probe-item", "itemNumber": "PROBE-1"})
        linked = connector.result("document.activate", name=name)["document"]
        check("document.setLink flags the document as unsaved", linked["modified"], gui_only=True)
        check("document.save clears the flag",
              not connector.result("document.save", name=name)["document"]["modified"])
        thumbnail = connector.result("document.exportThumbnail", name=name, target=png, size=256)
        check("document.exportThumbnail writes a PNG to the path asked for", thumbnail == {"exported": True, "path": png}
              and open(png, "rb").read(8) == b"\x89PNG\r\n\x1a\n", gui_only=True)
        connector.result("document.setLink", name=name, link={"itemId": "never-saved"})
        reloaded = connector.result("document.reload", name=name)["document"]
        check("document.reload brings back what was saved, with nothing unsaved",
              reloaded["link"]["itemId"] == "probe-item" and reloaded["name"] == name and not reloaded["modified"])
        connector.result("document.setLink", name=name, link={"itemId": "discarded-by-close"})
        started = time.monotonic()
        closed = connector.result("document.close", name=name)
        check("document.close closes an unsaved document without asking",
              closed == {"closed": True} and time.monotonic() - started < 5)
        name = None
        still_open = [d["name"] for d in connector.result("documents.list")["documents"] if d["path"] == fcstd]
        check("the document is gone afterwards", not still_open)
    except Exception as ex:  # noqa: BLE001
        check(f"no call failed ({ex})", False)
    finally:
        if name is not None:
            connector.call("document.close", {"name": name})
        shutil.rmtree(scratch, ignore_errors=True)
    print("CONNECTOR SMOKE FAILED" if failures else "CONNECTOR SMOKE OK")
    return 1 if failures else 0


def main(argv) -> int:
    timeout_ms = next((int(a.split("=", 1)[1]) for a in argv if a.startswith("--timeout-ms=")), None)
    argv = [a for a in argv if not a.startswith("--timeout-ms=")]
    if len(argv) < 2 or argv[1] not in ("info", "call", "smoke") or (argv[1] == "call" and len(argv) < 3):
        print(__doc__)
        return 2
    try:
        connector = Connector()
    except (OSError, ValueError, KeyError) as ex:
        print(f"No connector to talk to - is FreeCAD running? ({ex})")
        return 1
    try:
        if argv[1] == "info":
            return cmd_info(connector)
        if argv[1] == "call":
            return cmd_call(connector, argv[2], argv[3] if len(argv) > 3 else "{}", timeout_ms)
        return cmd_smoke(connector)
    except urllib.error.URLError as ex:
        print(f"The discovery file names port {connector.discovery.get('port')}, but nothing answers there "
              f"(a FreeCAD that crashed leaves its file behind): {ex.reason}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
