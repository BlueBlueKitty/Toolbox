"""Comparison canvas which can move between the central splitter and a window."""

from qgis.core import QgsProject
from qgis.gui import QgsMapCanvas, QgsMapToolPan
from qgis.PyQt.QtCore import QSignalBlocker, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtWidgets import QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout, QWidget


class ComparisonWindow(QWidget):
    closing = pyqtSignal(object)
    layersChanged = pyqtSignal()
    embedRequested = pyqtSignal()

    def __init__(self, title, primary, parent, visible_ids=()):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.tree = QgsProject.instance().layerTreeRoot()
        self.canvas = QgsMapCanvas(self)
        self.canvas.setProject(QgsProject.instance())
        self.canvas.setDestinationCrs(primary.mapSettings().destinationCrs())
        self.canvas.setCanvasColor(primary.canvasColor())
        self.canvas.setCachingEnabled(True)
        self.canvas.setParallelRenderingEnabled(primary.isParallelRenderingEnabled())
        self.canvas.setPreviewJobsEnabled(True)
        self.pan_tool = QgsMapToolPan(self.canvas)
        self.canvas.setMapTool(self.pan_tool)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.title_label = QLabel(title, self)
        self.title_label.setContentsMargins(6, 0, 0, 0)
        outer.addWidget(self.title_label)
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(layout, 1)
        layout.addWidget(self.canvas, 1)
        self.controls = QWidget(self)
        self.controls.setMaximumWidth(220)
        controls = QVBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        button = QPushButton("放回主窗口", self.controls)
        button.clicked.connect(self.embedRequested)
        controls.addWidget(button)
        self.layer_list = QListWidget(self.controls)
        self.layer_list.setAccessibleName("对照图层")
        controls.addWidget(self.layer_list)
        layout.addWidget(self.controls)
        self.layer_list.itemChanged.connect(self._change_layers)
        self.visible_ids = set(visible_ids)
        self.empty_label = QLabel("请选择要显示的图层", self.canvas.viewport())
        self.empty_label.move(8, 8)
        self.empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._layer_timer = QTimer(self, singleShot=True)
        self._layer_timer.timeout.connect(self._update_layers)
        self.tree.layerOrderChanged.connect(self._schedule_layers)
        self._update_layers()

    def set_embedded(self, embedded):
        self.title_label.setVisible(embedded)
        self.controls.setVisible(not embedded)

    def _change_layers(self):
        self._apply_layers()
        QgsProject.instance().setDirty(True)

    def set_layer_visible(self, layer_id, checked):
        for row in range(self.layer_list.count()):
            item = self.layer_list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == layer_id:
                item.setCheckState(checked)
                break

    def _schedule_layers(self):
        if not self._layer_timer.isActive():
            self._layer_timer.start(0)

    def _update_layers(self):
        with QSignalBlocker(self.layer_list):
            self.layer_list.clear()
            for layer in self.tree.layerOrder():
                item = QListWidgetItem(layer.name(), self.layer_list)
                item.setData(Qt.ItemDataRole.UserRole, layer.id())
                item.setCheckState(Qt.CheckState.Checked if layer.id() in self.visible_ids else Qt.CheckState.Unchecked)
        self._apply_layers()

    def _apply_layers(self):
        items = (self.layer_list.item(row) for row in range(self.layer_list.count()))
        self.visible_ids = {
            item.data(Qt.ItemDataRole.UserRole) for item in items if item.checkState() == Qt.CheckState.Checked
        }
        self.canvas.setLayers([layer for layer in self.tree.layerOrder() if layer.id() in self.visible_ids])
        self.empty_label.setVisible(not self.visible_ids)
        self.layersChanged.emit()

    def closeEvent(self, event):
        self._layer_timer.stop()
        self.tree.layerOrderChanged.disconnect(self._schedule_layers)
        self.closing.emit(self.canvas)
        super().closeEvent(event)
