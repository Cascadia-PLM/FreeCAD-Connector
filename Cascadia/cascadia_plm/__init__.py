"""Cascadia PLM connector for FreeCAD.

Layers (mirrors the SolidWorks add-in's Services / API / UI split):

- ``plm/``            pure Python, stdlib only, NO FreeCAD imports: the API
                      client, DTOs, config + credentials, the local workspace
                      cache and the PDM protocol brain (``pdm_workflows``).
                      Unit-testable under plain Python.
- ``freecad_bridge/`` FreeCAD-aware helpers (the PLM link in ``doc.Meta``,
                      metadata extraction, STEP/PNG export, open/save/reload).
- ``gui/``            Qt (PySide) dialogs.
- ``controller.py``   orchestrates every command exactly like
                      ``PlmController.cs``; ``commands.py`` + ``workbench.py``
                      are the FreeCAD shell around it.
"""

__version__ = "0.1.0"
