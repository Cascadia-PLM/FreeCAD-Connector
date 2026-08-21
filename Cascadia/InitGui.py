# Cascadia PLM for FreeCAD - GUI init. Registers the Cascadia workbench.
#
# FreeCAD *executes* this file (it does not import it) at GUI start, with this
# Mod folder on sys.path. The implementation lives in the `cascadia_plm`
# package so it can be unit-tested and reloaded.
import FreeCADGui

from cascadia_plm.workbench import CascadiaWorkbench

FreeCADGui.addWorkbench(CascadiaWorkbench())
