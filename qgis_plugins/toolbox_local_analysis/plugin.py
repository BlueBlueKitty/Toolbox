"""Native QGIS raster analysis dock; no raster renderer is embedded."""
from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QAction, QColor, QIcon
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDockWidget, QFormLayout,
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QProgressBar, QVBoxLayout, QWidget, QMessageBox)
from qgis.core import (QgsApplication, QgsCoordinateTransform, QgsGeometry, QgsMapLayerProxyModel,
                       QgsPointXY, QgsProject, QgsWkbTypes)
from qgis.gui import QgsMapLayerComboBox, QgsVertexMarker, QgsRubberBand
from .runtime import Capture, Task, settings
from .core.analysis import open_raster, region, profile


class AnalysisInfo(QPlainTextEdit):
    """Scrollable statistics so comparing many regions cannot squash the plot."""
    def __init__(self):
        super().__init__(); self.setReadOnly(True); self.setMaximumHeight(115)

    def setText(self, text): self.setPlainText(text)
    def text(self): return self.toPlainText()


class Plugin:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None
        self.task = None
        self.tool = None
        self.marker = None
        self.previous_tool = None
        self.regions = []
        self.overlays = []
        self.profile_result = None
        self.profile_crs = None
        self.profile_points = None
        self.chart_cursor = None
        self.config = settings("local_analysis")

    def initGui(self):
        self.action = QAction(
            QIcon(str(Path(__file__).with_name("icon.svg"))),
            "图像局部分析",
            self.iface.mainWindow(),
        )
        self.action.triggered.connect(self.show)
        self.iface.addPluginToRasterMenu("Toolbox", self.action)
        self.iface.addToolBarIcon(self.action)

    def show(self):
        if self.dock is None:
            self.build()
        self.dock.show(); self.dock.raise_()

    def build(self):
        # QGIS owns the Qt binding. Matplotlib must never auto-select PySide6 here.
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
        self.dock = QDockWidget("图像局部分析", self.iface.mainWindow())
        self.dock.setObjectName("ToolboxLocalAnalysis")
        body = QWidget(); layout = QVBoxLayout(body); form = QFormLayout()
        self.layer = QgsMapLayerComboBox(); self.layer.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.bands = QComboBox()
        self.mode = QComboBox()
        for title, key in [("幅度", "amplitude"), ("强度", "intensity"), ("相位（弧度）", "phase"),
                           ("实部", "real"), ("虚部", "imaginary")]:
            self.mode.addItem(title, key)
        self.mode.setCurrentIndex(max(0, self.mode.findData(self.config.value("component", "amplitude"))))
        self.compare = QCheckBox("保留已有区域进行对比")
        self.compare.setChecked(self.config.value("compare", False, type=bool))
        self.smooth = QCheckBox("显示平滑曲线"); self.smooth.setChecked(self.config.value("smooth", True, type=bool))
        form.addRow("栅格", self.layer); form.addRow("波段", self.bands); form.addRow("复数分量", self.mode)
        layout.addLayout(form); layout.addWidget(self.compare); layout.addWidget(self.smooth)
        row = QHBoxLayout()
        for text, callback in [("矩形直方图", lambda: self.capture(False)),
                               ("折线曲线", lambda: self.capture(True)), ("清除", self.clear)]:
            button = QPushButton(text); button.clicked.connect(callback); row.addWidget(button)
        layout.addLayout(row)
        self.figure = Figure(figsize=(5, 3)); self.plot = FigureCanvasQTAgg(self.figure)
        self.plot.setMinimumHeight(220)
        layout.addWidget(NavigationToolbar2QT(self.plot, body)); layout.addWidget(self.plot)
        self.info = AnalysisInfo(); self.info.setText("矩形：拖动绘制。折线：左键加点，右键完成。")
        layout.addWidget(self.info)
        self.progress = QProgressBar(); layout.addWidget(self.progress)
        self.cancel = QPushButton("取消计算"); self.cancel.clicked.connect(self.cancel_task); layout.addWidget(self.cancel)
        self.dock.setWidget(body)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.marker = QgsVertexMarker(self.iface.mapCanvas()); self.marker.setColor(QColor("red"))
        self.marker.setIconType(QgsVertexMarker.ICON_CROSS); self.marker.hide()
        self.layer.layerChanged.connect(self.layer_changed)
        self.bands.currentIndexChanged.connect(self.clear)
        self.mode.currentIndexChanged.connect(self.clear)
        self.smooth.toggled.connect(self.redraw)
        self.plot.mpl_connect("motion_notify_event", self.hover)
        self.dock.visibilityChanged.connect(self.visibility)
        self.iface.mapCanvas().destinationCrsChanged.connect(self.refresh_overlays)
        self.layer_changed()

    def layer_changed(self, *_):
        self.cancel_task(); self.clear()
        self.bands.blockSignals(True); self.bands.clear()
        layer = self.layer.currentLayer()
        if layer:
            try:
                dataset = open_raster(layer.source())
                count = dataset.RasterCount
                dataset = None
                self.bands.addItem("全部波段", None)
                for i in range(1, count+1):
                    self.bands.addItem(f"{i}: {layer.bandName(i)}", i)
            except Exception as exc:
                self.info.setText(str(exc))
        self.bands.blockSignals(False)

    def capture(self, line):
        if self.task:
            return
        if not self.layer.currentLayer():
            self.info.setText("请先加载并选择栅格图层"); return
        self.release_tool()
        canvas = self.iface.mapCanvas(); self.previous_tool = canvas.mapTool()
        self.tool = Capture(canvas, line); self.tool.captured.connect(self.analyze)
        self.tool.moved.connect(self.map_hover)
        canvas.setMapTool(self.tool)

    def analyze(self, geometry):
        if self.task:
            return
        layer = self.layer.currentLayer()
        if layer is None:
            return
        if self.bands.count() == 0:
            return
        try:
            crs = layer.crs()
            geometry = QgsGeometry(geometry)
            source_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
            if crs.isValid() and source_crs != crs:
                geometry = geometry.densifyByCount(32)
                geometry.transform(QgsCoordinateTransform(source_crs, crs, QgsProject.instance()))
            numbers = ([self.bands.currentData()] if self.bands.currentData() else
                       [self.bands.itemData(i) for i in range(1, self.bands.count())])
            path, mode = layer.source(), self.mode.currentData()
            is_line = geometry.type() == QgsWkbTypes.GeometryType.LineGeometry
            payload = [(p.x(), p.y()) for p in geometry.asPolyline()] if is_line else geometry.asWkt()
            work = lambda cancel, progress: (profile if is_line else region)(path, numbers, payload, mode, cancel, progress)
            context = f"{layer.name()} / {self.mode.currentText()}"
            compare = self.compare.isChecked()
            self.task = Task("局部像元分析", work,
                             lambda result, error: self.completed(result, error, is_line, crs, context, compare, geometry))
            self.task.progressChanged.connect(lambda n: self.progress.setValue(int(n)))
            self.info.setText("正在读取原始分辨率像元…")
            QgsApplication.taskManager().addTask(self.task)
            self.config.setValue("component", mode)
        except Exception as exc:
            self.info.setText(str(exc))

    def completed(self, result, error, is_line, crs, context, compare, geometry):
        self.task = None
        if error:
            self.info.setText(error); return
        self.progress.setValue(100)
        if is_line or not compare or self.profile_result is not None:
            self.clear_overlays()
        band = QgsRubberBand(self.iface.mapCanvas(), geometry.type())
        band.setColor(QColor(255, 110, 20, 65)); band.setWidth(2)
        self.overlays.append((geometry, crs, band)); self.refresh_overlays()
        if is_line:
            import numpy as np
            self.profile_result, self.profile_crs = result, crs
            self.profile_points = np.asarray(result['coordinates'])
            self.regions.clear()
            self.info.setText("曲线横轴：累计像素距离；悬停曲线定位像元。")
        else:
            self.profile_result = None; self.marker.hide()
            if not compare:
                self.regions.clear()
            self.regions.append((context, result))
            lines = []
            for index, (label, bands) in enumerate(self.regions, 1):
                for band in bands:
                    stats = band['stats']
                    lines.append(f"区域{index} {label} 波段{band['band']}: " +
                                 ", ".join(f"{key}={value:.6g}" for key, value in stats.items()))
            self.info.setText("\n".join(lines))
        self.redraw()

    def redraw(self, *_):
        if self.dock is None:
            return
        self.figure.clear(); ax = self.figure.add_subplot(111)
        if self.profile_result:
            for band in self.profile_result['bands']:
                ax.plot(self.profile_result['distance'], band['values'], label=f"Band {band['band']}")
            ax.set_xlabel("Distance (pixels)"); ax.set_ylabel("Value")
            self.chart_cursor = ax.axvline(0, color='red', linewidth=1, visible=False)
        else:
            self.chart_cursor = None
            for index, (_, bands) in enumerate(self.regions, 1):
                for band in bands:
                    x, y, smooth = band['histogram']
                    ax.plot(x, y, alpha=.5, label=f"ROI {index} / Band {band['band']}")
                    if self.smooth.isChecked() and x.size:
                        ax.plot(x, smooth)
            ax.set_xlabel("Value"); ax.set_ylabel("Density")
        if ax.lines:
            ax.legend()
        ax.grid(True, alpha=.3); self.figure.tight_layout(); self.plot.draw_idle()

    def hover(self, event):
        import numpy as np
        if not self.profile_result or event.xdata is None:
            if self.marker: self.marker.hide()
            return
        i = int(np.argmin(abs(self.profile_result['distance']-event.xdata)))
        self.show_sample(i)

    def show_sample(self, i):
        point = QgsPointXY(*self.profile_result['coordinates'][i])
        destination = self.iface.mapCanvas().mapSettings().destinationCrs()
        if self.profile_crs.isValid() and destination != self.profile_crs:
            point = QgsCoordinateTransform(self.profile_crs, destination, QgsProject.instance()).transform(point)
        self.marker.setCenter(point); self.marker.show()
        if self.chart_cursor:
            distance = self.profile_result['distance'][i]
            self.chart_cursor.set_xdata([distance, distance]); self.chart_cursor.set_visible(True)
            self.plot.draw_idle()
        values = ', '.join(f"波段{b['band']}={b['values'][i]:.6g}" for b in self.profile_result['bands'])
        self.info.setText(f"累计像素距离={self.profile_result['distance'][i]:.6g}; {values}")

    def map_hover(self, point):
        import numpy as np
        if self.profile_result is None or self.profile_points is None:
            return
        canvas = self.iface.mapCanvas(); destination = canvas.mapSettings().destinationCrs()
        source_point = point
        if self.profile_crs.isValid() and destination != self.profile_crs:
            source_point = QgsCoordinateTransform(destination, self.profile_crs, QgsProject.instance()).transform(point)
        i = int(np.argmin(np.sum((self.profile_points-[source_point.x(), source_point.y()])**2, axis=1)))
        nearest = QgsPointXY(*self.profile_points[i])
        if self.profile_crs.isValid() and destination != self.profile_crs:
            nearest = QgsCoordinateTransform(self.profile_crs, destination, QgsProject.instance()).transform(nearest)
        if (nearest.x()-point.x())**2+(nearest.y()-point.y())**2 <= (12*canvas.mapUnitsPerPixel())**2:
            self.show_sample(i)

    def cancel_task(self):
        if self.task: self.task.cancel()

    def clear(self, *_):
        self.cancel_task()
        self.regions.clear(); self.profile_result = None; self.profile_points = None
        self.clear_overlays()
        if self.marker: self.marker.hide()
        if self.dock: self.redraw()

    def clear_overlays(self):
        for _, _, band in self.overlays:
            self.iface.mapCanvas().scene().removeItem(band)
        self.overlays.clear()

    def refresh_overlays(self):
        for geometry, crs, band in self.overlays:
            band.setToGeometry(geometry, crs)

    def release_tool(self):
        if self.tool:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() is self.tool:
                canvas.unsetMapTool(self.tool)
                if self.previous_tool: canvas.setMapTool(self.previous_tool)
            self.tool.dispose(); self.tool = None

    def visibility(self, visible):
        for _, _, band in self.overlays: band.setVisible(visible)
        if not visible:
            self.release_tool()
            if self.marker: self.marker.hide()

    def unload(self):
        if self.task:
            self.task.callback = None; self.task.progressChanged.disconnect(); self.task.cancel()
        self.release_tool()
        self.clear_overlays()
        self.iface.removePluginRasterMenu("Toolbox", self.action); self.iface.removeToolBarIcon(self.action)
        if self.marker: self.iface.mapCanvas().scene().removeItem(self.marker)
        if self.dock:
            self.iface.mapCanvas().destinationCrsChanged.disconnect(self.refresh_overlays)
            self.config.setValue("component", self.mode.currentData())
            self.config.setValue("compare", self.compare.isChecked())
            self.config.setValue("smooth", self.smooth.isChecked())
            self.iface.removeDockWidget(self.dock); self.dock.deleteLater()
        self.config.sync()
