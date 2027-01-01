# Cascadia PLM for FreeCAD - GUI init. Registers the Cascadia workbench.
#
# FreeCAD *executes* this file (it does not import it) at GUI start, with this
# Mod folder on sys.path. The implementation lives in the `cascadia_plm`
# package so it can be unit-tested and reloaded.
import FreeCADGui

from cascadia_plm.workbench import CascadiaWorkbench

FreeCADGui.addWorkbench(CascadiaWorkbench())

# The connector for the Cascadia CAD Bridge starts here and not in the
# workbench's Initialize(): FreeCAD loads workbenches lazily, and the bridge
# must be able to drive FreeCAD whichever workbench is active. autostart()
# only schedules the start for when the event loop runs - and whatever goes
# wrong with it must not undo the registration above or disturb FreeCAD's
# startup. (No helper function here: FreeCAD exec()s this file inside a
# function, so a def would not see the names imported above.)
try:
    from cascadia_plm.connector import autostart as _cascadia_connector

    _cascadia_connector.autostart()
except Exception as _cascadia_error:  # noqa: BLE001
    import FreeCAD

    FreeCAD.Console.PrintWarning(f"Cascadia PLM: the CAD Bridge connector was not started: {_cascadia_error}\n")
