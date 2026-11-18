"""Phase 0 Spike 4：取"当前所见 RGB"（魔法棒输入）+ /vsimem 可编辑栅格重绘。

验证点：
1. QgsMapSettings + QgsMapRendererSequentialJob 能否按 ROI 精确取到与渲染一致的像素；
2. 与 layer.renderer().block() 的结果是否一致；
3. 改 Mask（/vsimem + writeBlock）后重新渲染，像素是否立即反映（模拟笔刷反馈）。

用法：E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\spike_render_sample.py
"""

from __future__ import annotations

import sys

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QSize
from qgis.core import (
    QgsApplication,
    QgsContrastEnhancement,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsRasterBlock,
    QgsRasterLayer,
    QgsRectangle,
    QgsSingleBandGrayRenderer,
)

RASTER_PATH = "/vsimem/spike_sample_base.tif"
MASK_PATH = "/vsimem/spike_sample_mask.tif"
SIZE = 64


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


_APP = None


def init_qgis():
    """创建并长期持有 QgsApplication（GUI=True 且保留引用，见 spike_render_stretch 注释）。"""
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def make_raster(path: str, data: np.ndarray, dtype=gdal.GDT_Byte) -> None:
    gdal.Unlink(path)
    height, width = data.shape
    dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, dtype)
    # 1 像素 = 1 单位，左上角 (0, height)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(height), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def image_to_array(image) -> np.ndarray:
    """QImage → numpy（RGBA8888）。"""
    from qgis.PyQt.QtGui import QImage

    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = image.width(), image.height()
    pointer = image.constBits()
    buffer = np.frombuffer(pointer.asarray(width * height * 4), dtype=np.uint8)
    return buffer.reshape(height, width, 4)


def main() -> int:
    init_qgis()
    failures: list[str] = []

    banner("准备：64x64 灰度梯度栅格 + 单波段灰阶渲染器（含拉伸）")
    gradient = np.tile(np.arange(SIZE, dtype=np.uint8), (SIZE, 1))
    make_raster(RASTER_PATH, gradient)
    layer = QgsRasterLayer(RASTER_PATH, "base", "gdal")
    print("  layer.isValid():", layer.isValid(), " size:", layer.width(), "x", layer.height())

    renderer = QgsSingleBandGrayRenderer(layer.dataProvider(), 1)
    enhancement = QgsContrastEnhancement(layer.dataProvider().dataType(1))
    enhancement.setContrastEnhancementAlgorithm(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
    )
    enhancement.setMinimumValue(0.0)
    enhancement.setMaximumValue(127.0)
    renderer.setContrastEnhancement(enhancement)
    layer.setRenderer(renderer)
    print("  渲染器:", layer.renderer().type())

    extent = layer.extent()
    print("  图层 extent:", extent.toString(2))

    banner("1. 用 QgsMapSettings + QgsMapRendererSequentialJob 取整幅（64x64）")
    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setDestinationCrs(layer.crs())
    settings.setExtent(extent)
    settings.setOutputSize(QSize(layer.width(), layer.height()))
    from qgis.PyQt.QtGui import QColor

    settings.setBackgroundColor(QColor(255, 255, 255))
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage()
    print("  renderedImage:", image.width(), "x", image.height(), "isNull:", image.isNull())
    rendered = image_to_array(image)
    print("  左上/右上/左下像素:", rendered[0, 0][:3], rendered[0, -1][:3], rendered[-1, 0][:3])

    banner("2. 用 layer.renderer().block() 取同一 ROI 对比")
    block = layer.renderer().block(1, extent, layer.width(), layer.height())
    if block is None:
        failures.append("renderer().block() 返回 None")
    else:
        print("  block:", block.width(), "x", block.height(), " type:", block.dataType())
        block_image = block.image() if hasattr(block, "image") else None
        if block_image is not None and not block_image.isNull():
            block_array = image_to_array(block_image)
            same = bool(np.array_equal(rendered, block_array))
            diff = int(np.abs(rendered.astype(int) - block_array.astype(int)).sum())
            print("  与地图渲染像素完全一致:", same, " 差异累计:", diff)
            if not same:
                print("  说明：两者可能存在背景/边框差异，需要按内缩 ROI 比较")
                inner = slice(1, -1)
                same_inner = bool(
                    np.array_equal(rendered[inner, inner], block_array[inner, inner])
                )
                print("  去掉外圈后一致:", same_inner)

    banner("3. ROI 采样：只取中心 16x16 区域（魔法棒的 ROI 取法）")
    roi_size = 16
    roi_extent = QgsRectangle(
        extent.xMinimum() + 24,
        extent.yMaximum() - 40,
        extent.xMinimum() + 40,
        extent.yMaximum() - 24,
    )
    roi_settings = QgsMapSettings()
    roi_settings.setLayers([layer])
    roi_settings.setDestinationCrs(layer.crs())
    roi_settings.setExtent(roi_extent)
    roi_settings.setOutputSize(QSize(roi_size, roi_size))
    roi_job = QgsMapRendererSequentialJob(roi_settings)
    roi_job.start()
    roi_job.waitForFinished()
    roi_image = image_to_array(roi_job.renderedImage())
    print("  ROI 尺寸:", roi_image.shape)
    print("  ROI 左上/右下像素:", roi_image[0, 0][:3], roi_image[-1, -1][:3])
    expected = gradient[24:40, 24:40]
    rendered_gray = roi_image[..., 0].astype(int)
    print("  渲染后灰度最小值/最大值:", int(rendered_gray.min()), int(rendered_gray.max()))
    print("  原始梯度值最小/最大:", int(expected.min()), int(expected.max()))
    # 拉伸 0..127 → 0..255，所以渲染值应约等于 原值 * 2（饱和到 255）
    approx = np.clip(expected.astype(int) * 2, 0, 255)
    max_error = int(np.abs(rendered_gray - approx).max())
    print("  与「原值×2（拉伸）」的最大误差:", max_error)
    if max_error > 2:
        failures.append(f"ROI 渲染值与预期拉伸不符，最大误差 {max_error}")

    banner("4. Mask（/vsimem）可写 + 重新渲染是否立即反映")
    mask_data = np.zeros((SIZE, SIZE), dtype=np.uint16)
    make_raster(MASK_PATH, mask_data, dtype=gdal.GDT_UInt16)
    mask_layer = QgsRasterLayer(MASK_PATH, "mask", "gdal")
    print("  mask layer isValid:", mask_layer.isValid())
    provider = mask_layer.dataProvider()
    print("  setEditable(True):", provider.setEditable(True))
    write_block = QgsRasterBlock(provider.dataType(1), 8, 8)
    write_block.setData(np.full((8, 8), 4, dtype=np.uint16).tobytes())
    print("  writeBlock:", provider.writeBlock(write_block, 1, 10, 10))
    provider.setEditable(False)
    mask_layer.triggerRepaint()

    mask_settings = QgsMapSettings()
    mask_settings.setLayers([mask_layer])
    mask_settings.setDestinationCrs(mask_layer.crs())
    mask_settings.setExtent(mask_layer.extent())
    mask_settings.setOutputSize(QSize(SIZE, SIZE))
    mask_job = QgsMapRendererSequentialJob(mask_settings)
    mask_job.start()
    mask_job.waitForFinished()
    mask_rendered = image_to_array(mask_job.renderedImage())
    written_area = mask_rendered[10:18, 10:18]
    print("  写入区域渲染出的 RGBA（应为非零/非全透明）:", written_area[0, 0])
    print("  写入区域 alpha 均值:", float(written_area[..., 3].mean()))
    if float(written_area[..., 3].mean()) == 0.0:
        print("  注意：默认渲染器下值 4 可能渲染为全透明，需要设置伪彩/调色板渲染器")

    banner("结果")
    from qgis.core import QgsProject

    QgsProject.instance().removeAllMapLayers()
    del layer, mask_layer
    gdal.Unlink(RASTER_PATH)
    gdal.Unlink(MASK_PATH)
    if failures:
        for item in failures:
            print("  FAIL:", item)
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
