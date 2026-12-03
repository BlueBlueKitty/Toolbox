"""QGIS plugin lifecycle and menu/toolbar integration."""

from __future__ import annotations

from pathlib import Path

try:
    from qgis.PyQt.QtWidgets import QAction
except ImportError:  # PyQt6 places QAction in QtGui
    from qgis.PyQt.QtGui import QAction

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon

from .dock_widget import GammaConverterDockWidget


class ToolboxGammaConverterPlugin:
    """Main QGIS plugin object for the Toolbox GAMMA converter."""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.action = None
        self.dock_widget: GammaConverterDockWidget | None = None

    def initGui(self) -> None:
        self.action = QAction(
            QIcon(str(Path(__file__).with_name("icon.svg"))),
            "GAMMA 文件转换",
            self.iface.mainWindow(),
        )
        self.action.setObjectName("ToolboxGammaConverterAction")
        self.action.triggered.connect(self.show_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&Toolbox", self.action)

    def show_dock(self) -> None:
        if self.dock_widget is None:
            self.dock_widget = GammaConverterDockWidget(self.iface)
            dock_areas = getattr(Qt, "DockWidgetArea", Qt)
            self.iface.addDockWidget(dock_areas.RightDockWidgetArea, self.dock_widget)
        self.dock_widget.show()
        self.dock_widget.raise_()

    def unload(self) -> None:
        if self.dock_widget is not None:
            self.dock_widget.cancel_tasks()
            self.iface.removeDockWidget(self.dock_widget)
            self.dock_widget.deleteLater()
            self.dock_widget = None
        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&Toolbox", self.action)
            self.action.deleteLater()
            self.action = None
