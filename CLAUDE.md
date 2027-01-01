# CLAUDE.md

Cascadia PLM workbench for FreeCAD 1.x — a Python port of the SolidWorks add-in
(`../SolidWorksPlugin`, the functional reference). Same commands, same
protocol, same server facts. The Fusion 360 plugin is NOT a reference (untested
/ incomplete) — only its stdlib-urllib idea was borrowed.

## Dev cycle

- `powershell -File install.ps1` junctions `%APPDATA%\FreeCAD\v1-1\Mod\Cascadia` →
  `.\Cascadia`. Restart FreeCAD (or `importlib.reload` the package from the
  Python console) to pick up edits.
- Tests: `python -m pytest tests -q` (system Python is fine — `plm/` is
  stdlib-only). `tests/test_freecad_bridge.py` shells out to `FreeCADCmd`
  (found under `C:\Program Files\FreeCAD*`, override with `FREECADCMD`).
- GUI smoke without clicking: `& "C:\Program Files\FreeCAD 1.1\bin\FreeCAD.exe" tools\gui_smoke.py`
  activates the workbench, instantiates every dialog, and exits (writes
  `%TEMP%\CascadiaFreeCAD\gui_smoke.log`).
- Headless API check sharing the real client: `python tools\api_harness.py smoke http://localhost:3001 <csc_key>`.
- Live Push check (real documents, creates its own program/design on a dev server):
  set `CASCADIA_URL` + `CASCADIA_KEY`, then
  `FreeCADCmd -c "exec(open('tools/push_check.py').read())"` from the repo root.
- Logs: `%AppData%\Cascadia\FreeCAD\Logs\CascadiaFreeCAD_YYYYMMDD.log`.
  Config: `%AppData%\Cascadia\FreeCAD\config.json`. Workspace + cache:
  `Documents\Cascadia\` (`.cascadia-freecad-cache.json`).

## Architecture (hard split — keep it)

- `cascadia_plm/plm/` — pure, NO FreeCAD/Qt imports. `pdm_workflows.py` is the
  protocol brain (port of `PdmWorkflows.cs`): read its docstrings before touching
  flows; the §2.5 invariants (working-copy id discipline, both locks, new fileId
  per version, branch-scoped listing with released-row fallback) live there.
  `client.py` hard-codes per-endpoint branch addressing — check the method
  comment before "fixing" a param spelling.
  Push is `assembly.py` (component tree → flat BOM, structure snapshot) +
  `bom_push.py` (`plan` reads and compares, `execute` writes what the user left
  ticked; `plan_tree` / `execute_tree` run that per assembly document, each in
  its own link's branch context, sub-assemblies written first). Never use
  `replaceExisting` there: it deletes lines CAD knows nothing
  about, with their find numbers, designators and option conditions.
- `cascadia_plm/freecad_bridge/` — the only non-GUI layer importing FreeCAD.
  The PLM link is `CascadiaPLM_*` keys in `doc.Meta` (assign the whole dict
  back — `doc.Meta` returns a copy). Mass = Σ top-level shape volume ×
  `ShapeMaterial` density (`getPhysicalValue("Density")` → Quantity).
- `cascadia_plm/gui/` — PySide via FreeCAD's `PySide` shim (PySide6 on 1.x).
  Dialogs own their async loads (`async_task.run_in_background`); long protocol
  steps run behind `gui/progress.run_with_progress`. BOTH deliver worker
  results via a plain `QTimer` polling a `queue.Queue` - **never a Qt Signal on
  a Python-derived QObject that Qt may delete** (parent + `deleteLater()`):
  that crashed FreeCAD with a ucrtbase fail-fast right after a successful
  Connect (2026-08-21, reproduced + fixed; `tools/gui_smoke.py` now covers the
  success path). Never touch FreeCAD/Qt from a worker thread.
- `controller.py` — `PlmController` port: gather FreeCAD data on the GUI thread
  → dialogs → protocol behind progress → apply doc writes → `refresh_status_bar`.
  `commands.py` `IsActive` is polled constantly: cached `doc_state` only
  (2 s throttle), no HTTP. `workbench.py` owns the singleton, the
  `App.addDocumentObserver` hook (save → optional auto-sync; close → check-in
  prompt) and the permanent status-bar QLabel.

## Connector (for the Cascadia CAD Bridge)

`cascadia_plm/connector/` is a loopback JSON-RPC endpoint through which the
Cascadia CAD Bridge (a separate Node.js process, not in this repo) drives this
FreeCAD: documents (list / open / activate / save / saveAs / reload / close),
the PLM link in `doc.Meta`, STEP + PNG export. It and the workbench's commands
are independent - neither needs the other. Wire protocol 1 is spelled out at
the top of `connector/server.py`; the bridge's TypeScript client is written
against it, so a change there is a protocol change.

- **Discovery file**: `%APPDATA%\Cascadia\FreeCAD\connector.json` -
  `{protocol, port, token, pid, version, freecadVersion, startedAt}`. Written
  atomically once the listener answers; removed at exit (`aboutToQuit` +
  `atexit`) only while it still holds this process's pid, so the FreeCAD
  started last owns it. When that one goes - taking the file with it, or
  crashing and leaving it pointing at nothing - a FreeCAD still running
  publishes itself again (`reclaim_discovery_file`, every 5 s): a file that is
  gone, unreadable, or names a port nobody listens on is replaced.
- **Env switches**: `CASCADIA_FREECAD_CONNECTOR=0|off|false` disables it;
  `CASCADIA_FREECAD_CONNECTOR_PORT` forces one port instead of the first free
  one in 27930..27945 (taken -> logged, and the connector stays off).
- **Security model**: it listens on `127.0.0.1` only and every request needs
  the per-launch bearer token from the discovery file, which sits in the user's
  profile (0600 where the OS has modes). Whatever a browser could send - an
  `Origin` header, or a `Host` that is not `127.0.0.1:<port>` /
  `localhost:<port>` (DNS rebinding) - gets 403 before the token is looked at,
  and no CORS header is ever sent.
- **Where the code lives** (the same hard split): `server.py` is pure stdlib -
  HTTP, auth, the envelope, the discovery file, port choice, the `Dispatcher`
  hand-off - and unit-tested under plain Python. `methods.py` is FreeCAD-aware
  and GUI-free (the method table; failures are `RpcError(code, message)`).
  `pump.py` is the Qt side: a plain `QTimer` draining the call queue on the GUI
  thread, for the same reason as `gui/async_task.py`. `autostart.py` starts and
  stops the one instance.
- **Rules that shaped it**: it starts from `InitGui.py`, not `Initialize()`
  (workbenches load lazily; the bridge must work whichever one is active), and
  only once the event loop runs. It never creates the `PlmController` (that
  would auto-connect); it only calls `on_doc_changed()` on one that exists.
  HTTP threads never touch FreeCAD: a method body runs on the GUI thread, and
  only from its idle loop. A timer also fires inside a dialog's or a menu's
  nested loop and inside the `processEvents()` behind FreeCAD's progress bar,
  where whatever is on the stack is still using documents and views - so
  `pump.gui_busy()` holds calls back while a modal dialog is open, in a nested
  event loop (a menu, a dialog's own `exec()`), while the wait cursor is up and
  before the main loop runs. It cannot see a macro that spins `processEvents()`
  itself, nor the OS's own modal loops (on Windows a drag is one). A call whose
  deadline passed before it started is dropped, not run late, and answered
  `busy` (with `waitingOn`, the guard's reason): nothing changed, the bridge
  may ask again. `timeout` is kept for a call that *started* and overran - it
  is still running, so its caller knows nothing about the document's state.
  `workbench.suppress_close_prompt` keeps the check-in-on-close prompt quiet
  while the connector closes or reloads a document.
- **FreeCAD facts behind `methods.py`**: `App.openDocument` only recognises an
  open file by the exact spelling of its path and opens a second copy under any
  other (hence `find_document_by_path` first). `Document.restore()` empties the
  document *before* it reads the file - an unreadable file leaves it empty, so
  reload checks the file first - keeps `Name`, and is announced to observers
  as "document deleted", just like a close. A refused `openDocument` /
  `loadFile` leaves no document active (and `loadFile` its empty document).
  Headless there is no unsaved-changes flag at all: assigning `doc.Meta` does
  not even touch the document, so the connector sets the GUI's `Modified`
  itself.
- **Tests**: `tests/test_connector_server.py` (the transport, plain pytest) and
  `tests/test_freecad_connector.py`, which runs
  `tests/freecad_connector_script.py` inside FreeCADCmd: every method over real
  HTTP against real documents, then the pump, its busy guards and `autostart`
  under a Qt event loop - an off-screen `QApplication` where FreeCAD ships the
  `offscreen` platform plugin (1.1 does), else a `QCoreApplication`, and the
  two guards that need widgets are reported as not exercised. Neither starts
  the GUI: thumbnails and the `Modified` flag are checked against a running
  FreeCAD with `python tools\connector_probe.py smoke` (also `info` and
  `call <method> <json>`).

## FreeCAD facts that shaped this code

- FreeCAD does not keep `.FCStd` open: downloads can overwrite the file while
  the document is loaded, then `doc.restore()` reloads (unsaved edits are
  lost — `_prepare_doc_for_update` asks save/discard/cancel first).
- Opening an assembly loads its sub-assemblies **partially** (`doc.Partial`):
  objects nothing links to are missing, and `save()` is skipped without an
  error. Go through `documents.load_fully` before counting in or writing to one.
  It reopens the document, so old Python handles to it are dead, and observers
  see a close (`controller._load_fully` mutes the check-in prompt).
- `doc.save()` leaves the GUI's `Modified` flag set, and saving or reopening a
  document flags the ones linking to it: use `documents.save` and
  `documents.unmodified_stay_so`.
- FreeCAD finishes closing a document from the event loop, by name: one reopened
  right after `App.closeDocument` is closed again.
- `App.loadFile(path)` imports STEP/IGES/BREP/STL/GLB/… into a NEW document;
  `Import.export(objs, path)` writes STEP; `view.saveImage` is GUI-only.
- Assembly structure (`assembly_reader.py`): a component is the linked object's
  DOCUMENT; `Group` lists a nested group's members twice (group + assembly);
  `ElementCount` multiplies; an `AssemblyLink` holds copies of the
  sub-assembly's links, so follow `LinkedObject`; an unloadable link reads as
  `LinkedObject is None` and names its file only in `getStatusString()`. Linked
  documents may load partially, but their `Meta` is intact.
- Workbench menus/toolbars exist only while the workbench is active; the
  status-bar label persists across workbenches.

## Server-side facts (verified against cascadia-private, same as the SW add-in)

- After branch checkout/create, address `branchItem.currentItemId` everywhere;
  refresh from every PUT response. Item reservation and file lock are independent.
- Creating an item on a branch reserves nothing, yet uploading a file to it there
  needs the caller's check-out (400 otherwise, seen on 0.7.0):
  `pdm_workflows.upload_new_part` holds the item while its files go up.
- File checkin returns a **new fileId every version**. Every create schema
  requires `revision` (min length 1), so the client must send one. Items get
  `"-"`, the app's own unreleased marker — `RevisionService.isWorkingRevision`
  reads it (with `"DRAFT"`, `""` and the branch placeholder `-<branchId8>`) as
  *not yet released*, so the first ECO release assigns "A". Sending "A" made
  that release publish "B" (Cascadia-Proprietary#109). Change orders are the
  exception and stay at `"A"`: no merge ever revises one, and the app's seeds
  and ECO form both write them that way.
  `GET /files/{id}/lock-status` is FLAT, and superseded version rows read as
  locked forever — only judge the latest row.
- Change orders are created by **`POST /change-orders`** only, with
  `designIds: [...]` (>= 1) — `POST /items` refuses `itemType: "ChangeOrder"`
  with 400 `VALIDATION_FAILED`, and a `designId` sent alongside `designIds` is
  dropped, never promoted. The designs are what place an ECO inside a program,
  so a design-less one is gated by nothing; the link (and each design's ECO
  branch) is part of the create, and the approval workflow auto-starts from
  `changeType`. Client side that is `client.create_change_order` /
  `CreateChangeOrderRequest` — `create_item` raises rather than spend the
  round-trip.
- BOM edges hang off one item VERSION and name one child version: compare by
  `masterId`. A plain branch checkout can still share its row with main, so save
  the item on the branch before editing its lines (new row id, new line ids).
  Each BOM edit commits to history by itself. Deleting a line needs `parts:delete`.
- Since 0.7 an unknown key in a JSON body is a 400, not a no-op.
- `PUT /files/{id}/structure` (0.7+) stores the CAD structure on one native file
  version; each check-in starts a version without one. A derived upload names
  its source with `<key>_derivativeSourceFileId`. Contract:
  `docs/connectors/cad-structure-snapshots.md` in Cascadia-App.
- An upload always starts a new file at v1, even under a name the item already
  has. Check In therefore checks the exported STEP in as the next version of the
  last one (`pick_step_to_version`), and never over a STEP a person uploaded.
  The converter still adds a new GLB and STL per conversion and leaves the old
  ones marked latest (seen live on 0.7.0); only the server can retire those.
- `PUT /items/{id}?branchId=` (the versioned commit) additionally requires
  **program membership** for the design's program (`ProgramService.canUserAccess`)
  — even Administrators get 403 `PERMISSION_DENIED` on designs in programs they
  are not members of. Library designs without a program skip that check.
  Verified live 2026-08-21: check-out → check-in (commit) → cancel → get-latest
  → resolve all pass on STD-LIB via `tools/api_harness.py` + the workflow layer.
- Dev server API on **:3001** (:3000 is the Vite proxy; `npm run dev:api` in
  cascadia-private, seeded admin `admin@cascadia.local` / `Cascadia`). The vault
  upload allowlist needs `.fcstd` (`server-patches/0001-allow-fcstd-uploads.patch`,
  merged to main in PR #102, 2026-08-21). The SW API-key auth patch is merged.

## Status / roadmap

- Phase 0 + 1 at parity with the SolidWorks add-in (connect, link, new part,
  search, status, check out/in/cancel, get latest, property sync, STEP pipeline,
  guided ECO flow).
- Phase 2: **Push** writes the BOMs of the active assembly and its linked
  sub-assemblies (the SW add-in still has a placeholder), and creates items for
  unlinked components only when the user ticks them - never by default. Not
  built: items for parts modelled inside the assembly file
  (Fasteners-workbench screws are such parts).
- The STEP → GLB/thumbnail pipeline (`POST /files/{id}/convert`) needs the
  conversion queue + CAD workers (RabbitMQ/Docker). Without them the server
  answers 500 `DB_QUERY_FAILED` (its mapper mislabels the AMQP ECONNREFUSED).
  New Part and Check In treat STEP upload/convert as **best-effort** (item +
  native file are saved and the doc is linked; the warning is shown/logged) —
  `tools/gui_smoke.py` drives New Part against a stub returning that 500.
