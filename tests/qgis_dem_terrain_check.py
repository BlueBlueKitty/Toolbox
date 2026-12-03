"""QGIS integration check for direct DEM styling and persistent hillshade."""
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
import sys
import time
import uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qgis_plugins'))
from osgeo import gdal, osr
import numpy as np
from qgis.core import QgsApplication, QgsProject, QgsRasterLayer
from qgis.PyQt.QtWidgets import QMainWindow, QPushButton, QLabel
from qgis.gui import QgsMapCanvas
app = QgsApplication([], True); app.initQgis()
from toolbox_dem_terrain import core
from toolbox_dem_terrain.plugin import TerrainDock
root = Path(__file__).resolve().parents[1] / '.scratch' / ('dem-hillshade-' + uuid.uuid4().hex[:8])
root.mkdir(parents=True, exist_ok=True)
class Interface:
    def __init__(self): self.window = QMainWindow(); self.canvas = QgsMapCanvas(self.window)
    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas

def fixture(name, epsg, kind=gdal.GDT_Int16):
    path = root / name
    ds = gdal.GetDriverByName('GTiff').Create(str(path), 80, 80, 1, kind)
    ds.SetGeoTransform((110, .001, 0, 30, 0, -.001) if epsg in (4326, 4979) else (500000, 30, 0, 3300000, 0, -30))
    srs = osr.SpatialReference(); srs.ImportFromEPSG(epsg); ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1); band.WriteArray(np.arange(6400).reshape(80, 80)); band.SetNoDataValue(0)
    ds = None
    return QgsRasterLayer(str(path), name, 'gdal')

def wait(dock):
    deadline = time.monotonic() + 60
    while (dock.task is not None or dock.timer.isActive()) and time.monotonic() < deadline:
        app.processEvents(); time.sleep(.02)
    app.processEvents()
    assert dock.task is None and not dock.timer.isActive(), 'task timed out'

source = fixture('projected.tif', 32649)
byte = fixture('byte.tif', 32649, gdal.GDT_Byte)
try: core.check_band(core.dataset(byte), 1); raise AssertionError('Byte accepted')
except ValueError: pass
iface = Interface(); dock = TerrainDock(iface)
project = QgsProject.instance(); project.addMapLayer(source); dock.source.setLayer(source)
assert dock.band.currentData() == 1 and dock.unit.currentData() == 'm', dock.status.text()
expected = set(core.RAMPS) | set(core.GMT_RAMPS)
assert {dock.ramp.itemText(i) for i in range(dock.ramp.count())} == expected
assert dock.ramp.findText('Blues') == -1
assert dock.ramp.findText('ArcGIS Pro 风格') == -1
assert dock.ramp.currentText() == 'GMT_dem4'
# Check that the unit label stays adjacent at both narrow and wide dock sizes.
dock.setFloating(True)
for width in (350, 900):
    dock.resize(width, 500); dock.show(); app.processEvents()
    label = next(item for item in dock.findChildren(QLabel) if item.text() == '单位')
    label_right = label.mapToGlobal(label.rect().topRight()).x()
    unit_left = dock.unit.mapToGlobal(dock.unit.rect().topLeft()).x()
    assert 0 <= unit_left - label_right <= 15, (width, unit_left - label_right)
dock.hide()
# Resetting before the first render should not create a hillshade file.
buttons = {button.text(): button for button in dock.findChildren(QPushButton)}
dock.ramp.setCurrentText('GMT_dem1')
buttons['恢复默认值'].click()
assert dock.ramp.currentText() == 'GMT_dem4' and dock.task is None and not dock.timer.isActive()
assert len(core.ramp_stops('GMT_dem4')) == 151
stops = core.ramp_stops('GMT_dem2')
assert abs(stops[1][0] - 50 / 4900) < 1e-12
assert stops[0][1].getRgb()[:3] == (0, 97, 71)
assert core.ramp_stops('GMT_dem3')[2][1].name() == '#cd6600'
reverse = core.ramp_stops('GMT_dem2', True)
assert abs(reverse[-2][0] - (1 - 50 / 4900)) < 1e-12
assert reverse[0][1] == stops[-1][1] and reverse[-1][1] == stops[0][1]
for name in expected:
    assert not dock.ramp.itemIcon(dock.ramp.findText(name)).isNull(), name
project.addMapLayer(byte); assert byte in dock.source.exceptedLayerList()
dock.percentile_range(); selected_range = (dock.minimum.value(), dock.maximum.value())
source_id = source.id(); buttons = {button.text(): button for button in dock.findChildren(QPushButton)}
assert '地貌渲染' in buttons and '恢复默认值' in buttons
buttons['地貌渲染'].click(); wait(dock)
assert '已保存' in dock.status.text(), dock.status.text()
assert project.mapLayer(source_id) is source
assert source.renderer().type() == 'singlebandpseudocolor'
index = dock.ramp.findText('Global Mapper 风格')
assert index >= 0 and not dock.ramp.itemIcon(index).isNull()
dock.ramp.setCurrentIndex(index)
items = source.renderer().shader().rasterShaderFunction().colorRampItemList()
assert items[0].color.blue() > items[0].color.red()
assert items[-1].color.red() > items[-1].color.blue()
dock.ramp.setCurrentText('GMT_dem2')
items = source.renderer().shader().rasterShaderFunction().colorRampItemList()
assert abs((items[1].value - selected_range[0]) / (selected_range[1] - selected_range[0]) - 50 / 4900) < 1e-10
assert items[1].color.getRgb()[:3] == (16, 122, 47)
dock.reverse.setChecked(True)
items = source.renderer().shader().rasterShaderFunction().colorRampItemList()
assert items[0].color.getRgb()[:3] == (255, 255, 255)
dock.reverse.setChecked(False)
assert (dock.minimum.value(), dock.maximum.value()) == selected_range
output = root/'projected_hillshade.tif'; assert output.is_file()
shade = core.matching_layers(str(output)); assert len(shade) == 1
assert shade[0].renderer().type() != 'hillshade'
assert not project.layerTreeRoot().findGroups()
nodes = project.layerTreeRoot().children()
assert nodes.index(project.layerTreeRoot().findLayer(shade[0].id())) == nodes.index(project.layerTreeRoot().findLayer(source_id)) + 1
first_id = shade[0].id(); shade = None
# The pre-existing target is open in QGIS. Recompute should close and replace it.
dock.azimuth.setValue(275); wait(dock)
assert '已保存' in dock.status.text(), dock.status.text()
assert len(core.matching_layers(str(output))) == 1
assert core.matching_layers(str(output))[0].id() != first_id
dock.loading = True
try:
    dock.ramp.setCurrentText('GMT_dem1'); dock.reverse.setChecked(True)
    dock.unit.setCurrentIndex(dock.unit.findData('ft'))
    dock.azimuth.setValue(120); dock.altitude.setValue(22)
    dock.exaggeration.setValue(3); dock.strength.setValue(55)
finally: dock.loading = False
before_reset_id = core.matching_layers(str(output))[0].id()
buttons['恢复默认值'].click(); wait(dock)
assert dock.ramp.currentText() == 'GMT_dem4' and not dock.reverse.isChecked()
assert dock.unit.currentData() == 'm'
assert (dock.azimuth.value(), dock.altitude.value(), dock.exaggeration.value(), dock.strength.value()) == (315, 45, 1, 100)
assert core.matching_layers(str(output))[0].id() != before_reset_id
# An external lock or write denial leaves the previous file intact and restores QGIS layers.
c = dock.config(); spec = core.prepare(source, c)
staged = core.calculate_hillshade(spec, lambda *args: 1)
before = output.read_bytes(); real_replace = core.os.replace
def locked(*args): raise PermissionError('test file is locked')
core.os.replace = locked
try:
    try: core.replace_and_load(iface, source, staged, str(output), c); raise AssertionError('lock accepted')
    except RuntimeError as e: assert '占用' in str(e)
finally:
    core.os.replace = real_replace; Path(staged).unlink(missing_ok=True)
assert output.read_bytes() == before and len(core.matching_layers(str(output))) == 1
if os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(output), 0x80000000, 3, None, 3, 0, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    staged = core.calculate_hillshade(spec, lambda *args: 1)
    try:
        try: core.replace_and_load(iface, source, staged, str(output), c); raise AssertionError('Windows lock accepted')
        except RuntimeError as e: assert '占用' in str(e)
        assert output.read_bytes() == before and len(core.matching_layers(str(output))) == 1
    finally:
        kernel.CloseHandle(handle); Path(staged).unlink(missing_ok=True)
# Geographic 3D DEM is automatically projected without creating a persistent VRT.
geo = fixture('geographic3d.tif', 4979, gdal.GDT_Float32); project.addMapLayer(geo)
c = dict(c, band=1, unit='ft'); spec = core.prepare(geo, c)
assert abs(spec['zfactor'] - .3048 * c['exaggeration']) < 1e-9
staged = core.calculate_hillshade(spec, lambda *args: 1)
shade = core.replace_and_load(iface, geo, staged, spec['target'], c)
assert shade.isValid() and not shade.crs().isGeographic()
check = gdal.Open(spec['target']); pixels = check.GetRasterBand(1).ReadAsArray()
assert np.any(pixels == 0), 'Warped extent outside the DEM must remain NoData'
check = None
project.setFileName(str(root/'project.qgz')); assert project.write()
project.clear(); assert project.read(str(root/'project.qgz'))
assert all(layer.isValid() for layer in project.mapLayers().values())
print('PASS: source styling, native hillshade, overwrite, lock recovery, geographic CRS and project reopening')
