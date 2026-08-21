"""Drives tests/freecad_bridge_script.py inside FreeCADCmd (skipped when FreeCAD isn't installed)."""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


def find_freecadcmd() -> str | None:
    env = os.environ.get("FREECADCMD")
    if env and os.path.exists(env):
        return env
    for pattern in (r"C:\Program Files\FreeCAD*\bin\FreeCADCmd.exe",
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\FreeCAD*\bin\FreeCADCmd.exe"),
                    "/usr/bin/freecadcmd", "/usr/bin/FreeCADCmd", "/Applications/FreeCAD.app/Contents/MacOS/FreeCADCmd"):
        hits = sorted(glob.glob(pattern), reverse=True)
        if hits:
            return hits[0]
    return shutil.which("FreeCADCmd") or shutil.which("freecadcmd")


@pytest.mark.skipif(find_freecadcmd() is None, reason="FreeCADCmd not found (set FREECADCMD)")
def test_bridge_inside_freecadcmd():
    exe = find_freecadcmd()
    script = os.path.join(HERE, "freecad_bridge_script.py").replace("\\", "/")
    code = f"exec(compile(open(r'{script}', encoding='utf-8').read(), r'{script}', 'exec'))"
    proc = subprocess.run([exe, "-c", code], capture_output=True, text=True, timeout=300,
                          cwd=os.path.dirname(HERE))
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert "BRIDGE OK" in out, out[-4000:]
