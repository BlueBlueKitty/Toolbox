"""QGIS-native acquisition UI. Workers receive snapshots, never live QGIS layers."""
from pathlib import Path
import tempfile
from qgis.PyQt.QtCore import Qt, QObject, QEvent, QTimer
from qgis.PyQt.QtGui import QAction, QColor, QIcon
from qgis.PyQt.QtWidgets import (QAbstractSpinBox, QApplication, QButtonGroup, QComboBox, QDockWidget, QDoubleSpinBox,
    QDialog, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea, QScrollBar, QSizePolicy, QVBoxLayout, QWidget)
from qgis.core import (QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsGeometry, QgsProject, QgsRasterLayer, QgsRectangle, QgsVectorLayer, QgsWkbTypes,
    QgsLineSymbol, QgsMarkerSymbol, QgsMarkerLineSymbolLayer)
from qgis.gui import QgsMapLayerComboBox, QgsRubberBand
from .runtime import Capture, Task, settings
from .maps import add_basemap, geometry_bounds, is_basemap
from .admin_dialog import AdministrativeRegionDialog
from .core.sources import SOURCES, collect, validate_bounds, wgs84_extent
from .core.multisource import LAYERS, CATEGORICAL, collect_multi
from .core.processing import acquire, output_exists, publish_output, publish_outputs
from .core.online import DATASETS, download
from .core.vector import VECTOR_SOURCES, clip_vector


class LogView(QPlainTextEdit):
    """Follow new messages only while the reader is already at the bottom."""
    def appendPlainText(self, text):
        bar=self.verticalScrollBar();position=bar.value();follow=position>=bar.maximum()
        super().appendPlainText(text)
        if not follow:bar.setValue(position)


class PanelWheelFilter(QObject):
    """Route wheel gestures from every page child, with bounded nested log scroll."""
    def __init__(self, scroll, log):
        super().__init__(scroll);self.scroll=scroll;self.log=log

    def eventFilter(self, field, event):
        if event.type()==QEvent.Type.Wheel:
            # Native popup lists and actual scrollbars retain their own controls.
            if QApplication.activePopupWidget() is not None or isinstance(field,QScrollBar):
                return False
            if field is self.log or self.log.isAncestorOf(field):
                direction=event.angleDelta().y() or event.pixelDelta().y()
                bar=self.log.verticalScrollBar()
                if (direction>0 and bar.value()>bar.minimum()) or (direction<0 and bar.value()<bar.maximum()):
                    return False
                if event.angleDelta().x() or event.pixelDelta().x():return False
            QApplication.sendEvent(self.scroll.viewport(),event)
            return True
        return super().eventFilter(field,event)


class Plugin:
    def __init__(self, iface):
        self.iface, self.dock, self.task, self.tool = iface, None, None, None
        self.previous_tool = None
        self.outline = None
        self.input_raster=None
        self.active=True
        self.config = settings("raster_acquisition")

    def initGui(self):
        self.action = QAction(
            QIcon(str(Path(__file__).with_name("icon.svg"))),
            "栅格数据获取",
            self.iface.mainWindow(),
        )
        self.action.triggered.connect(self.show)
        self.iface.addPluginToRasterMenu("Toolbox", self.action); self.iface.addToolBarIcon(self.action)

    def show(self):
        first_open=self.dock is None
        if first_open:self.build()
        try:
            add_basemap("OpenStreetMap")
            self.filter_range_layers()
        except Exception:
            self.log.appendPlainText("无法加载 OpenStreetMap 底图，请检查 QGIS 网络与图层设置。")
        self.dock.show(); self.dock.raise_()
        if first_open:
            page=self.panel_scroll.widget()
            page.ensurePolished();page.layout().activate()
            # Size the first opening around the complete page, including the
            # log and cancel button, rather than an arbitrary dock height.
            width=820
            height=page.sizeHint().height()+self.dock.height()-self.panel_scroll.height()+4
            if self.dock.isFloating():
                self.dock.resize(width,height)
            else:
                # QMainWindow owns docked geometry. Direct resize can extend the
                # viewport below the window, leaving the last controls unreachable.
                window=self.iface.mainWindow()
                window.resizeDocks([self.dock],[width],Qt.Orientation.Horizontal)
                window.resizeDocks([self.dock],[height],Qt.Orientation.Vertical)
        self.fit_floating_dock()

    def button(self, layout, title, callback):
        button = QPushButton(title); button.clicked.connect(callback); layout.addWidget(button)
        return button

    def build(self):
        self.dock = QDockWidget("栅格数据获取", self.iface.mainWindow()); self.dock.setObjectName("ToolboxRasterAcquisition")
        self.dock.setMinimumSize(240,180)
        self.dock.topLevelChanged.connect(lambda _:QTimer.singleShot(0,self.fit_floating_dock))
        body = QWidget(); layout = QVBoxLayout(body)
        # The scroll page follows its intrinsic content height, not the viewport
        # height. Otherwise Qt distributes spare height into nested log labels.
        body.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.controls = QWidget(); controls = QVBoxLayout(self.controls)
        self.controls.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Maximum)
        self.region_layer = QgsMapLayerComboBox(); controls.addWidget(QLabel("研究区范围来源")); controls.addWidget(self.region_layer)
        self.region_layer.setAllowEmptyLayer(True,"选择研究区图层")
        row = QHBoxLayout()
        self.button(row, "图层范围", self.layer_bounds); self.button(row, "当前视图", self.view_bounds)
        self.button(row, "地图框选", self.capture); controls.addLayout(row)
        row = QHBoxLayout(); self.button(row, "栅格/矢量文件", self.file_bounds)
        self.button(row, "GAMMA PAR", self.par_bounds); self.button(row, "行政区", self.admin_bounds)
        controls.addLayout(row)
        self.compass_grid=QGridLayout();self.coordinates=[]
        positions=[(1,0),(2,1),(1,2),(0,1)]
        for label, key, minimum, maximum in [("西", "west", -180, 180), ("南", "south", -90, 90),
                                             ("东", "east", -180, 180), ("北", "north", -90, 90)]:
            spin = QDoubleSpinBox(); spin.setRange(minimum, maximum); spin.setDecimals(8)
            spin.setValue(self.config.value(key, 0, type=float)); self.coordinates.append(spin)
            spin.setPrefix(label+"：")
            spin.valueChanged.connect(self.manual_bounds_changed)
            self.compass_grid.addWidget(spin,*positions[len(self.coordinates)-1])
        controls.addLayout(self.compass_grid)
        form=QFormLayout()
        self.method = QComboBox(); self.method.addItems(["本地数据", "OpenTopography 在线 DEM", "本地全球矢量"])
        self.method.setCurrentIndex(self.config.value("method", 0, type=int))
        form.addRow("获取方式", self.method)
        self.source = QComboBox()
        for source in SOURCES: self.source.addItem(source.title, source.key)
        self.source.setCurrentIndex(max(0, self.source.findData(self.config.value("source", "srtm"))))
        form.addRow("本地产品", self.source)
        self.vector_source = QComboBox()
        for item in VECTOR_SOURCES: self.vector_source.addItem(item.title, item.key)
        self.vector_source.setCurrentIndex(max(0, self.vector_source.findData(self.config.value('vector_source', 'grit'))))
        form.addRow('矢量产品', self.vector_source)
        self.vector_path = QLineEdit(); row = QHBoxLayout(); row.addWidget(self.vector_path)
        self.button(row, '浏览…', self.browse_vector); form.addRow('矢量数据文件', row)
        self.folder = QLineEdit(); row = QHBoxLayout(); row.addWidget(self.folder)
        self.button(row, "浏览…", self.browse_folder); form.addRow("产品根目录", row)
        self.datum = QComboBox(); self.datum.addItem("EGM2008 正高", "EGM"); self.datum.addItem("WGS84 椭球高", "W84")
        self.datum.setCurrentIndex(max(0, self.datum.findData(self.config.value('edem_datum', 'EGM'))))
        form.addRow("EDEM 高程基准", self.datum)
        self.resampling = QComboBox(); self.resampling.addItem("双线性", "bilinear"); self.resampling.addItem("最近邻", "near")
        self.resampling.setToolTip("分类数据使用最近邻；多图层产品中的分类图层也使用最近邻。")
        form.addRow("重采样", self.resampling)
        self.dataset = QComboBox(); self.dataset.addItems(DATASETS)
        self.dataset.setCurrentText(self.config.value("dataset", "COP30")); form.addRow("在线产品", self.dataset)
        self.api_key = QLineEdit(); self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setText(self.config.value("api_key", ""))
        row=QHBoxLayout();row.addWidget(self.api_key)
        self.api_key_link=QLabel('<a href="https://portal.opentopography.org/myopentopo">获取 API Key</a>')
        self.api_key_link.setOpenExternalLinks(True);row.addWidget(self.api_key_link);form.addRow("API Key",row)
        self.api_key.editingFinished.connect(self.save_api_key)
        self.config.remove("output")
        self.output = QLineEdit(); row = QHBoxLayout(); row.addWidget(self.output)
        self.button(row, "浏览…", self.browse_output); self.output_label=QLabel("输出 GeoTIFF"); form.addRow(self.output_label, row)
        controls.addLayout(form)
        self.output_modes=QButtonGroup(self.controls)
        self.merge_only=QRadioButton("仅合并瓦片")
        self.clip=QRadioButton("裁剪至研究区范围")
        self.align_reference=QRadioButton("裁剪重采样至输入栅格文件相同范围和分辨率")
        self.align_reference.setToolTip("输出与参考栅格使用相同的坐标系、完整范围、行列数和像元网格。")
        self.merge_only.setToolTip("仅合并研究区命中的可用瓦片，保留完整瓦片范围，不裁剪、不匹配参考网格。")
        row=QHBoxLayout()
        for index,button in enumerate((self.merge_only,self.clip,self.align_reference)):
            self.output_modes.addButton(button,index);row.addWidget(button)
        self.clip.setChecked(True)
        controls.addLayout(row)
        row = QHBoxLayout(); self.button(row, "检查瓦片", lambda: self.start(preview=True))
        self.button(row, "开始获取", lambda: self.start(preview=False)); controls.addLayout(row)
        layout.addWidget(self.controls)
        log_panel=QWidget();log_layout=QVBoxLayout(log_panel);log_layout.setContentsMargins(0,0,0,0)
        log_panel.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Maximum)
        log_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        log_label=QLabel("运行日志")
        log_label.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
        log_layout.addWidget(log_label)
        self.log = LogView(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(20000)
        self.log.setFixedHeight(110)
        self.log.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.log.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        log_layout.addWidget(self.log);layout.addWidget(log_panel)
        self.progress_status=QLabel();layout.addWidget(self.progress_status)
        self.progress = QProgressBar(); layout.addWidget(self.progress)
        self.button(layout, "取消任务", self.cancel)
        self.panel_scroll=QScrollArea();self.panel_scroll.setWidgetResizable(True)
        self.panel_scroll.setMinimumSize(0,0)
        self.panel_scroll.setSizeAdjustPolicy(QScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.panel_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.panel_scroll.setWidget(body)
        self.wheel_filter=PanelWheelFilter(self.panel_scroll,self.log)
        # Watching only spin/combo boxes misses line edits, labels, containers
        # and the log viewport: those can swallow the parent's wheel event.
        for child in [body]+body.findChildren(QWidget):
            child.installEventFilter(self.wheel_filter)
        for field in self.controls.findChildren(QComboBox)+self.controls.findChildren(QAbstractSpinBox):
            field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.dock.setWidget(self.panel_scroll); self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.source.currentIndexChanged.connect(self.source_changed)
        self.vector_source.currentIndexChanged.connect(self.vector_source_changed)
        self.vector_path.editingFinished.connect(self.save_vector_path)
        self.method.currentIndexChanged.connect(self.mode_changed)
        self.folder.editingFinished.connect(self.save_folder)
        self.dock.visibilityChanged.connect(self.visibility)
        QgsProject.instance().layersAdded.connect(self.filter_range_layers)
        QgsProject.instance().layersRemoved.connect(self.filter_range_layers)
        self.outline = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.PolygonGeometry)
        self.outline.setColor(QColor(255, 110, 20, 65)); self.outline.setWidth(2)
        self.source_changed(); self.vector_source_changed(); self.mode_changed(); self.update_output_options(); self.update_outline()
        self.filter_range_layers()
        self.iface.mapCanvas().destinationCrsChanged.connect(self.update_outline)

    def source_changed(self, *_):
        source = SOURCES[self.source.currentIndex()]
        default = str(Path("D:/Global_Data")/source.folder) if __import__('os').name == 'nt' else ""
        self.folder.setText(self.config.value("roots/"+source.key, default))
        self.resampling.setCurrentIndex(self.resampling.findData(source.resampling))
        self.mode_changed()

    def vector_source_changed(self, *_):
        source = VECTOR_SOURCES[self.vector_source.currentIndex()]
        self.vector_path.setText(self.config.value('vectors/' + source.key, source.path))

    def save_vector_path(self):
        self.config.setValue('vectors/' + self.vector_source.currentData(), self.vector_path.text())

    def browse_vector(self):
        path, _ = QFileDialog.getOpenFileName(self.dock, '选择矢量数据文件', self.vector_path.text(), '矢量数据 (*.gpkg *.shp)')
        if path: self.vector_path.setText(path); self.save_vector_path()

    def mode_changed(self, *_):
        local = self.method.currentIndex() == 0
        vector = self.method.currentIndex() == 2
        if (not local and self.merge_only.isChecked()) or (vector and self.align_reference.isChecked()):self.clip.setChecked(True)
        self.merge_only.setEnabled(local)
        self.source.setEnabled(local); self.folder.setEnabled(local)
        self.vector_source.setEnabled(vector); self.vector_path.setEnabled(vector)
        self.clip.setEnabled(not vector); self.align_reference.setEnabled(not vector and bool(self.input_raster))
        multi = local and self.source.currentData() in LAYERS
        self.datum.setEnabled(local and self.source.currentData() == 'edem')
        self.output_label.setText('输出 GeoPackage' if vector else ('输出目录' if multi else '输出 GeoTIFF'))
        self.api_key.setEnabled(not local and not vector); self.dataset.setEnabled(not local and not vector)
        categorical = local and SOURCES[self.source.currentIndex()].categorical
        if categorical: self.resampling.setCurrentIndex(self.resampling.findData("near"))
        elif not local and not self.resampling.isEnabled(): self.resampling.setCurrentIndex(self.resampling.findData("bilinear"))
        self.resampling.setEnabled(not categorical and not vector)

    def save_folder(self):
        self.config.setValue("roots/"+self.source.currentData(), self.folder.text())

    def browse_folder(self):
        path = QFileDialog.getExistingDirectory(self.dock, "选择产品根目录", self.folder.text())
        if path: self.folder.setText(path); self.save_folder()

    def browse_output(self):
        directory = self.config.value('output_browse_directory', '')
        if self.method.currentIndex() == 0 and self.source.currentData() in LAYERS:
            path = QFileDialog.getExistingDirectory(self.dock, '选择输出目录', directory)
            if path:
                self.output.setText(path)
                self.config.setValue('output_browse_directory', path); self.config.sync()
            return
        vector = self.method.currentIndex() == 2
        path, _ = QFileDialog.getSaveFileName(self.dock, '保存 GeoPackage' if vector else '保存 GeoTIFF', directory, 'GeoPackage (*.gpkg)' if vector else 'GeoTIFF (*.tif)',
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.output.setText(path)
            self.config.setValue('output_browse_directory', str(Path(path).parent)); self.config.sync()

    def set_input_raster(self, path):
        self.input_raster=str(path) if path else None
        self.update_output_options()

    def manual_bounds_changed(self, *_):
        self.set_input_raster(None);self.update_outline()

    def save_api_key(self):
        self.config.setValue("api_key",self.api_key.text().strip());self.config.sync()

    def update_output_options(self, *_):
        path=self.input_raster
        available=False
        if path and Path(path).is_file():
            try:
                wgs84_extent(path)
                available=True
            except Exception:
                pass
        if not available and self.align_reference.isChecked():self.clip.setChecked(True)
        self.align_reference.setEnabled(available and self.method.currentIndex() != 2)

    def filter_range_layers(self, *_):
        current=self.region_layer.currentLayer()
        excluded=[layer for layer in QgsProject.instance().mapLayers().values() if is_basemap(layer)]
        self.region_layer.setExceptedLayerList(excluded)
        if current in excluded or self.region_layer.currentLayer() in excluded:
            self.region_layer.setLayer(None)

    def bounds(self):
        bounds = tuple(spin.value() for spin in self.coordinates); validate_bounds(bounds)
        return bounds

    def set_bounds(self, bounds, zoom=True, input_raster=None):
        validate_bounds(bounds)
        for spin, value in zip(self.coordinates, bounds): spin.blockSignals(True); spin.setValue(value); spin.blockSignals(False)
        self.update_outline()
        self.set_input_raster(input_raster)
        if zoom:
            box=QgsRectangle(bounds[0],bounds[1],bounds[2],bounds[3])
            transform=QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"),
                self.iface.mapCanvas().mapSettings().destinationCrs(),QgsProject.instance())
            box=transform.transformBoundingBox(box)
            box.scale(1.1);self.iface.mapCanvas().setExtent(box);self.iface.mapCanvas().refresh()

    def update_outline(self, *_):
        if self.outline is None: return
        try:
            west, south, east, north = self.bounds()
            geometry = QgsGeometry.fromRect(QgsRectangle(west, south, east, north)).densifyByCount(32)
            geometry.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"),
                self.iface.mapCanvas().mapSettings().destinationCrs(), QgsProject.instance()))
            self.outline.setToGeometry(geometry)
        except ValueError: self.outline.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        except Exception as exc: self.log.appendPlainText(str(exc))

    def guarded_bounds(self, geometry, crs, zoom=True, input_raster=None):
        try:
            self.set_bounds(geometry_bounds(geometry, crs),zoom=zoom,input_raster=input_raster)
            return True
        except Exception as exc: QMessageBox.warning(self.dock, "范围错误", str(exc))
        return False

    def layer_bounds(self):
        layer = self.region_layer.currentLayer()
        if layer and not is_basemap(layer):
            path=layer.source() if isinstance(layer,QgsRasterLayer) and layer.providerType()=="gdal" else None
            self.guarded_bounds(QgsGeometry.fromRect(layer.extent()), layer.crs(),input_raster=path)

    def view_bounds(self):
        canvas = self.iface.mapCanvas(); self.guarded_bounds(QgsGeometry.fromRect(canvas.extent()), canvas.mapSettings().destinationCrs(),zoom=False)

    def capture(self):
        self.release_tool(); canvas = self.iface.mapCanvas(); self.previous_tool = canvas.mapTool()
        self.tool = Capture(canvas)
        self.tool.captured.connect(lambda geometry: self.guarded_bounds(geometry, canvas.mapSettings().destinationCrs()))
        canvas.setMapTool(self.tool)

    def file_bounds(self):
        path, _ = QFileDialog.getOpenFileName(self.dock, "选择研究区文件", "", "空间数据 (*.tif *.tiff *.vrt *.gpkg *.shp *.geojson *.kml)")
        if not path: return
        try:
            layer = QgsVectorLayer(path, "范围", "ogr")
            if layer.isValid(): self.guarded_bounds(QgsGeometry.fromRect(layer.extent()), layer.crs())
            else:
                self.set_bounds(wgs84_extent(path),input_raster=path)
        except Exception as exc: QMessageBox.warning(self.dock, "范围错误", str(exc))

    def par_bounds(self):
        path, _ = QFileDialog.getOpenFileName(self.dock, "选择 GAMMA PAR", "", "PAR (*.par *.par*);;所有文件 (*)")
        if not path: return
        try:
            from .core.gamma import compute_slc_footprint, parse_par_file
            params = parse_par_file(path).params
            if all(key in params for key in ("corner_lat", "corner_lon", "post_lat", "post_lon")):
                width = int(params.get("width", 0)); height = int(params.get("nlines", params.get("azimuth_lines", 0)))
                if width <= 0 or height <= 0: raise ValueError("PAR 缺少有效尺寸")
                x, y = float(params['corner_lon']), float(params['corner_lat'])
                xx, yy = x+width*float(params['post_lon']), y+height*float(params['post_lat'])
                west,south,east,north=min(x,xx),min(y,yy),max(x,xx),max(y,yy)
            else:
                result = compute_slc_footprint(path)
                points = list(result.corners.values())
                west,south,east,north=(min(p[0] for p in points),min(p[1] for p in points),
                                       max(p[0] for p in points),max(p[1] for p in points))
            # Match the desktop acquisition tool: display and acquire with a
            # 0.1-degree margin on every side, clipped to valid WGS84 limits.
            self.set_bounds((max(-180.,west-.1),max(-90.,south-.1),
                             min(180.,east+.1),min(90.,north+.1)))
            self.log.appendPlainText("GAMMA PAR 范围已向四周各外扩 0.1°，显示和获取均使用外扩范围。")
        except Exception as exc: QMessageBox.warning(self.dock, "PAR 范围错误", str(exc))

    def admin_bounds(self):
        try:
            dialog=AdministrativeRegionDialog(self.dock)
            if dialog.exec()==QDialog.DialogCode.Accepted:self.set_bounds(dialog.selected_bounds())
        except Exception as exc: QMessageBox.warning(self.dock, "行政区错误", str(exc))

    def submit(self, title, work, callback, cleanup=None):
        self.controls.setEnabled(False); self.update_progress(0,"正在处理…")
        self.task = Task(title, work, callback, cleanup=cleanup)
        self.task.progressDetail.connect(self.update_progress)
        QgsApplication.taskManager().addTask(self.task)

    def update_progress(self,value,message=""):
        """Update widgets on the GUI thread, including unknown-size downloads."""
        self.progress.setRange(0,0 if value<0 else 100)
        if value>=0:self.progress.setValue(int(value))
        if message:self.progress_status.setText(message)

    def start(self, preview=False):
        if self.task: return
        try:
            reference=None
            if self.align_reference.isChecked():
                reference=self.input_raster
                if not reference:raise ValueError("请通过栅格文件选择研究区范围")
                bounds=wgs84_extent(reference)
                self.set_bounds(bounds,zoom=False,input_raster=reference)
            else:bounds=self.bounds()
            self.save_folder()
            output = self.output.text().strip()
            if self.method.currentIndex() == 2:
                self.start_vector(bounds, output, preview)
                return
            source = SOURCES[self.source.currentIndex()]
            multi = self.method.currentIndex() == 0 and source.key in LAYERS
            if multi:
                self.start_multi(source, bounds, reference, output, preview)
                return
            overwrite=False
            if not preview:
                if not output: raise ValueError("请选择输出 GeoTIFF")
                if Path(output).suffix.lower() not in (".tif", ".tiff"): raise ValueError("输出必须为 GeoTIFF")
                if self.input_raster and Path(output).resolve()==Path(self.input_raster).resolve():
                    raise ValueError("输出不能覆盖研究区输入栅格")
                if output_exists(output):
                    answer=QMessageBox.question(self.dock,"替换输出文件",f"输出文件已存在：\n{output}\n是否替换？",
                        QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
                    if answer!=QMessageBox.StandardButton.Yes:return
                    overwrite=True
            source = SOURCES[self.source.currentIndex()]
            resampling = "near" if source.categorical and self.method.currentIndex() == 0 else self.resampling.currentData()
            options = dict(bounds=bounds, clip=self.clip.isChecked(), reference=reference, resampling=resampling)
            self.persist()
            if self.method.currentIndex() == 0:
                folder = self.folder.text(); allow_missing = self.merge_only.isChecked()
                def checked(result, error):
                    self.task = None; self.controls.setEnabled(True)
                    if error: self.log.appendPlainText(error); return
                    self.log.appendPlainText("\n".join(result['details']))
                    if preview: return
                    if result['missing'] and not allow_missing:
                        self.log.appendPlainText("存在缺失瓦片，无法完整裁剪。可选择‘仅合并瓦片’合并已有瓦片。"); return
                    if any(not str(path).startswith('/vsi') and Path(path).resolve()==Path(output).resolve() for path in result['files']):
                        self.log.appendPlainText("输出不能覆盖输入瓦片");return
                    self.run_staged("本地栅格获取",output,overwrite,
                        lambda staged,cancel,progress:acquire(result['files'],staged,cancel=cancel,progress=progress,**options))
                self.submit("检查本地瓦片", lambda cancel, progress: collect(source, folder, bounds, cancel, progress), checked)
            else:
                if preview: raise ValueError("在线模式直接开始获取，由服务检查覆盖和额度")
                dataset, key = self.dataset.currentText(), self.api_key.text()
                if not key.strip(): raise ValueError("请输入 OpenTopography API Key")
                def work(staged, cancel, progress):
                    progress(-1,"正在请求 OpenTopography，等待服务器生成 DEM…")
                    with tempfile.TemporaryDirectory(prefix="toolbox_online_") as directory:
                        def transfer(received,total):
                            size=f"{received/1048576:.2f} MB"
                            if total:
                                percent=min(100.,received*100/total)
                                progress(percent*.6,f"正在下载 DEM：{percent:.1f}%（{size} / {total/1048576:.2f} MB）")
                            else:progress(-1,f"正在下载 DEM：已接收 {size}（服务器未提供总大小）")
                        path = download(dataset, key, bounds, str(Path(directory)/"download.tif"), cancel,
                                        transfer=transfer)
                        progress(60,"下载完成，正在裁剪/重采样…")
                        return acquire([path], staged, cancel=cancel,
                                       progress=lambda value: progress(60+value*.4), **options)
                self.run_staged("在线栅格获取",output,overwrite,work)
        except Exception as exc: QMessageBox.warning(self.dock, "获取错误", str(exc))

    def start_vector(self, bounds, output, preview):
        if preview: raise ValueError('矢量数据请直接点击“开始获取”')
        source = VECTOR_SOURCES[self.vector_source.currentIndex()]
        path = self.vector_path.text().strip()
        if not output or Path(output).suffix.lower() != '.gpkg': raise ValueError('请选择 GeoPackage 输出文件')
        if Path(path).resolve() == Path(output).resolve(): raise ValueError('输出不能覆盖源数据')
        if any(isinstance(layer, QgsVectorLayer) and Path(layer.source().split('|')[0]).resolve() == Path(output).resolve()
               for layer in QgsProject.instance().mapLayers().values()):
            raise ValueError('输出已在当前工程中加载，请先移除该图层再替换')
        overwrite = output_exists(output)
        if overwrite:
            answer = QMessageBox.question(self.dock, '替换输出文件', f'输出文件已存在：\n{output}\n是否替换？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes: return
        self.save_vector_path(); self.persist()
        parent = Path(output).parent; parent.mkdir(parents=True, exist_ok=True)
        stage = tempfile.TemporaryDirectory(prefix='toolbox_pending_', dir=parent)
        staged = str(Path(stage.name) / Path(output).name)
        try:
            self.submit('全球矢量裁剪', lambda cancel, progress: clip_vector(source, path, staged, bounds, cancel, progress),
                lambda result, error: self.completed_vector(result, error, output, overwrite, source), cleanup=stage.cleanup)
        except Exception:
            stage.cleanup(); raise

    def completed_vector(self, staged, error, output, overwrite, source):
        self.task = None; self.controls.setEnabled(True); self.mode_changed(); self.progress.setRange(0, 100)
        if error:
            self.progress_status.setText(error); self.log.appendPlainText(error); return
        try:
            publish_output(staged, output, overwrite)
            layer = QgsVectorLayer(output + '|layername=' + source.key, source.title, 'ogr')
            if not layer.isValid(): raise ValueError('文件已保存，但 QGIS 无法加载图层')
            if source.key == 'grit':
                symbol = QgsLineSymbol.createSimple({'line_color': '35,105,200,255', 'line_width': '0.35'})
                arrows = QgsMarkerLineSymbolLayer.create({'placement': 'centralpoint', 'rotate': '1'})
                arrows.setSubSymbol(QgsMarkerSymbol.createSimple({'name': 'filled_arrowhead', 'color': '35,105,200,255', 'outline_color': '35,105,200,255', 'size': '3'}))
                symbol.appendSymbolLayer(arrows); layer.renderer().setSymbol(symbol)
            elif source.key == 'gdw':
                layer.renderer().setSymbol(QgsMarkerSymbol.createSimple({'name': 'star', 'color': '230,30,30,255', 'outline_color': '150,0,0,255', 'size': '3'}))
            if source.key in ('grit', 'gdw'):
                message, ok = layer.saveDefaultStyle()
                if not ok: self.log.appendPlainText('样式未能保存到文件：' + message)
            QgsProject.instance().addMapLayer(layer)
            self.log.appendPlainText(f'已保存: {output}'); self.progress.setValue(100); self.progress_status.setText('获取完成')
        except Exception as exc:
            self.progress_status.setText('输出保存或加载失败'); self.log.appendPlainText(str(exc))

    def start_multi(self, source, bounds, reference, output, preview):
        datum = self.datum.currentData()
        layers = LAYERS[source.key]
        names = {layer: (f'EDEM_{datum}' if layer == 'EDEM' else layer) + '.tif' for layer in layers}
        outputs = {layer: str(Path(output)/name) for layer, name in names.items()}
        overwrite = False
        if not preview:
            if not output: raise ValueError('请选择输出目录')
            if Path(output).exists() and not Path(output).is_dir(): raise ValueError('输出路径不是目录')
            if self.input_raster and any(Path(p).resolve() == Path(self.input_raster).resolve() for p in outputs.values()):
                raise ValueError('输出不能覆盖研究区输入栅格')
            existing = [p for p in outputs.values() if output_exists(p)]
            if existing:
                answer = QMessageBox.question(self.dock, '替换输出文件', '以下输出已存在：\n' + '\n'.join(existing) + '\n是否替换？',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes: return
                overwrite = True
        folder = self.folder.text(); allow_missing = self.merge_only.isChecked()
        options = dict(bounds=bounds, clip=self.clip.isChecked(), reference=reference)
        resampling = self.resampling.currentData()
        self.persist()
        def checked(result, error):
            self.task = None; self.controls.setEnabled(True)
            if error: self.log.appendPlainText(error); return
            self.log.appendPlainText('\n'.join(result['details']))
            if preview: return
            if result['missing'] and not allow_missing:
                self.log.appendPlainText('存在缺失瓦片，无法完整裁剪。可选择“仅合并瓦片”合并已有瓦片。'); return
            if any(not paths for paths in result['files'].values()):
                self.log.appendPlainText('部分图层没有可用瓦片，无法生成完整结果。'); return
            targets = {Path(p).resolve() for p in outputs.values()}
            if any(not p.startswith('/vsi') and Path(p).resolve() in targets for paths in result['files'].values() for p in paths):
                self.log.appendPlainText('输出不能覆盖输入瓦片'); return
            Path(output).mkdir(parents=True, exist_ok=True)
            stage = tempfile.TemporaryDirectory(prefix='toolbox_pending_', dir=output)
            def work(cancel, progress):
                staged = {}
                for index, layer in enumerate(layers):
                    path = str(Path(stage.name)/names[layer])
                    acquire(result['files'][layer], path, resampling='near' if layer in CATEGORICAL else resampling,
                        cancel=cancel, progress=lambda value, i=index: progress((i+value/100)*100/len(layers)), **options)
                    staged[layer] = path
                return staged
            try:
                self.submit('多图层栅格获取', work,
                    lambda staged, error: self.completed_multi(staged, error, outputs, overwrite), cleanup=stage.cleanup)
            except Exception:
                stage.cleanup(); raise
        self.submit('检查本地瓦片', lambda cancel, progress: collect_multi(source.key, folder, bounds, datum, cancel, progress), checked)

    def completed_multi(self, staged, error, outputs, overwrite):
        self.task = None; self.controls.setEnabled(True); self.progress.setRange(0, 100)
        if error:
            self.progress_status.setText(error); self.log.appendPlainText(error); return
        canvas = self.iface.mapCanvas(); render = canvas.renderFlag(); matches = []
        targets = {Path(p).resolve() for p in outputs.values()}
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsRasterLayer) and layer.providerType() == 'gdal' and Path(layer.source().split('|')[0]).resolve() in targets:
                matches.append((layer, layer.source(), layer.name(), layer.renderer().clone() if layer.renderer() else None))
        try:
            if matches:
                canvas.setRenderFlag(False); canvas.stopRendering()
                for layer, _, name, _ in matches: layer.setDataSource('', name, 'gdal', False)
            publish_outputs(staged, outputs, overwrite)
        except Exception as exc:
            self.progress_status.setText('输出保存失败'); self.log.appendPlainText(f'输出保存失败，原文件已保留：{exc}'); return
        finally:
            for layer, path, name, renderer in matches:
                layer.setDataSource(path, name, 'gdal', False)
                if renderer and layer.isValid() and all(1 <= band <= layer.bandCount() for band in renderer.usesBands()): layer.setRenderer(renderer)
                layer.triggerRepaint()
            if matches: canvas.setRenderFlag(render); canvas.refresh()
        loaded = {Path(path).resolve() for _, path, _, _ in matches}
        for path in outputs.values():
            if Path(path).resolve() not in loaded:
                layer = QgsRasterLayer(path, Path(path).stem, 'gdal')
                if layer.isValid(): QgsProject.instance().addMapLayer(layer)
                else: self.log.appendPlainText(f'输出已保存，但 QGIS 无法加载: {path}')
            self.log.appendPlainText(f'已保存: {path}')
        self.progress.setValue(100); self.progress_status.setText('获取完成')

    def run_staged(self,title,output,overwrite,work):
        """Keep the previous output intact while cancellable processing runs."""
        parent=Path(output).parent;parent.mkdir(parents=True,exist_ok=True)
        stage=tempfile.TemporaryDirectory(prefix="toolbox_pending_",dir=parent)
        path=str(Path(stage.name)/Path(output).name)
        try:
            self.submit(title,lambda cancel,progress:work(path,cancel,progress),
                lambda path,error:self.completed(path,error,output,overwrite),cleanup=stage.cleanup)
        except Exception:
            stage.cleanup();raise

    def publish_result(self,staged,output,overwrite):
        """Release loaded GDAL handles only for the short, rollback-safe commit."""
        canvas=self.iface.mapCanvas();render=canvas.renderFlag()
        matches=[]
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer,QgsRasterLayer) and layer.providerType()=="gdal" and Path(layer.source().split('|')[0]).resolve()==Path(output).resolve():
                matches.append((layer,layer.source(),layer.name(),layer.renderer().clone() if layer.renderer() else None))
        try:
            if matches:
                canvas.setRenderFlag(False);canvas.stopRendering()
                for layer,_,name,_ in matches:layer.setDataSource("",name,"gdal",False)
            publish_output(staged,output,overwrite=overwrite)
        finally:
            for layer,source,name,renderer in matches:
                layer.setDataSource(source,name,"gdal",False)
                if renderer and layer.isValid() and all(1<=band<=layer.bandCount() for band in renderer.usesBands()):
                    layer.setRenderer(renderer)
                layer.triggerRepaint()
            if matches:canvas.setRenderFlag(render);canvas.refresh()
        return bool(matches)

    def completed(self, path, error, output, overwrite):
        self.task = None; self.controls.setEnabled(True)
        self.progress.setRange(0,100)
        if error:
            self.progress_status.setText(error);self.log.appendPlainText(error); return
        try:
            reloaded=self.publish_result(path,output,overwrite)
            if not reloaded:
                layer = QgsRasterLayer(output, Path(output).stem, "gdal")
                if layer.isValid(): QgsProject.instance().addMapLayer(layer)
                else: self.log.appendPlainText("输出已保存，但 QGIS 无法加载")
            self.log.appendPlainText(f"已保存: {output}"); self.progress.setValue(100)
            self.progress_status.setText("获取完成")
        except Exception as exc:
            self.progress_status.setText("输出保存失败")
            self.log.appendPlainText(f"替换输出失败，原文件已保留：{exc}")

    def persist(self):
        for key, spin in zip(("west", "south", "east", "north"), self.coordinates): self.config.setValue(key, spin.value())
        for key, value in [("source", self.source.currentData()),
                           ("edem_datum", self.datum.currentData()),
                           ("dataset", self.dataset.currentText()), ("api_key", self.api_key.text()),
                           ("method", self.method.currentIndex()), ("vector_source", self.vector_source.currentData())]: self.config.setValue(key, value)
        for key in ("clip","align_reference","partial","reference"):self.config.remove(key)
        self.config.sync()

    def cancel(self):
        if self.task: self.task.cancel()

    def release_tool(self):
        if self.tool:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() is self.tool:
                canvas.unsetMapTool(self.tool)
                if self.previous_tool: canvas.setMapTool(self.previous_tool)
            self.tool.dispose(); self.tool = None

    def visibility(self, visible):
        if self.outline: self.outline.setVisible(visible)
        if not visible: self.release_tool()
        else:QTimer.singleShot(0,self.fit_floating_dock)

    def fit_floating_dock(self):
        """A floating dock must leave its scrollbar and bottom controls on screen."""
        if not self.active or self.dock is None or not self.dock.isFloating() or not self.dock.isVisible():return
        available=self.dock.screen().availableGeometry()
        frame=self.dock.frameGeometry();geometry=self.dock.geometry()
        width=min(self.dock.width(),max(240,available.width()-(frame.width()-geometry.width())))
        height=min(self.dock.height(),max(180,available.height()-(frame.height()-geometry.height())))
        self.dock.resize(width,height)
        frame=self.dock.frameGeometry()
        x=max(available.left(),min(frame.left(),available.right()-frame.width()+1))
        y=max(available.top(),min(frame.top(),available.bottom()-frame.height()+1))
        self.dock.move(x,y)

    def unload(self):
        self.active=False
        if self.task:
            self.task.callback = None; self.task.progressDetail.disconnect(); self.task.cancel()
        self.release_tool()
        self.iface.removePluginRasterMenu("Toolbox", self.action); self.iface.removeToolBarIcon(self.action)
        if self.dock:
            QgsProject.instance().layersAdded.disconnect(self.filter_range_layers)
            QgsProject.instance().layersRemoved.disconnect(self.filter_range_layers)
            self.iface.mapCanvas().destinationCrsChanged.disconnect(self.update_outline)
            self.persist(); self.iface.removeDockWidget(self.dock); self.dock.deleteLater()
        if self.outline: self.iface.mapCanvas().scene().removeItem(self.outline)
