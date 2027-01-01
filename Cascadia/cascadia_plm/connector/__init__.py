"""Local RPC connector: lets the Cascadia CAD Bridge drive this FreeCAD.

The bridge (a separate Node.js process) owns the local file cache and the PLM
protocol. This package is the FreeCAD end of it: one JSON-RPC endpoint on
loopback, authenticated by a per-launch token published in a discovery file.
The standalone workbench commands neither use nor need it.

- ``server.py``    pure stdlib: HTTP, the token / Origin / Host checks, the
                   request envelope, the discovery file, port selection and
                   the dispatchers. Unit-tested under plain Python.
- ``methods.py``   FreeCAD-aware, GUI-free: the method table, built on
                   ``freecad_bridge``.
- ``pump.py``      Qt: the QTimer that runs queued calls on the GUI thread.
- ``autostart.py`` ``autostart()`` / ``start()`` / ``stop()`` - the singleton
                   that InitGui.py starts with FreeCAD's GUI.

Importing this package pulls in neither FreeCAD nor Qt; only ``methods`` and
``pump`` do.
"""
