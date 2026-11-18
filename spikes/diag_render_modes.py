"""Phase 0 诊断 3：GUI=True 下，/vsimem 与磁盘文件的渲染差异。"""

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

DISK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_diag3_base.tif")
VSIMEM = "/vsimem/_diag3_base.tif"
SIZE = 32


def make_raster(path: str, data: np.ndarray):
    if path.startswith("/vsimem"):
        gdal.Unlink(path)
    elif os.path.exists(path):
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


def main() -> int:
    print("启动时 QgsApplication.instance():", QgsApplication.instance())
    QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
    app = QgsApplication([], True)
    QgsApplication.initQgis()
    QgsApplication.setApplicationName("qgis")  # 让设置目录与真实 QGIS 一致（排查用）
    print("GUI 模式:", QgsApplication.instance().testAttribute(
        __import__("qgis.PyQt.QtCore", fromlist=["Qt"]).Qt.ApplicationAttribute.AA_ShareOpenGLContexts
    ) if False else "n/a")

    data = np.tile(np.arange(SIZE, dtype=np.uint8) * 4, (SIZE, 1))
    results: dict[str, tuple[int, str]] = {}

    for label, path in (("vsimem", VSIMEM), ("disk", DISK)):
        make_raster(path, data)
        layer = QgsRasterLayer(path, label, "gdal")
        array = render_alpha(layer)
        alphas = np.unique(array[..., 3])
        grays = np.unique(array[..., 0])[:6]
        print(f"\n[{label}] isValid={layer.isValid()} provider={layer.dataProvider().name()}")
        print(f"  alpha 唯一值: {alphas[:5]}  灰度: {grays}")
        print(f"  左上: {array[0, 0]}  中心: {array[SIZE // 2, SIZE // 2]}")
        results[label] = (int(alphas.max()), f"gray={grays.tolist()}")

    QgsApplication.exitQgis()
    if os.path.exists(DISK):
        try:
            os.remove(DISK)
        except PermissionError:
            print("（磁盘文件仍被占用，稍后清理）")

    print("\n=== 结论 ===")
    for label, (alpha, detail) in results.items():
        print(f"  {label}: 最大 alpha={alpha} {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
