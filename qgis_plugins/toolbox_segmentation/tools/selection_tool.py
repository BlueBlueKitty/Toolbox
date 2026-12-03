"""Mask 同值连通区域选择、多选和批量改类。"""
import math
from dataclasses import dataclass

import numpy as np
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis, QgsGeometry, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand
from ..adapters.crs_utils import transform_point
from ..adapters.undo import push_mask_patch
from ..core.burn import map_to_pixel, pixel_to_map
from ..core.mask_ops import component_window_at
from ..core.vectorize import binary_window_to_records


@dataclass
class SelectedRegion:
    x: int
    y: int
    pixels: np.ndarray
    pixel_count: int
    rings: list[list[QgsPointXY]]

    def contains(self, x: int, y: int) -> bool:
        row, col = y - self.y, x - self.x
        height, width = self.pixels.shape
        return 0 <= row < height and 0 <= col < width and bool(self.pixels[row, col])


class MaskSelectionTool(QgsMapTool):
    """选择以 Mask 为准，不依赖是否存在矢量标注。"""
    def __init__(self, canvas, context):
        super().__init__(canvas)
        self.canvas, self.context = canvas, context
        self.regions: list[SelectedRegion] = []
        self._outline = None

    def canvasPressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        cache = self.context.mask_cache
        point = transform_point(event.mapPoint(), self.context.canvas_crs(), self.context.mask_crs())
        col, row = map_to_pixel(point.x(), point.y(), cache.geotransform)
        x, y = math.floor(col), math.floor(row)
        additive = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if not additive:
            self.regions.clear()
        if 0 <= x < cache.width and 0 <= y < cache.height and cache.mask[y, x]:
            duplicate = next((i for i, region in enumerate(self.regions) if region.contains(x, y)), None)
            if duplicate is None:
                left, top, pixels = component_window_at(cache.mask, y, x)
                height, width = pixels.shape
                records = binary_window_to_records(
                    pixels, (left, top, width, height), 1, connectivity=4, source_tool="select"
                )
                rings = [
                    [QgsPointXY(*pixel_to_map(col, row, cache.geotransform)) for col, row in ring]
                    for record in records for ring in (record.exterior, *record.holes)
                ]
                self.regions.append(SelectedRegion(left, top, pixels, np.count_nonzero(pixels), rings))
            else:
                self.regions.pop(duplicate)
        self.redraw()

    def redraw(self):
        self._draw_outline()
        count = sum(region.pixel_count for region in self.regions)
        self.context.notify(f"选中 {len(self.regions)} 个区域，{count} 像素；Delete 删除，点击标签改类", 1)

    def _draw_outline(self):
        """沿像素边缘画线，缩放时由画布以固定屏幕线宽绘制。"""
        if not self.regions:
            if self._outline is not None:
                self._outline.reset(Qgis.GeometryType.Line)
            return
        cache = self.context.mask_cache
        lines = [ring for region in self.regions for ring in region.rings]
        if self._outline is None:
            self._outline = QgsRubberBand(self.canvas, Qgis.GeometryType.Line)
            self._outline.setColor(QColor("yellow"))
            self._outline.setWidth(2)
        self._outline.setToGeometry(QgsGeometry.fromMultiPolylineXY(lines), cache.layer.crs())

    def assign(self, value):
        if not self.regions:
            return False
        x = min(region.x for region in self.regions)
        y = min(region.y for region in self.regions)
        w = max(region.x + region.pixels.shape[1] for region in self.regions) - x
        h = max(region.y + region.pixels.shape[0] for region in self.regions) - y
        cache = self.context.mask_cache
        before = cache.mask[y:y+h,x:x+w].copy()
        after = before.copy()
        for region in self.regions:
            height, width = region.pixels.shape
            left, top = region.x - x, region.y - y
            window = after[top:top + height, left:left + width]
            window[region.pixels] = value
        changed = push_mask_patch(
            cache.layer, cache, (x, y, w, h), before, after, "区域改类" if value else "删除区域"
        )
        if value == 0:
            self.regions.clear()
            self.redraw()
        return changed

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.assign(0)
            event.ignore()
        elif event.key() == Qt.Key.Key_Escape:
            self.regions.clear()
            self.redraw()
            event.ignore()
        else:
            super().keyPressEvent(event)

    def deactivate(self):
        self.regions.clear()
        if self._outline is not None:
            self.canvas.scene().removeItem(self._outline)
            self._outline = None
        super().deactivate()
