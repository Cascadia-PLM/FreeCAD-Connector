"""Pytest setup: put the Mod folder on sys.path so `cascadia_plm` imports like it does inside FreeCAD."""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOD = os.path.join(ROOT, "Cascadia")
if MOD not in sys.path:
    sys.path.insert(0, MOD)

from cascadia_plm.plm.config_manager import ConfigManager  # noqa: E402
from cascadia_plm.plm.file_manager import FileManager  # noqa: E402
from cascadia_plm.plm.logger import NullLogger  # noqa: E402


@pytest.fixture
def logger():
    return NullLogger()


@pytest.fixture
def config_manager(tmp_path):
    cm = ConfigManager(str(tmp_path / "data"))
    cm.load()
    cm.config.workspace_root = str(tmp_path / "workspace")
    os.makedirs(cm.config.workspace_root, exist_ok=True)
    return cm


@pytest.fixture
def file_manager(config_manager, logger):
    return FileManager(config_manager, logger)
