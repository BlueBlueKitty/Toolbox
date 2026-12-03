"""QGIS TIFF footprint dialog."""
from pathlib import Path

from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtGui import QAction, QIcon
from qgis.PyQt.QtWidgets import (QCheckBox, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QLineEdit, QMessageBox, QPushButton, QVBoxLayout)
from qgis.core import QgsMapLayerProxyModel, QgsProject, QgsVectorLayer
from qgis.gui import QgsMapLayerComboBox
from .core.boundary import export_boundary


class Plugin:
    def __init__(self, iface):
        self.iface, self.dialog = iface, None
        folder = Path.home()/".toolbox"; folder.mkdir(exist_ok=True)
        self.config = QSettings(str(folder/"qgis_tiff_boundary.ini"), QSettings.Format.IniFormat)

    def initGui(self):
        self.action = QAction(
            QIcon(str(Path(__file__).with_name("icon.svg"))),
            "TIFF 边界转矢量",
            self.iface.mainWindow(),
        )
        self.action.triggered.connect(self.show)
        self.iface.addPluginToRasterMenu("Toolbox", self.action); self.iface.addToolBarIcon(self.action)

    def show(self):
        if self.dialog is None:
            self.dialog = QDialog(self.iface.mainWindow()); self.dialog.setWindowTitle("TIFF 边界转矢量")
            self.dialog.resize(560, 240)
            layout = QVBoxLayout(self.dialog); form = QFormLayout()
            self.layer = QgsMapLayerComboBox(); self.layer.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
            form.addRow("已加载栅格", self.layer)
            self.source = QLineEdit(); self.output = QLineEdit()
            for label, edit, callback in [("TIFF 文件", self.source, self.browse_source),
                                           ("输出文件", self.output, self.browse_output)]:
                row = QHBoxLayout(); row.addWidget(edit); button = QPushButton("浏览…")
                button.clicked.connect(callback); row.addWidget(button); form.addRow(label, row)
            self.wgs84 = QCheckBox("转换为 WGS84（KML/KMZ 始终使用 WGS84）")
            self.wgs84.setChecked(self.config.value("wgs84", False, type=bool))
            form.addRow(self.wgs84); layout.addLayout(form)
            button = QPushButton("提取完整影像外框"); button.clicked.connect(self.run); layout.addWidget(button)
            self.layer.layerChanged.connect(lambda layer: self.source.setText(layer.source() if layer else ""))
            if self.layer.currentLayer(): self.source.setText(self.layer.currentLayer().source())
        self.dialog.show(); self.dialog.raise_()

    def browse_source(self):
        path, _ = QFileDialog.getOpenFileName(self.dialog, "选择 TIFF", self.config.value("directory", ""), "TIFF (*.tif *.tiff)")
        if path: self.source.setText(path)

    def browse_output(self):
        path, _ = QFileDialog.getSaveFileName(self.dialog, "保存外框", self.config.value("directory", ""),
            "GeoPackage (*.gpkg);;Shapefile (*.shp);;KML (*.kml);;KMZ (*.kmz)")
        if path: self.output.setText(path)

    def run(self):
        try:
            path = export_boundary(self.source.text(), self.output.text(), self.wgs84.isChecked())
            layer = QgsVectorLayer(path, Path(path).stem, "ogr")
            if not layer.isValid(): raise RuntimeError("文件已导出，但 QGIS 无法加载结果")
            QgsProject.instance().addMapLayer(layer)
            self.config.setValue("directory", str(Path(path).parent)); self.config.setValue("wgs84", self.wgs84.isChecked())
            QMessageBox.information(self.dialog, "完成", f"已保存: {path}")
        except Exception as exc: QMessageBox.warning(self.dialog, "提取失败", str(exc))

    def unload(self):
        self.iface.removePluginRasterMenu("Toolbox", self.action); self.iface.removeToolBarIcon(self.action)
        if self.dialog: self.dialog.close(); self.dialog.deleteLater()
        self.config.sync()
