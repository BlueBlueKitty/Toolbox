"""Phase 0 诊断 2：QgsApplication GUI 开关对地图渲染的影响。"""

from __future__ import annotations

import os
import sys

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor, QImage
from qgis.core import (
    QgsApplication,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsRasterLayer,
)

DISK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_diag2_base.tif")
SIZE = 32


def make_raster(path: str, data: np.ndarray):
    if os.path.exists(path):
        os.remove(path)
    height, width = data.shape
    dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, gdal.GDT_Byte)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(height), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def render_alpha(layer) -> np.ndarray:
    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setDestinationCrs(layer.crs())
    settings.setExtent(layer.extent())
    settings.setOutputSize(QSize(layer.width(), layer.height()))
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = image.constBits()
    buffer = np.frombuffer(pointer.asarray(image.width() * image.height() * 4), dtype=np.uint8)
    return buffer.reshape(image.height(), image.width(), 4)


def run_case(gui_enabled: bool) -> None:
    print(f"\n=== QgsApplication GUI={gui_enabled} ===")
    QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
    app = QgsApplication([], gui_enabled)
    QgsApplication.initQgis()
    try:
        data = np.tile(np.arange(SIZE, dtype=np.uint8) * 4, (SIZE, 1))
        make_raster(DISK, data)
        layer = QgsRasterLayer(DISK, "diag2", "gdal")
        print("  isValid:", layer.isValid())
        array = render_alpha(layer)
        print("  渲染 alpha 唯一值:", np.unique(array[..., 3])[:5])
        print("  渲染 灰度唯一值:", np.unique(array[..., 0])[:6])
        print("  左上像素:", array[0, 0], "  (16,16) 像素:", array[16, 16])
    finally:
        QgsApplication.exitQgis()
        if os.path.exists(DISK):
            os.remove(DISK)


if __name__ == "__main__":
    run_case(True)
