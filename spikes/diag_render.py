"""Phase 0 诊断：为什么 QgsMapRendererSequentialJob 渲染不出栅格图层。

对比变体：
A. /vsimem 图层 + 未加入工程
B. /vsimem 图层 + 加入工程
C. 磁盘文件图层 + 加入工程
并打印 job.errors()、QgsMessageLog、renderer.block() 的取值。
"""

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
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    Qgis,
)

SIZE = 32
DISK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_diag_base.tif")
VSIMEM = "/vsimem/_diag_base.tif"


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


def init_qgis():
    app = QgsApplication.instance()
    if app is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        app = QgsApplication([], False)
        QgsApplication.initQgis()
    return app


def make_raster(path: str, data: np.ndarray, dtype=gdal.GDT_Byte):
    if path.startswith("/vsimem"):
        gdal.Unlink(path)
    elif os.path.exists(path):
        os.remove(path)
    height, width = data.shape
    dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, dtype)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(height), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def render(layer):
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
    array = buffer.reshape(image.height(), image.width(), 4)
    errors = [str(error) for error in job.errors()]
    return array, errors, job


def main() -> int:
    init_qgis()

    messages: list[str] = []
    QgsApplication.messageLog().messageReceived.connect(
        lambda message, tag, level: messages.append(f"[{tag}/{level}] {message}")
    )

    data = np.tile(np.arange(SIZE, dtype=np.uint8) * 4, (SIZE, 1))
    make_raster(VSIMEM, data)
    make_raster(DISK, data)

    banner("A. /vsimem 图层，未加入工程")
    layer_a = QgsRasterLayer(VSIMEM, "a", "gdal")
    print("  isValid:", layer_a.isValid(), " crs:", layer_a.crs().authid(), layer_a.crs().isValid())
    array, errors, job = render(layer_a)
    print("  渲染 alpha 唯一值:", np.unique(array[..., 3])[:5], " 灰度唯一值:", np.unique(array[..., 0])[:5])
    print("  job.errors():", errors)

    banner("B. /vsimem 图层，加入工程")
    layer_b = QgsRasterLayer(VSIMEM, "b", "gdal")
    QgsProject.instance().addMapLayer(layer_b)
    array, errors, job = render(layer_b)
    print("  渲染 alpha 唯一值:", np.unique(array[..., 3])[:5], " 灰度唯一值:", np.unique(array[..., 0])[:5])
    print("  job.errors():", errors)

    banner("C. 磁盘文件图层，加入工程")
    layer_c = QgsRasterLayer(DISK, "c", "gdal")
    QgsProject.instance().addMapLayer(layer_c)
    print("  isValid:", layer_c.isValid(), " crs:", layer_c.crs().authid())
    array, errors, job = render(layer_c)
    print("  渲染 alpha 唯一值:", np.unique(array[..., 3])[:5], " 灰度唯一值:", np.unique(array[..., 0])[:5])
    print("  job.errors():", errors)

    banner("D. renderer.block() 取值")
    for label, layer in (("A", layer_a), ("B", layer_b), ("C", layer_c)):
        block = layer.renderer().block(1, layer.extent(), layer.width(), layer.height())
        if block is None:
            print(f"  {label}: block 为 None")
            continue
        image = block.image()
        print(
            f"  {label}: type={block.dataType()} width={block.width()} "
            f"isNoData(0,0)={block.isNoData(0, 0)} imageNull={image.isNull()} "
            f"imageFormat={image.format()}"
        )
        if not image.isNull():
            pointer = image.constBits()
            raw = np.frombuffer(
                pointer.asarray(image.width() * image.height() * 4), dtype=np.uint8
            ).reshape(image.height(), image.width(), 4)
            print(f"      image alpha 唯一值: {np.unique(raw[..., 3])[:5]} 灰度: {np.unique(raw[..., 0])[:5]}")

    banner("E. QgsMessageLog 摘录（最后 12 条）")
    for message in messages[-12:]:
        print("  ", message)

    banner("F. 直接画到 QImage（绕过 job，判断是否 job 特有问题）")
    from qgis.PyQt.QtGui import QPainter

    layer_c.setExtent(layer_c.extent())
    settings = QgsMapSettings()
    settings.setLayers([layer_c])
    settings.setDestinationCrs(layer_c.crs())
    settings.setExtent(layer_c.extent())
    settings.setOutputSize(QSize(SIZE, SIZE))
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    image = QImage(SIZE, SIZE, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    from qgis.core import QgsMapRendererCustomPainterJob

    custom_job = QgsMapRendererCustomPainterJob(settings, painter)
    custom_job.start()
    custom_job.waitForFinished()
    painter.end()
    raw = image.convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = raw.constBits()
    array = np.frombuffer(pointer.asarray(SIZE * SIZE * 4), dtype=np.uint8).reshape(SIZE, SIZE, 4)
    print("  CustomPainterJob alpha 唯一值:", np.unique(array[..., 3])[:5], " 灰度:", np.unique(array[..., 0])[:5])

    banner("清理")
    QgsProject.instance().removeAllMapLayers()
    gdal.Unlink(VSIMEM)
    if os.path.exists(DISK):
        os.remove(DISK)
    print("  done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
