# Server patches required by the FreeCAD workbench

## 0001 — Allow `.fcstd` uploads (REQUIRED)

**Status: MERGED to cascadia-private main (PR #102, commit 5513436, 2026-08-21).**
Kept here as a record; nothing to apply on a current checkout. Verified with
`tools/api_harness.py roundtrip` afterwards (create item → upload .FCStd →
file checkin new version → resolve).

### The bug

`packages/core/src/lib/vault/utils/file-utils.ts` uses an extension allowlist
(`ALLOWED_EXTENSIONS`) that knows SolidWorks, Solid Edge, Fusion 360, Creo,
CATIA, Inventor … but not FreeCAD. Uploading a native FreeCAD document fails:

```
415 FILE_TYPE_NOT_ALLOWED: File type '.fcstd' is not allowed. Allowed types: .step, .stp, ...
```

which blocks New Part (file upload), Check In (file checkin with bytes) and
the "make the FreeCAD file the primary model" step for every native document.

### The fix

Add `.fcstd` in the four places the file already enumerates native CAD
formats: `ALLOWED_EXTENSIONS`, `isCADFile()`, the `cad_model` category list
in `getFileCategory()`, and the `getCADFormat()` name map (`'FreeCAD'`).
See `0001-allow-fcstd-uploads.patch` (`git apply` from the cascadia-private
root).

### Not needed any more

The SolidWorks add-in's `0001-unified-auth-for-requirePermission` patch is
already merged in cascadia-private (`resolveCredentials` in
`packages/core/src/lib/auth/server.ts`) — Bearer API keys work on item routes.
