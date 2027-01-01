"""Drives tests/freecad_connector_script.py inside FreeCADCmd (skipped when FreeCAD isn't installed)."""
from __future__ import annotations

import os
import subprocess

import pytest

from test_freecad_bridge import find_freecadcmd

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.mark.skipif(find_freecadcmd() is None, reason="FreeCADCmd not found (set FREECADCMD)")
def test_connector_inside_freecadcmd():
    exe = find_freecadcmd()
    script = os.path.join(HERE, "freecad_connector_script.py").replace("\\", "/")
    code = f"exec(compile(open(r'{script}', encoding='utf-8').read(), r'{script}', 'exec'))"
    proc = subprocess.run([exe, "-c", code], capture_output=True, text=True, timeout=300,
                          cwd=os.path.dirname(HERE))
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]
    assert "CONNECTOR OK" in out, out[-4000:]
