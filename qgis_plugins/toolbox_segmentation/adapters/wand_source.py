"""取"当前所见像素"：魔法棒的输入必须是**用户看到的颜色**（含拉伸/gamma/色带）。

做法（Phase 0 实测：与屏幕像素逐像素一致，误差 0）：

* 用画布的图层集 + 样式覆盖 + CRS 构造 ``QgsMapSettings``；
* 把 extent 设成 ROI 的地图范围、``setOutputSize`` 设成 ROI 的像素尺寸 → 1:1 原生分辨率；
* ``QgsMapRendererSequentialJob`` 渲染成 ``QImage`` → numpy RGB。

这样"所见即所分割"：用户改了显示设置，魔法棒跟着变，与桌面版
``segmentation_source="display_rgb"`` 的语义一致。
"""

from __future__ import annotations

import numpy as np
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor, QImage
from qgis.core import (
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsRectangle,
)

from ..core.burn import PIXEL_GEOTRANSFORM
from .crs_utils import transform_rect


def roi_map_extent(
    geotransform: tuple[float, float, float, float, float, float],
    bbox: tuple[int, int, int, int],
) -> QgsRectangle:
    """把像素窗口 (x, y, w, h) 转成地图范围矩形（支持负的 y 像素尺寸）。"""
    x, y, width, height = (int(value) for value in bbox)
    gt0, gt1, _gt2, gt3, _gt4, gt5 = (float(value) for value in geotransform)
    left = gt0 + gt1 * x
    right = gt0 + gt1 * (x + width)
    top = gt3 + gt5 * y
    bottom = gt3 + gt5 * (y + height)
    return QgsRectangle(
        min(left, right), min(top, bottom), max(left, right), max(top, bottom)
    )


def settings_for_roi(
    layers,
    crs,
    geotransform: tuple[float, float, float, float, float, float],
    bbox: tuple[int, int, int, int],
    *,
    style_overrides: dict | None = None,
) -> QgsMapSettings:
    """构造"按 ROI 1:1 渲染"的地图设置。

    ``crs`` 必须是**Mask/底图图层的 CRS**（不是画布 CRS）：ROI 是按该图层的仿射变换
    算出来的，只有目标 CRS 也用同一个 CRS，渲染图的像素网格才与 Mask 的像素网格**逐格对齐**，
    否则魔法棒选出来的区域会整体错位（真机反馈 #2）。
    """
    settings = QgsMapSettings()
    settings.setLayers(list(layers))
    if crs is not None and getattr(crs, "isValid", lambda: False)():
        settings.setDestinationCrs(crs)
    if style_overrides:
        settings.setLayerStyleOverrides(dict(style_overrides))
    settings.setExtent(roi_map_extent(geotransform, bbox))
    settings.setOutputSize(QSize(int(bbox[2]), int(bbox[3])))
    settings.setBackgroundColor(QColor(0, 0, 0, 255))
    return settings


def render_settings(settings: QgsMapSettings) -> np.ndarray:
    """渲染 → numpy RGBA 数组（H, W, 4）。"""
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = image.constBits()
    buffer = np.frombuffer(pointer.asarray(image.width() * image.height() * 4), dtype=np.uint8)
    return buffer.reshape(image.height(), image.width(), 4).copy()


def render_mapping(settings: QgsMapSettings) -> dict:
    """记录"渲染像素 ↔ 地图坐标"的实际关系。

    QGIS 在输出长宽比与请求范围不一致时会**微调** ``visibleExtent()``（例如非方形像素的
    栅格：请求 2r×2r 像素的方形范围，实际是 2r·res_x × 2r·res_y 的矩形范围）。
    所以"渲染图的第几列"不能简单等同于"ROI 的第几列"，必须按实际范围换算，
    否则魔法棒选出来的区域会整体偏移（真机反馈 #2 的另一半原因）。
    """
    extent = settings.visibleExtent()
    size = settings.outputSize()
    width = max(1, int(size.width()))
    height = max(1, int(size.height()))
    return {
        "x_min": float(extent.xMinimum()),
        "y_max": float(extent.yMaximum()),
        "x_scale": float(extent.width()) / width,
        "y_scale": float(extent.height()) / height,
        "width": width,
        "height": height,
    }


def pixel_from_map(mapping: dict, x: float, y: float) -> tuple[float, float]:
    """地图坐标 → 渲染图像素坐标（列, 行，可为小数）。"""
    return (
        (float(x) - mapping["x_min"]) / mapping["x_scale"],
        (mapping["y_max"] - float(y)) / mapping["y_scale"],
    )


def map_from_pixel(mapping: dict, column: float, row: float) -> tuple[float, float]:
    """渲染图像素坐标 → 地图坐标。"""
    return (
        mapping["x_min"] + float(column) * mapping["x_scale"],
        mapping["y_max"] - float(row) * mapping["y_scale"],
    )


def sample_canvas_mapped(
    canvas, geotransform, bbox, target_crs=None, layers=None
) -> tuple[np.ndarray, dict]:
    """取 ROI 像素并返回 ``(rgb, mapping)``（供需要精确换算的工具使用）。

    ``layers`` 指定参与渲染的图层；不传时用画布全部图层。
    **魔法棒必须只传底图**：否则会把半透明的「分割Mask」颜色一起识别进去
    （真机反馈：识别的是"底图 + Mask 叠加结果"而不是底图本身）。
    """
    if canvas is None:
        raise RuntimeError("没有可用的地图画布")
    crs = target_crs or canvas.mapSettings().destinationCrs()
    source_layers = list(layers) if layers is not None else list(canvas.layers())
    settings = settings_for_roi(
        source_layers,
        crs,
        geotransform,
        bbox,
        style_overrides=canvas.layerStyleOverrides(),
    )
    mapping = render_mapping(settings)
    return render_settings(settings)[..., :3], mapping


def sample_canvas(canvas, geotransform, bbox, target_crs=None, layers=None) -> np.ndarray:
    """按画布当前的图层与样式取 ROI 像素，返回 RGB（H, W, 3）uint8。

    ``target_crs`` 传 **Mask/底图图层的 CRS**（默认为 None 时退回画布 CRS，仅用于测试）。
    ``layers`` 见 :func:`sample_canvas_mapped`（魔法棒只传底图）。
    """
    rgb, _mapping = sample_canvas_mapped(
        canvas, geotransform, bbox, target_crs, layers=layers
    )
    return rgb


def sample_layers(
    layers,
    crs,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    bbox: tuple[int, int, int, int] | None = None,
) -> np.ndarray:
    """不依赖画布地取像素（测试与后台任务用）。"""
    if bbox is None:
        raise ValueError("必须给出 ROI 包围盒")
    settings = settings_for_roi(layers, crs, geotransform, bbox)
    return render_settings(settings)[..., :3]


def viewport_radius(canvas, geotransform, target_crs=None) -> int:
    """按画布视口大小估算 ROI 半径（像素），并夹在 128~2048 之间。"""
    if canvas is None:
        return 512
    extent = canvas.extent()
    if target_crs is not None:
        extent = transform_rect(extent, canvas.mapSettings().destinationCrs(), target_crs)
    gt0, gt1, _gt2, _gt3, _gt4, gt5 = (float(value) for value in geotransform)
    if abs(gt1) < 1e-12 or abs(gt5) < 1e-12:
        return 512
    width_px = abs(extent.width() / gt1)
    height_px = abs(extent.height() / gt5)
    return int(max(128, min(2048, max(width_px, height_px) / 2)))
