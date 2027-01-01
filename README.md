# Cascadia PLM Workbench for FreeCAD

Cascadia PLM integration for **FreeCAD 1.x** (verified on 1.1.3 / Python 3.11 /
PySide6). One "Cascadia PLM" workbench: a toolbar + menu of commands and Qt
dialogs for everything richer

## Commands (workbench toolbar "Cascadia …")

| Box | Commands |
|---|---|
| Connection | Connect |
| Create & Link | New Part · Link |
| File Ops | Check Out · Check In · Cancel Check Out · Get Latest |
| Sync | Sync Properties · Push (assembly → BOM) |
| Browse | Search · Status |
| Settings | Settings |

**Context is per document, not global.** Search and Link carry a multi-select
**design filter**, New Part picks its design plus where the work goes (main /
an ECO / a workspace, with "New ECO…" inline). Each document remembers its own
design and branch in its `CascadiaPLM_*` **document Meta** entries
(File ▸ Project information shows them), and the active document's context is
rendered as a permanent label in the FreeCAD **status bar**:

```
Cascadia: TDJ-25 · ECO-000521 · TDJ-25-P-10003-TUBE (in work) · Draft · checked out by me
```

**Push** compares the open assembly, and every sub-assembly below it, with
their items' BOMs and shows every difference before writing anything. You
choose what goes through:

- Components are matched by the Cascadia item their own document is linked to.
  Components without an item are listed and left out, unless you tick **Create
  item**: Push then creates the item, uploads its file, links it and adds the BOM
  line. You pick the part type per component, and one place for all new items:
  the assembly's own design and branch, or the main of another design that is
  not under change control (a parts library, say).
- BOM lines that CAD does not know about (glue, labels) stay unless you tick them.
- A sub-assembly is one line on its parent's BOM, and gets its own section for
  its own BOM. That BOM is written where the sub-assembly's document is linked,
  so check it out first if it is under change control. Push never checks
  anything out for you; it says which sub-assemblies it had to skip.
- Parts modelled inside the assembly file have no item, so they are not on the BOM.
- If a linked file cannot be loaded, Push stops: the counts would be wrong.
  When the file is missing inside a sub-assembly, only that one is skipped.

The assembly's own structure is also stored with its file version (server 0.7
or later), on Check In, New Part and Push. The web app shows it on the part's
BOM Structure tab.

## How it works (the Cascadia specifics)

- **Link**: each `.FCStd` carries `CascadiaPLM_*` keys in `doc.Meta`
  (MasterId is the stable anchor; ItemId tracks the *working-copy row* while
  on a branch). Operational state (fileIds, hashes, lock flags) lives in
  `Documents\Cascadia\.cascadia-freecad-cache.json` (the workspace root is
  shared with the SolidWorks add-in; the cache file is separate).
- **ECO-as-Branch**: editing a Released item routes through the guided ECO
  flow (`POST /change-orders/{id}/checkout` — one call = scope + branch +
  working copy + reservation). Revisions are assigned by Cascadia at ECO
  release; the workbench shows "(in work on ECO-000123)" until then.
- **Check In** runs an ordered protocol: file version (new fileId every time)
  → optional STEP upload + convert job (GLB/thumbnail for the web viewer) →
  optional thumbnail → metadata commit (always, on branches — it's what earns
  the revision bump) → reservation release. Item reservations and vault file
  locks are independent and both handled.
- **Interchange geometry**: an item that only holds STEP/GLB/STL opens via
  import; FreeCAD saves it as `.FCStd` next to it and a later Check In
  promotes the FreeCAD file to the item's primary CAD model.
- **Auth**: sign in once; the workbench mints a personal API key and stores it
  in Windows **Credential Manager** (file fallback with 0600 on other OSes).
  All calls are `Authorization: Bearer csc_…`.
- **Property sync**: FreeCAD document fields (Label, Comment, Company, … and
  any Meta key; Mass from volume × material density, Material from
  `ShapeMaterial`) ↔ Cascadia fields via an editable mapping. Revision/State
  only ever flow PLM → FreeCAD.

## Connector (for the Cascadia CAD Bridge)

FreeCAD also answers on a local RPC endpoint, so that the **Cascadia CAD
Bridge** (a separate process on the same machine) can drive it: list the open
documents, open / save / reload / close them, read and write the PLM link in
`doc.Meta`, and export a STEP file and a PNG thumbnail. It starts with FreeCAD's
GUI, whichever workbench is active; the workbench's own commands work exactly
as before, with or without it.

- **Discovery file**: `%APPDATA%\Cascadia\FreeCAD\connector.json`, written once
  the connector answers and removed when FreeCAD quits:
  `{"protocol": 1, "port": 27930, "token": "<64 hex chars>", "pid": …,
  "version": …, "freecadVersion": …, "startedAt": …}`. The port is the first
  free one in 27930–27945 and the token is new on every launch. With two
  FreeCADs running, the one started last is the one the bridge finds; when it
  closes, the other publishes itself again within a few seconds.
- **Protocol**: one endpoint, `POST http://127.0.0.1:<port>/rpc`, with
  `Authorization: Bearer <token>` and a JSON body `{"id", "method", "params"}`.
  The answer is `{"id", "ok": true, "result"}` or
  `{"id", "ok": false, "error": {"code", "message"}}`. Methods: `app.info`,
  `documents.list`, `document.open` / `activate` / `save` / `saveAs` /
  `reload` / `close`, `document.getLink` / `setLink` / `clearLink`,
  `document.exportStep` / `exportThumbnail`. A call runs on FreeCAD's GUI
  thread once FreeCAD is idle: while a dialog or a menu is open, or FreeCAD is
  busy loading or recomputing, it waits. If that outlasts its deadline (two
  minutes, or the request's `timeoutMs`) it is cancelled and answered `busy` —
  nothing ran, and `error.waitingOn` says what FreeCAD was doing. `timeout`
  means something else: the call started and is still running.
- **Switches** (environment): `CASCADIA_FREECAD_CONNECTOR=0` (or `off` /
  `false`) keeps it off; `CASCADIA_FREECAD_CONNECTOR_PORT=<port>` forces one
  port — if that port is taken the connector logs it and stays off.
- **Security**: the socket is bound to `127.0.0.1` only, and every request must
  carry the per-launch token from the discovery file, which sits in the user's
  own profile (mode 0600 where the OS has file modes). Whatever looks like a
  browser — an `Origin` header, or a `Host` other than `127.0.0.1:<port>` /
  `localhost:<port>` — is refused before the token is even looked at, and no
  CORS header is ever sent, so no web page can drive FreeCAD.
- **Code**: `Cascadia/cascadia_plm/connector/` — `server.py` (the transport,
  pure stdlib), `methods.py` (what each method does in FreeCAD), `pump.py`
  (runs the calls on the GUI thread), `autostart.py` (start with the GUI, stop
  at exit). `python tools/connector_probe.py info | call | smoke` talks to a
  running FreeCAD through it.

## Install (dev)

```powershell
powershell -File install.ps1          # junction %APPDATA%\FreeCAD\v1-1\Mod\Cascadia -> .\Cascadia (edits are live)
powershell -File install.ps1 -Production   # copy instead of junction
powershell -File uninstall.ps1
```

Then start FreeCAD, pick the **Cascadia PLM** workbench, and click **Connect**.
Use *Tools ▸ Customize ▸ Toolbars* if you want the Cascadia toolbars visible in
other workbenches too.

## Layout

```
Cascadia/                          the FreeCAD Mod folder (junction target)
├─ InitGui.py / Init.py / package.xml
├─ resources/icons/*.svg           generated by tools/make_icons.py
└─ cascadia_plm/
   ├─ config.py                    ids, paths, toolbar layout
   ├─ plm/                         PURE (stdlib only, no FreeCAD) — unit-tested
   │  ├─ client.py                 CascadiaApiClient (urllib; Bearer; cookie-jar bootstrap)
   │  ├─ models.py                 DTOs (camelCase JSON ↔ dataclasses, `extra` kept)
   │  ├─ pdm_workflows.py          protocol brain: resolve / peek / check-out / check-in / cancel / get-latest
   │  ├─ assembly.py               component tree → flat BOM list, CAD structure snapshot
   │  ├─ bom_push.py               Push: BOM comparison and the selected writes
   │  ├─ context_catalog.py        designs + branch choices (main / ECOs / workspaces)
   │  ├─ property_sync.py          mapping, diff rows, push payload
   │  ├─ config_manager.py         %AppData%\Cascadia\FreeCAD\config.json
   │  ├─ credential_store.py       Credential Manager (ctypes) / file fallback
   │  ├─ file_manager.py           workspace + SHA-256 cache
   │  ├─ document_link.py          CascadiaPLM_* ↔ DocumentLink
   │  └─ multipart.py, logger.py, cancellation.py
   ├─ freecad_bridge/              FreeCAD-aware, no GUI: doc.Meta link, assembly tree, metadata/mass/material, STEP/PNG export, open/save/reload/import
   ├─ gui/                         PySide dialogs (Connect, Settings, Search, Link, New Part, ECO guide, Check In, Sync Properties, Push, Status, …)
   ├─ connector/                   local RPC endpoint for the Cascadia CAD Bridge: server (pure), methods, pump (Qt), autostart
   ├─ controller.py                PlmController: every command (port of PlmController.cs)
   ├─ commands.py                  Gui.Command wrappers + enable rules
   └─ workbench.py                 workbench, document observer, status-bar label
tests/                             pytest: pure layer (http.server stub, fake API) + bridge script driven inside FreeCADCmd
tools/api_harness.py               headless exerciser: auth | smoke | roundtrip | ecoflow
tools/connector_probe.py           talks to a running FreeCAD through the connector: info | call | smoke
tools/push_check.py                live Push check with real FreeCAD documents (dev server only: it creates data)
server-patches/                    .fcstd upload allowlist patch for cascadia-private
```

## Verify

```bash
python -m pytest tests -q            # pure layer + FreeCADCmd bridge test (auto-skips without FreeCAD)
python tools/api_harness.py smoke http://localhost:3001 <csc_key>
python tools/api_harness.py auth  http://localhost:3001 <email> <password>
```

The 3D-viewer conversion (STEP → GLB/thumbnail) needs the server's job queue
and CAD workers (RabbitMQ via Docker); without them the server rejects
`/convert` and the workbench simply skips it (item, file and link are still
created; the message box says so). Untick "Export STEP for the web 3D viewer"
in Settings if you don't run the workers.

Dev server: API direct on **:3001** (`npm run dev` in cascadia-private); the
TDJ-25 demo dataset (`npm run demo:fetch && npm run db:seed:demo`) is the
intended smoke-test set — its STEP files open in FreeCAD via Search ▸ Download
& Open.

## Status

- Phase 0 + Phase 1 feature-complete at parity with the SolidWorks add-in
  (connect, link, new part, search, status, check out/in/cancel, get latest,
  property sync, STEP pipeline, guided ECO flow). Push (assembly → BOM) is in
  too, which the SolidWorks add-in does not have yet.
- Pure layer + FreeCAD bridge covered by automated tests; in-app smoke via
  `tools/gui_smoke.py` (see CLAUDE.md). End-to-end against a live Cascadia
  server is done with `tools/api_harness.py` and `tools/push_check.py`.

## License

GNU Affero General Public License v3.0 or later — see [LICENSE](./LICENSE), matching the
[Cascadia PLM core](https://github.com/Cascadia-PLM/Cascadia-App).
