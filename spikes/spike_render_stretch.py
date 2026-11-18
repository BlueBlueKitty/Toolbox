"""Phase 0 Spike 4b：拉伸/渲染器设置的正确姿势 + Mask 调色板渲染。

因前一个 spike 里"整幅渲染为白"，这里逐项定位：
1. 原始 provider 取块是否正常（数据本身）；
2. renderer.setContrastEnhancement() 之后 min/max/算法是否生效；
3. 改用 QgsRasterLayer.setContrastEnhancement(algorithm) 的结果；
4. Mask 用 QgsSingleBandPseudoColorRenderer + 色带渲染时，像素与颜色是否对应。

用法：E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\spike_render_stretch.py
"""

from __future__ import annotations

import sys

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor, QImage
from qgis.core import (
    QgsApplication,
    QgsColorRampShader,
    QgsContrastEnhancement,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsRasterLayer,
    QgsRasterShader,
    QgsSingleBandGrayRenderer,
    QgsSingleBandPseudoColorRenderer,
)

BASE = "/vsimem/spike_stretch_base.tif"
MASK = "/vsimem/spike_stretch_mask.tif"
SIZE = 32


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


_APP = None


def init_qgis():
    """创建并**长期持有** QgsApplication。

    两个必须遵守的点（Phase 0 实测结论）：
    1. 必须 GUI=True：GUI=False 时 QgsMapRenderer*Job 会静默不渲染任何栅格图层；
    2. 必须保留 Python 引用（模块级变量），否则 QgsApplication 会被 GC 回收，
       QgsApplication.instance() 变成 None，地图渲染同样静默失效。
    """
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def make_raster(path: str, data: np.ndarray, dtype=gdal.GDT_Byte):
    gdal.Unlink(path)
    height, width = data.shape
    dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, dtype)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(height), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def render(layer) -> np.ndarray:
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


def describe(array: np.ndarray, title: str) -> None:
    print(f"  {title}: 形状 {array.shape}")
    print("    灰度唯一值(最多8个):", np.unique(array[..., 0])[:8])
    print("    alpha 唯一值:", np.unique(array[..., 3])[:8])
    print("    左上像素:", array[0, 0], " 右下像素:", array[-1, -1])


def main() -> int:
    init_qgis()
    failures: list[str] = []

    gradient = np.tile(np.arange(SIZE, dtype=np.uint8) * 4, (SIZE, 1))  # 0..124
    make_raster(BASE, gradient)
    layer = QgsRasterLayer(BASE, "base", "gdal")
    print("  QgsApplication 存活:", QgsApplication.instance() is not None)
    describe(render(layer), "0. 未改渲染器时")

    banner("1. 原始 provider 取块（确认数据）")
    raw = layer.dataProvider().block(1, layer.extent(), SIZE, SIZE)
    raw_array = np.frombuffer(raw.data(), dtype=np.uint8).reshape(SIZE, SIZE)
    print("  raw min/max:", int(raw_array.min()), int(raw_array.max()))
    print("  raw 第0行前8个:", raw_array[0, :8].tolist())
    if int(raw_array.max()) == 0:
        failures.append("provider 取块得到全 0")

    banner("2. renderer.setContrastEnhancement() 路线")
    renderer = QgsSingleBandGrayRenderer(layer.dataProvider(), 1)
    enhancement = QgsContrastEnhancement(layer.dataProvider().dataType(1))
    print(
        "  新建 enhancement 默认:",
        enhancement.minimumValue(),
        enhancement.maximumValue(),
        enhancement.contrastEnhancementAlgorithm(),
    )
    enhancement.setContrastEnhancementAlgorithm(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
    )
    enhancement.setMinimumValue(0.0)
    enhancement.setMaximumValue(124.0)
    print(
        "  设置后:",
        enhancement.minimumValue(),
        enhancement.maximumValue(),
        enhancement.contrastEnhancementAlgorithm(),
    )
    renderer.setContrastEnhancement(enhancement)
    layer.setRenderer(renderer)
    active = layer.renderer().contrastEnhancement()
    print(
        "  setRenderer 之后 renderer 上的值:",
        active.minimumValue() if active else None,
        active.maximumValue() if active else None,
        active.contrastEnhancementAlgorithm() if active else None,
    )
    describe(render(layer), "渲染结果")

    banner("3. QgsRasterLayer.setContrastEnhancement(algorithm) 路线")
    layer.setContrastEnhancement(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
    )
    active = layer.renderer().contrastEnhancement()
    print(
        "  自动计算后的 min/max:",
        active.minimumValue() if active else None,
        active.maximumValue() if active else None,
    )
    describe(render(layer), "渲染结果")

    banner("4. Mask：uint16 + 调色板（pseudocolor）渲染")
    mask_data = np.zeros((SIZE, SIZE), dtype=np.uint16)
    mask_data[8:16, 8:16] = 4
    mask_data[20:28, 20:28] = 9
    make_raster(MASK, mask_data, dtype=gdal.GDT_UInt16)
    mask_layer = QgsRasterLayer(MASK, "mask", "gdal")
    print("  isValid:", mask_layer.isValid())
    describe(render(mask_layer), "默认渲染器")

    shader_function = QgsColorRampShader(0.0, 9.0)
    shader_function.setColorRampType(QgsColorRampShader.Type.Interpolated)
    shader_function.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(0.0, QColor(0, 0, 0, 0), "背景"),
            QgsColorRampShader.ColorRampItem(4.0, QColor(255, 0, 0, 255), "类别4"),
            QgsColorRampShader.ColorRampItem(9.0, QColor(0, 128, 255, 255), "类别9"),
        ]
    )
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(shader_function)
    pseudo = QgsSingleBandPseudoColorRenderer(mask_layer.dataProvider(), 1, shader)
    mask_layer.setRenderer(pseudo)
    rendered = render(mask_layer)
    describe(rendered, "调色板渲染器")
    print("  类别4 区域像素(中心):", rendered[12, 12])
    print("  类别9 区域像素(中心):", rendered[24, 24])
    print("  背景区域像素(0,0)  :", rendered[0, 0])
    if not np.array_equal(rendered[12, 12][:3], [255, 0, 0]):
        failures.append(f"调色板渲染 类别4 颜色不符: {rendered[12, 12]}")
    if not np.array_equal(rendered[24, 24][:3], [0, 128, 255]):
        failures.append(f"调色板渲染 类别9 颜色不符: {rendered[24, 24]}")
    if rendered[0, 0][3] != 0:
        print("  注意：背景 alpha 非 0（渲染器把 0 值也画出来了）:", rendered[0, 0])

    banner("5. 写入后重渲染（模拟笔刷）")
    provider = mask_layer.dataProvider()
    provider.setEditable(True)
    from qgis.core import QgsRasterBlock

    block = QgsRasterBlock(provider.dataType(1), 6, 6)
    block.setData(np.full((6, 6), 9, dtype=np.uint16).tobytes())
    print("  writeBlock:", provider.writeBlock(block, 1, 0, 0))
    provider.setEditable(False)
    rendered = render(mask_layer)
    print("  写入区域 (2,2) 像素:", rendered[2, 2], "(应为类别9 的颜色)")
    if not np.array_equal(rendered[2, 2][:3], [0, 128, 255]):
        failures.append("写回后重渲染没有反映新像素")

    banner("结果")
    from qgis.core import QgsProject

    QgsProject.instance().removeAllMapLayers()
    del layer, mask_layer
    gdal.Unlink(BASE)
    gdal.Unlink(MASK)
    if failures:
        for item in failures:
            print("  FAIL:", item)
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
