"""Real QGIS 4.2 runtime integration check; run with python-qgis.bat.

Uses an offscreen native QGIS canvas and isolated settings/output in .scratch.
It does not claim manual mouse/keyboard acceptance in a user's QGIS project.
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sys
import time
import uuid
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT=Path(os.environ.get('TOOLBOX_PLUGIN_TEST_ROOT',str(ROOT/'qgis_plugins')))
sys.path.insert(0,str(PLUGIN_ROOT))
if PLUGIN_ROOT != ROOT/'qgis_plugins':
    # Original converter/segmentation are used only as integration fixtures.
    sys.path.append(str(ROOT/'qgis_plugins'))
from qgis.PyQt.QtCore import QSettings, QPoint, Qt
from qgis.PyQt.QtWidgets import QMainWindow, QMessageBox
from qgis.core import (QgsApplication, QgsProject, QgsRasterLayer, QgsCoordinateReferenceSystem,
                       QgsRectangle, QgsGeometry, QgsVectorLayer)
from qgis.gui import QgsMapCanvas, QgsMapToolPan
from osgeo import gdal, osr
import numpy as np

WORK = ROOT/'.scratch/raster-tools/qgis'/('run-'+uuid.uuid4().hex[:8])
WORK.mkdir(parents=True, exist_ok=True)
app = QgsApplication([], True); app.initQgis()
from qgis.PyQt.QtGui import QFont, QFontDatabase
if Path('C:/Windows/Fonts/msyh.ttc').exists():
    QFontDatabase.addApplicationFont('C:/Windows/Fonts/msyh.ttc')
    app.setFont(QFont('Microsoft YaHei',9))
gdal.UseExceptions()


class Interface:
    def __init__(self):
        self.window = QMainWindow(); self.canvas = QgsMapCanvas(self.window)
        self.window.setCentralWidget(self.canvas)
        self.pan = QgsMapToolPan(self.canvas); self.canvas.setMapTool(self.pan)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.window.resize(1200, 800)
    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas
    def addDockWidget(self, area, dock): self.window.addDockWidget(area, dock)
    def removeDockWidget(self, dock): self.window.removeDockWidget(dock)
    def addPluginToRasterMenu(self, *args): pass
    def removePluginRasterMenu(self, *args): pass
    def addToolBarIcon(self, *args): pass
    def removeToolBarIcon(self, *args): pass


def wait(plugin):
    deadline = time.monotonic()+60
    while plugin.task is not None and time.monotonic() < deadline:
        app.processEvents(); time.sleep(.01)
    assert plugin.task is None, "QGIS task timed out"
    app.processEvents()


def run():
    iface = Interface()
    source = WORK/'WSF2019_v1_0_0.tif'
    ds = gdal.GetDriverByName("GTiff").Create(str(source), 20, 20, 1, gdal.GDT_Byte)
    ds.SetGeoTransform((0, .1, 0, 2, 0, -.1))
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326); ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(np.arange(400, dtype=np.uint8).reshape(20,20)); ds=None
    layer = QgsRasterLayer(str(source), "Fixture", "gdal"); assert layer.isValid()
    QgsProject.instance().addMapLayer(layer)
    iface.canvas.setLayers([layer]); iface.canvas.setExtent(layer.extent())
    plugins = []
    for name in ('local_analysis','tiff_boundary','raster_acquisition'):
        import importlib
        module=importlib.import_module('toolbox_'+name+'.plugin')
        assert Path(module.__file__).is_relative_to(PLUGIN_ROOT)
        if hasattr(module,'settings'):
            module.settings=lambda key: QSettings(str(WORK/(key+'.ini')),QSettings.Format.IniFormat)
        plugin=module.Plugin(iface)
        plugin.config=QSettings(str(WORK/(name+'.ini')),QSettings.Format.IniFormat)
        plugin.initGui(); plugin.show(); app.processEvents(); plugins.append(plugin)
    local, boundary, acquisition=plugins
    local.layer.setLayer(layer)
    local.capture(False)
    geometry=QgsGeometry.fromRect(QgsRectangle(.1,.1,.9,.9))
    local.analyze(geometry)
    wait(local)
    assert local.regions, local.info.text()
    assert local.regions[0][1][0]['stats']['count']==64, local.info.text()
    # QGIS exposes a dataset mask as an additional virtual alpha band.
    masked_path=WORK/'masked.tif'
    ds=gdal.GetDriverByName('GTiff').Create(str(masked_path), 20, 20, 1, gdal.GDT_Byte)
    ds.SetGeoTransform((0,.1,0,2,0,-.1)); ds.SetProjection(srs.ExportToWkt())
    band=ds.GetRasterBand(1); band.WriteArray(np.ones((20,20),dtype=np.uint8))
    band.CreateMaskBand(gdal.GMF_PER_DATASET)
    mask=np.full((20,20),255,dtype=np.uint8); mask[0,0]=0
    band.GetMaskBand().WriteArray(mask); band=None; ds=None
    masked=QgsRasterLayer(str(masked_path),'Masked','gdal'); assert masked.isValid()
    assert masked.bandCount()==2
    QgsProject.instance().addMapLayer(masked); local.layer.setLayer(masked)
    assert local.bands.count()==2
    local.analyze(QgsGeometry.fromRect(masked.extent())); wait(local)
    assert local.regions and local.regions[0][1][0]['stats']['count']==399, local.info.text()
    local.layer.setLayer(layer)
    local.capture(True)
    from qgis.core import QgsPointXY
    local.analyze(QgsGeometry.fromPolylineXY([QgsPointXY(.05,1.95),QgsPointXY(.95,1.95)]))
    wait(local)
    assert local.profile_result, local.info.text()
    local.hover(type('Event',(),{'xdata':3.})())
    assert local.marker.isVisible()
    local.map_hover(QgsPointXY(.35,1.95))
    assert local.chart_cursor.get_visible()
    # Cross-CRS rectangles are transformed before native sampling.
    from qgis.core import QgsCoordinateTransform
    iface.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
    geometry=QgsGeometry.fromRect(QgsRectangle(.1,.1,.9,.9))
    geometry.transform(QgsCoordinateTransform(layer.crs(),iface.canvas.mapSettings().destinationCrs(),QgsProject.instance()))
    local.analyze(geometry); wait(local)
    assert local.regions[0][1][0]['stats']['count']==64,local.info.text()
    assert local.overlays
    local.compare.setChecked(True);local.analyze(geometry);wait(local)
    assert len(local.regions)==2 and len(local.overlays)==2
    iface.canvas.setDestinationCrs(layer.crs())
    from toolbox_gamma_converter.core import GammaRasterSpec, write_gamma_vrt
    raw=WORK/'complex.int'
    # The real converter intentionally emits an ungeoreferenced raw VRT.
    np.full((4,4),3+4j,dtype='>c8').tofile(raw)
    vrt=write_gamma_vrt(GammaRasterSpec(raw,width=4,height=4,data_format='cpxfloat32'),overwrite=True)
    raw_layer=QgsRasterLayer(str(vrt),'GAMMA complex VRT','gdal')
    assert raw_layer.isValid()
    QgsProject.instance().addMapLayer(raw_layer)
    local.layer.setLayer(raw_layer)
    iface.canvas.setDestinationCrs(raw_layer.crs())
    local.analyze(QgsGeometry.fromRect(raw_layer.extent())); wait(local)
    assert local.regions, (raw_layer.extent().toString(),local.info.text())
    assert local.regions[0][1][0]['stats']['count']==16, (raw_layer.extent().toString(),local.info.text())
    assert local.regions[0][1][0]['stats']['mean']==5,local.info.text()
    iface.canvas.setDestinationCrs(layer.crs())
    # Boundary UI executes the same real export and loads the resulting layer.
    boundary.source.setText(str(source)); boundary_path=WORK/'boundary.gpkg'
    boundary.output.setText(str(boundary_path))
    information=QMessageBox.information
    QMessageBox.information=lambda *_: QMessageBox.StandardButton.Ok
    try: boundary.run()
    finally: QMessageBox.information=information
    assert boundary_path.exists()
    from toolbox_raster_acquisition.maps import add_basemap
    basemap=add_basemap('OpenStreetMap'); assert add_basemap('OpenStreetMap').id()==basemap.id()
    assert QgsProject.instance().layerTreeRoot().children()[-1].layerId()==basemap.id()
    acquisition.source.setCurrentIndex(acquisition.source.findData('wsf'))
    acquisition.folder.setText(str(WORK)); acquisition.set_bounds((.1,.1,.9,.9))
    output=WORK/'acquired.tif'
    if output.exists(): output.unlink()
    acquisition.output.setText(str(output)); acquisition.start()
    wait(acquisition)
    assert output.exists(),acquisition.log.toPlainText()
    acquired=gdal.Open(str(output)); assert acquired.GetGeoTransform()[0]==.1
    acquired=None
    iface.canvas.setLayers([layer,basemap])
    # Verify capture geometry and restoration of the native pan tool.
    from toolbox_local_analysis.runtime import Capture
    captured=[];tool=Capture(iface.mapCanvas());tool.captured.connect(captured.append)
    def event(x,y,button=Qt.MouseButton.LeftButton):
        return type('MapEvent',(),{'pos':lambda self:QPoint(x,y),'button':lambda self:button})()
    tool.canvasPressEvent(event(20,20));tool.canvasMoveEvent(event(60,60));tool.canvasReleaseEvent(event(60,60))
    assert len(captured)==1 and not captured[0].isEmpty()
    tool.dispose()
    # Record real Qt widgets for visual layout review.
    iface.window.show(); app.processEvents()
    iface.window.grab().save(str(WORK/'docks.png'))
    print('Screenshot:',WORK/'docks.png')
    # Existing independent plugins still import in the installed QGIS binding.
    from toolbox_gamma_converter import classFactory as gamma
    from toolbox_segmentation import classFactory as segmentation
    from toolbox_gamma_converter.plugin import ToolboxGammaConverterPlugin
    from toolbox_segmentation.plugin import ToolboxSegmentationPlugin
    assert callable(gamma) and callable(segmentation)
    assert ToolboxGammaConverterPlugin and ToolboxSegmentationPlugin
    for plugin in reversed(plugins): plugin.unload()
    assert iface.canvas.mapTool() is iface.pan
    iface.window.close(); QgsProject.instance().clear(); app.processEvents()
    print('PASS: docks, native canvas capture, background tasks, cross-CRS sampling, hover marker, XYZ reuse/order, local acquisition, unload, existing plugin imports')


if __name__=='__main__':
    run()
    # Qt deferred canvas cleanup may still own provider objects until shutdown.
    app.exitQgis()
