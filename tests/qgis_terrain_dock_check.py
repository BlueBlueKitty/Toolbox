"""QGIS dock sizing and message-log visibility checks."""
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qgis_plugins'))
from qgis.core import QgsApplication
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QDockWidget, QLabel, QMainWindow, QPushButton
app = QgsApplication([], True); app.initQgis()
from toolbox_dem_terrain.plugin import Plugin

class Window(QMainWindow):
    def __init__(self):
        super().__init__(); self.resize_calls = 0
    def resizeDocks(self, *args):
        self.resize_calls += 1
        return super().resizeDocks(*args)

class Interface:
    def __init__(self):
        self.window = Window(); self.canvas = QgsMapCanvas(self.window)
        self.window.setCentralWidget(self.canvas); self.window.resize(1000, int(os.environ.get('TOOLBOX_TEST_WINDOW_HEIGHT', '720')))
        self.other = QDockWidget('Other panel', self.window); self.other.setWidget(QLabel('other'))
        self.window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.other)
        self.log = QDockWidget('Log Messages', self.window); self.log.setWidget(QLabel('test'))
        self.window.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log)
        self.window.show(); app.processEvents()
    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas
    def addDockWidget(self, area, dock): self.window.addDockWidget(area, dock)

iface = Interface(); plugin = Plugin(iface)
plugin.show()
for _ in range(5): app.processEvents()
dock = plugin.dock; scroll = dock.widget()
button = next(w for w in dock.findChildren(QPushButton) if w.text() == '地貌渲染')
bottom = button.mapTo(scroll.viewport(), button.rect().bottomLeft()).y()
assert bottom < scroll.viewport().height(), (bottom, scroll.viewport().height())
assert iface.log.isVisible(), 'an already open log panel must remain open'
first_calls = iface.window.resize_calls
assert first_calls >= 1, first_calls
# Reopening preserves QGIS/user layout and does not make a second resize request.
iface.log.hide(); dock.hide(); plugin.show()
for _ in range(5): app.processEvents()
assert not iface.log.isVisible(), 'opening terrain must not open the log panel'
assert iface.window.resize_calls == first_calls, iface.window.resize_calls
print('PASS: button visible at first open; user dock sizing and message-log visibility preserved')
