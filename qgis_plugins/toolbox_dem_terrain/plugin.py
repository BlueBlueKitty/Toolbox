"""DEM terrain dock and QGIS plugin lifecycle."""
import json
import math
from pathlib import Path

from qgis.PyQt.QtCore import QSize, Qt, QTimer
from qgis.PyQt.QtGui import QAction, QIcon, QLinearGradient, QPainter, QPixmap
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDockWidget, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)
from qgis.core import Qgis, QgsApplication, QgsMapLayerProxyModel, QgsProject, QgsRasterLayer
from qgis.gui import QgsMapLayerComboBox
from . import core
from .tasks import HillshadeTask


class Plugin:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None

    def initGui(self):
        self.action = QAction(QIcon(str(Path(__file__).with_name('icon.svg'))), 'DEM 地貌渲染', self.iface.mainWindow())
        self.action.triggered.connect(self.show)
        self.iface.addPluginToRasterMenu('Toolbox', self.action)
        self.iface.addToolBarIcon(self.action)

    def show(self):
        first_show = self.dock is None
        if first_show:
            self.dock = TerrainDock(self.iface)
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.show(); self.dock.raise_()
        if first_show:
            # QMainWindow initially divides space between stacked docks only after layout.
            QTimer.singleShot(0, self._fit_initial_height)

    def _fit_initial_height(self, attempts=4):
        if self.dock is None or self.dock.isHidden() or self.dock.isFloating():
            return
        scroll = self.dock.widget()
        chrome = max(0, self.dock.height() - scroll.viewport().height())
        required = scroll.widget().sizeHint().height() + chrome + 12
        deficit = required - self.dock.height()
        if deficit > 0 and attempts:
            self.iface.mainWindow().resizeDocks(
                [self.dock], [self.dock.height() + deficit * 2 + 8], Qt.Orientation.Vertical
            )
            QTimer.singleShot(0, lambda: self._fit_initial_height(attempts - 1))

    def unload(self):
        if self.dock:
            self.dock.cancel_task()
            QgsProject.instance().layersAdded.disconnect(self.dock.filter_sources)
            QgsProject.instance().layersRemoved.disconnect(self.dock.filter_sources)
            self.iface.removeDockWidget(self.dock); self.dock.deleteLater(); self.dock = None
        self.iface.removePluginRasterMenu('Toolbox', self.action)
        self.iface.removeToolBarIcon(self.action)


class TerrainDock(QDockWidget):
    def __init__(self, iface):
        super().__init__('DEM 地貌渲染', iface.mainWindow())
        self.iface = iface
        self.task = None
        self.pending = None
        self.loading = False
        self.selected_source_id = None
        self.timer = QTimer(self); self.timer.setSingleShot(True); self.timer.setInterval(350)
        self.timer.timeout.connect(self.request_hillshade)
        body = QWidget(); layout = QVBoxLayout(body); form = QFormLayout(); layout.addLayout(form)
        row = QHBoxLayout(); self.source = QgsMapLayerComboBox()
        self.source.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.source.layerChanged.connect(self.source_changed); row.addWidget(self.source)
        browse = QPushButton('导入'); browse.clicked.connect(self.browse); row.addWidget(browse)
        form.addRow('输入 DEM', row)
        self.band = QComboBox(); self.band.currentIndexChanged.connect(self.band_changed)
        self.unit = QComboBox(); self.unit.addItem('米', 'm'); self.unit.addItem('英尺', 'ft')
        band_row = QHBoxLayout(); band_row.addWidget(self.band, 1)
        unit_label = QLabel('单位'); unit_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        band_row.addWidget(unit_label); self.unit.setMaximumWidth(100); band_row.addWidget(self.unit)
        form.addRow('高程波段', band_row)
        self.ramp = QComboBox(); self.ramp.setIconSize(QSize(120, 18))
        for name in (*core.RAMPS, *core.GMT_RAMPS):
            pix = QPixmap(120, 18); pix.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pix); grad = QLinearGradient(0, 0, 120, 0)
            for position, color in core.ramp_stops(name): grad.setColorAt(position, color)
            painter.fillRect(pix.rect(), grad); painter.end(); self.ramp.addItem(QIcon(pix), name)
        self.ramp.setCurrentText('GMT_dem4')
        self.reverse = QCheckBox('反转'); ramp_row = QHBoxLayout()
        ramp_row.addWidget(self.ramp, 1); ramp_row.addWidget(self.reverse); form.addRow('色带', ramp_row)
        self.minimum = self.number(-1e12, 1e12, 0, 3); self.maximum = self.number(-1e12, 1e12, 1, 3)
        range_values = QHBoxLayout(); range_values.addWidget(self.minimum, 1); range_values.addWidget(QLabel('至')); range_values.addWidget(self.maximum, 1)
        form.addRow('高程范围', range_values)
        range_row = QHBoxLayout()
        stat = QPushButton('最小/最大'); stat.clicked.connect(self.calculate_range); range_row.addWidget(stat)
        percent = QPushButton('2%–98%'); percent.clicked.connect(self.percentile_range); range_row.addWidget(percent)
        form.addRow('', range_row)
        self.azimuth = self.number(0, 360, 315, 1); self.altitude = self.number(0, 90, 45, 1)
        self.exaggeration = self.number(0.001, 1000, 1, 3)
        self.strength = QSpinBox(); self.strength.setRange(0, 100); self.strength.setValue(100); self.strength.setSuffix('%')
        light = QHBoxLayout(); light.addWidget(self.azimuth, 1); light.addWidget(QLabel('高度')); light.addWidget(self.altitude, 1)
        form.addRow('光照方位', light)
        relief = QHBoxLayout(); relief.addWidget(self.exaggeration, 1); relief.addWidget(QLabel('阴影')); relief.addWidget(self.strength, 1)
        form.addRow('垂直夸张', relief)
        self.status = QLabel('选择 DEM 后创建渲染；高程单位默认为米。'); self.status.setWordWrap(True); layout.addWidget(self.status)
        actions = QHBoxLayout()
        create = QPushButton('地貌渲染'); create.clicked.connect(self.create_render); actions.addWidget(create)
        reset = QPushButton('恢复默认值'); reset.clicked.connect(self.reset_defaults); actions.addWidget(reset)
        layout.addLayout(actions)
        layout.addStretch()
        # Let paired controls shrink within QGIS's narrow dock instead of forcing horizontal scrolling.
        for widget_type in (QComboBox, QDoubleSpinBox, QSpinBox, QPushButton):
            for widget in body.findChildren(widget_type):
                widget.setMinimumWidth(0)
                widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(body); self.setWidget(scroll)
        for w in (self.ramp, self.reverse, self.minimum, self.maximum, self.strength):
            signal = w.currentIndexChanged if isinstance(w, QComboBox) else w.toggled if isinstance(w, QCheckBox) else w.valueChanged
            signal.connect(self.update_style)
        for w in (self.azimuth, self.altitude, self.exaggeration, self.unit):
            signal = w.currentIndexChanged if isinstance(w, QComboBox) else w.valueChanged
            signal.connect(self.schedule_hillshade)
        QgsProject.instance().layersAdded.connect(self.filter_sources)
        QgsProject.instance().layersRemoved.connect(self.filter_sources)
        self.filter_sources()
        self.source_changed(self.source.currentLayer())

    @staticmethod
    def number(lo, hi, value, decimals):
        w = QDoubleSpinBox(); w.setRange(lo, hi); w.setDecimals(decimals); w.setValue(value); return w

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择 DEM', '', 'GeoTIFF (*.tif *.tiff)')
        if path:
            layer = QgsRasterLayer(path, Path(path).stem, 'gdal')
            if not layer.isValid(): QMessageBox.warning(self, '导入失败', '无法读取该栅格。'); return
            try:
                ds = core.dataset(layer)
                if not any(self.valid_band(ds, i) for i in range(1, ds.RasterCount + 1)):
                    raise ValueError('该栅格没有可用的高程数值波段。')
            except Exception as e: QMessageBox.warning(self, '导入失败', str(e)); return
            QgsProject.instance().addMapLayer(layer); self.source.setLayer(layer)

    def filter_sources(self, *args):
        excluded = []
        for layer in QgsProject.instance().mapLayers().values():
            if not isinstance(layer, QgsRasterLayer): continue
            try:
                ds = core.dataset(layer)
                if layer.customProperty('toolbox_dem_terrain/role', '') or not any(self.valid_band(ds, i) for i in range(1, ds.RasterCount + 1)):
                    excluded.append(layer)
            except Exception: excluded.append(layer)
        self.source.setExceptedLayerList(excluded)
        current = self.source.currentLayer()
        if (current.id() if current else None) != self.selected_source_id:
            self.source_changed(current)

    @staticmethod
    def valid_band(ds, band):
        try: core.check_band(ds, band); return True
        except ValueError: return False

    def source_changed(self, layer):
        if self.loading: return
        self.selected_source_id = layer.id() if layer else None
        self.cancel_task()
        self.band.blockSignals(True); self.band.clear()
        self.unit.setCurrentIndex(0)
        try:
            ds = core.dataset(layer)
            for i in range(1, ds.RasterCount + 1):
                if self.valid_band(ds, i): self.band.addItem(f'波段 {i}', i)
            if not self.band.count(): raise ValueError('该栅格没有可用的高程数值波段。')
            if ds.RasterCount > 1: self.status.setText('多波段数据：请选择并确认高程波段。')
            self.band.blockSignals(False)
            saved = layer.customProperty(core.KEY, '')
            if saved:
                self.restore_config(json.loads(saved))
                self.status.setText('已恢复此 DEM 的渲染参数。')
            else:
                self.band_changed()
            return
        except Exception as e:
            self.status.setText(str(e))
        self.band.blockSignals(False)

    def band_changed(self):
        if self.loading or not self.band.currentData(): return
        try:
            ds = core.dataset(self.source.currentLayer())
            core.check_band(ds, self.band.currentData())
            self.calculate_range()
            self.schedule_hillshade()
        except Exception as e: self.status.setText(str(e))

    def calculate_range(self):
        try:
            layer = self.source.currentLayer(); core.check_band(core.dataset(layer), self.band.currentData())
            stats = layer.dataProvider().bandStatistics(self.band.currentData(), Qgis.RasterBandStatistic.Min | Qgis.RasterBandStatistic.Max, sampleSize=250000)
            lo, hi = stats.minimumValue, stats.maximumValue
            if not math.isfinite(lo) or not math.isfinite(hi) or lo >= hi: raise ValueError('没有有效的高程范围，或数据为常量。')
            self.minimum.setValue(lo); self.maximum.setValue(hi)
            self.status.setText('高程范围为抽样估计，可手动修改。')
        except Exception as e: self.status.setText(str(e))

    def percentile_range(self):
        try:
            import numpy as np
            ds = core.dataset(self.source.currentLayer()); band = core.check_band(ds, self.band.currentData())
            width, height = ds.RasterXSize, ds.RasterYSize
            scale = min(1.0, (250000 / (width * height)) ** .5)
            w, h = max(1, round(width * scale)), max(1, round(height * scale))
            data = band.ReadAsArray(buf_xsize=w, buf_ysize=h).astype('float64')
            mask = band.GetMaskBand().ReadAsArray(buf_xsize=w, buf_ysize=h) != 0
            values = data[mask & np.isfinite(data)]
            if not values.size: raise ValueError('没有有效高程数据。')
            values = values * (band.GetScale() if band.GetScale() is not None else 1) + (band.GetOffset() if band.GetOffset() is not None else 0)
            lo, hi = np.percentile(values, [2, 98])
            if lo >= hi: raise ValueError('百分位高程范围为空，请手动设置范围。')
            self.minimum.setValue(float(lo)); self.maximum.setValue(float(hi))
            self.status.setText('已按抽样估计 2%–98% 高程范围。')
        except Exception as e: self.status.setText(str(e))

    def config(self):
        unit = self.unit.currentData()
        if not isinstance(self.band.currentData(), int): raise ValueError('请选择有效的高程波段。')
        return dict(source_id=self.source.currentLayer().id() if self.source.currentLayer() else '', band=self.band.currentData(), unit=unit,
                    ramp=self.ramp.currentText(), reverse=self.reverse.isChecked(), min=self.minimum.value(), max=self.maximum.value(),
                    azimuth=self.azimuth.value(), altitude=self.altitude.value(), exaggeration=self.exaggeration.value(), strength=self.strength.value())

    def restore_config(self, c):
        self.loading = True
        try:
            self.band.setCurrentIndex(self.band.findData(c['band']))
            self.unit.setCurrentIndex(self.unit.findData(c['unit']))
            self.ramp.setCurrentText(c['ramp']); self.reverse.setChecked(c['reverse'])
            for w, key in ((self.minimum, 'min'), (self.maximum, 'max'), (self.azimuth, 'azimuth'),
                           (self.altitude, 'altitude'), (self.exaggeration, 'exaggeration'), (self.strength, 'strength')):
                w.setValue(c[key])
        finally: self.loading = False

    def create_render(self):
        self.timer.stop()
        self.request_hillshade()

    def cancel_task(self):
        self.timer.stop(); self.pending = None
        if self.task is not None:
            self.task.cancel()

    def request_hillshade(self):
        if self.loading: return
        try:
            source = self.source.currentLayer(); c = self.config()
            # Validate the color range before doing background work.
            if not math.isfinite(c['min']) or not math.isfinite(c['max']) or c['min'] >= c['max']:
                raise ValueError('高程范围必须是有限数值，且最小值小于最大值。')
            spec = core.prepare(source, c)
            request = (source.id(), spec, c)
            if self.task is not None:
                self.pending = request; self.task.cancel()
                self.status.setText('正在取消旧计算，随后更新山体阴影…')
            else:
                self.start_task(request)
        except Exception as e: self.status.setText('无法生成阴影：' + str(e))

    def start_task(self, request):
        source_id, spec, c = request
        self.pending = None
        self.task = HillshadeTask(self, spec, c)
        self.task.source_id = source_id
        QgsApplication.taskManager().addTask(self.task)
        self.status.setText('正在后台计算山体阴影…')

    def task_finished(self, task, success):
        if self.task is not task: return
        self.task = None
        staged = Path(task.staged) if task.staged else None
        try:
            if success and not task.isCanceled() and self.pending is None:
                source = QgsProject.instance().mapLayer(task.source_id)
                if source is None or source != self.source.currentLayer(): return
                c = self.config()
                self.loading = True
                try:
                    core.replace_and_load(self.iface, source, str(staged), task.spec['target'], c)
                finally: self.loading = False
                staged = None
                self.iface.mapCanvas().refresh()
                self.status.setToolTip(task.spec['target'])
                self.status.setText('山体阴影已保存：' + Path(task.spec['target']).name)
            elif task.error and not task.isCanceled() and self.pending is None:
                self.status.setText('山体阴影计算失败：' + task.error)
        except Exception as e:
            self.status.setText('无法更新山体阴影：' + str(e))
            QMessageBox.warning(self, '无法更新山体阴影', str(e))
        finally:
            if staged is not None: staged.unlink(missing_ok=True)
            if self.pending is not None:
                pending = self.pending
                self.start_task(pending)

    def reset_defaults(self):
        self.loading = True
        try:
            if self.band.count(): self.band.setCurrentIndex(0)
            self.unit.setCurrentIndex(self.unit.findData('m'))
            self.ramp.setCurrentText('GMT_dem4'); self.reverse.setChecked(False)
            self.azimuth.setValue(315); self.altitude.setValue(45)
            self.exaggeration.setValue(1); self.strength.setValue(100)
            if self.source.currentLayer() and self.band.currentData():
                self.calculate_range()
        finally:
            self.loading = False
        self.update_style(); self.schedule_hillshade()

    def update_style(self, *args):
        if self.loading: return
        source = self.source.currentLayer()
        if not source or not source.customProperty(core.KEY, ''): return
        try:
            c = self.config(); core.apply_color(source, c)
            for shade in core.matching_layers(str(core.output_path(source))):
                core.set_strength(shade, c['strength'])
            self.iface.mapCanvas().refresh()
        except Exception as e: self.status.setText('无法更新配色：' + str(e))

    def schedule_hillshade(self, *args):
        if self.loading: return
        source = self.source.currentLayer()
        if source and source.customProperty(core.KEY, ''): self.timer.start()
