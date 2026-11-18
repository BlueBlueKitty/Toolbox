"""调色板渲染器诊断：为什么标签值 1 被渲染成 nodata 颜色。"""

from __future__ import annotations

import os
import sys

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor, QImage
from qgis.core import (
    QgsApplication,
    QgsColorRampShader,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsPalettedRasterRenderer,
    QgsRasterLayer,
    QgsRasterShader,
    QgsSingleBandPseudoColorRenderer,
)

_APP = None
PATH = "/vsimem/debug_palette.tif"
SIZE = 32


def init_qgis():
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def make_mask():
    gdal.Unlink(PATH)
    dataset = gdal.GetDriverByName("GTiff").Create(PATH, SIZE, SIZE, 1, gdal.GDT_UInt16)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(SIZE), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    data = np.zeros((SIZE, SIZE), dtype=np.uint16)
    data[8:16, 8:16] = 1
    data[20:28, 20:28] = 7
    dataset.GetRasterBand(1).SetNoDataValue(0)
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def render(layer) -> np.ndarray:
    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setDestinationCrs(layer.crs())
    settings.setExtent(layer.extent())
    settings.setOutputSize(QSize(SIZE, SIZE))
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = image.constBits()
    return np.frombuffer(pointer.asarray(SIZE * SIZE * 4), dtype=np.uint8).reshape(SIZE, SIZE, 4)


def main() -> int:
    init_qgis()
    make_mask()
    layer = QgsRasterLayer(PATH, "mask", "gdal")
    provider = layer.dataProvider()
    print("layer:", layer.isValid(), layer.width(), layer.height(), "band type:", provider.dataType(1))

    # A. 调色板渲染器
    classes = [
        QgsPalettedRasterRenderer.Class(0, QColor(0, 0, 0, 0), "背景"),
        QgsPalettedRasterRenderer.Class(1, QColor("#1d4ed8"), "类别 1"),
        QgsPalettedRasterRenderer.Class(7, QColor("#16a34a"), "类别 7"),
    ]
    palette = QgsPalettedRasterRenderer(provider, 1, classes)
    print("A. 调色板 renderer.classes() 数量:", len(palette.classes()))
    for item in palette.classes():
        print("     class:", item.value, item.color.name(), item.label)
    print("     renderer.type():", palette.type())
    layer.setRenderer(palette)
    layer.triggerRepaint()
    array = render(layer)
    print("     类别1 区域像素:", array[12, 12], " 类别7 区域像素:", array[24, 24], " 背景:", array[0, 0])

    # A2. 加了 setNodataColor 之后（插件里的写法）
    palette2 = QgsPalettedRasterRenderer(provider, 1, classes)
    palette2.setNodataColor(QColor("#94a3b8"))
    print("A2. nodataColor:", palette2.nodataColor().name())
    layer.setRenderer(palette2)
    layer.triggerRepaint()
    array = render(layer)
    print("     类别1 区域像素:", array[12, 12], " 类别7 区域像素:", array[24, 24], " 背景:", array[0, 0])

    # B. 伪彩渲染器（精确取值色带）
    shader_function = QgsColorRampShader(0.0, 7.0)
    shader_function.setColorRampType(QgsColorRampShader.Type.Exact)
    shader_function.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(0.0, QColor(0, 0, 0, 0), "背景"),
            QgsColorRampShader.ColorRampItem(1.0, QColor("#1d4ed8"), "类别 1"),
            QgsColorRampShader.ColorRampItem(7.0, QColor("#16a34a"), "类别 7"),
        ]
    )
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(shader_function)
    pseudo = QgsSingleBandPseudoColorRenderer(provider, 1, shader)
    layer.setRenderer(pseudo)
    layer.triggerRepaint()
    array = render(layer)
    print("B. 伪彩 类别1 像素:", array[12, 12], " 类别7 像素:", array[24, 24], " 背景:", array[0, 0])

    gdal.Unlink(PATH)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.exit(main())
