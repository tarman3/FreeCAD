# SPDX-License-Identifier: LGPL-2.1-or-later

import FreeCAD
from PySide.QtCore import QT_TRANSLATE_NOOP

import Path.Dressup.Gui.Base as PathDressupGui
import Path.Dressup.Utils as PathDressup

translate = FreeCAD.Qt.translate


class DressupArrayViewProvider(PathDressupGui.ViewProvider):
    pass


def Create(base, name="DressupArray", obj=None):
    """Create(name) ... Creates and returns a dressup on base operation."""
    moduleName = "Path.Dressup.Array"
    className = "DressupArray"
    return PathDressup.create(base, moduleName, className, name, obj)


if FreeCAD.GuiUp:
    # register the FreeCAD command
    Command = PathDressupGui.SetupDressup(
        name="DressupArray",
        objFactory=Create,
        viewProvider=DressupArrayViewProvider,
        pixmap="CAM_Dressup",
        menuText=QT_TRANSLATE_NOOP("CAM_DressupArray", "Array"),
        toolTip=QT_TRANSLATE_NOOP("CAM_DressupArray", "Creates an array from a selected toolpath"),
    )
