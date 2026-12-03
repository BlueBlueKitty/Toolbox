"""矩形、多边形绘制草稿，提交时直接栅格化到 Mask。"""

from __future__ import annotations

import math

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis, QgsGeometry, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand

from ..adapters.crs_utils import transform_point
from ..adapters.undo import push_patches
from ..core.burn import map_to_pixel, rasterize_wkt_into_mask

PREVIEW_COLOR = "#ff8c00"
MIN_FREEHAND_DISTANCE_PX = 2.0   # 连续绘制时的最小采点间距（图像像素）


class _BaseDrawTool(QgsMapTool):
    """矩形/多边形工具的公共部分：预览橡皮筋、活动标签、提交要素。"""

    tool_name = "draw"
    command_text = "绘制标注"

    def __init__(self, canvas, context) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.context = context
        self._rubber: QgsRubberBand | None = None
        self.setCursor(Qt.CursorShape.CrossCursor)

    # ------------------------------------------------------------------ 坐标
    def _convert(self, point: QgsPointXY) -> QgsPointXY:
        """把画布坐标变换到 Mask 栅格的坐标系。"""
        return transform_point(point, self.context.canvas_crs(), self.context.mask_crs())

    # ------------------------------------------------------------------ 预览
    def _ensure_rubber(self) -> QgsRubberBand:
        if self._rubber is None:
            band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
            band.setWidth(2)
            self._rubber = band
            self.refresh_preview_color()
        return self._rubber

    def refresh_preview_color(self) -> None:
        if self._rubber is not None:
            color = self.context.active_label_color()
            self._rubber.setFillColor(QColor(color.red(), color.green(), color.blue(), 90))
            self._rubber.setStrokeColor(QColor(color.red(), color.green(), color.blue(), 230))

    def _preview_geometry(self, geometry):
        """把几何加进预览（带图层 → 由 QGIS 换算 CRS 显示）。"""
        layer = self.context.mask_cache.layer
        band = self._ensure_rubber()
        if not geometry.isNull():
            band.addGeometry(geometry, layer)

    def clear_preview(self) -> None:
        if self._rubber is not None:
            self._rubber.reset(Qgis.GeometryType.Polygon)

    def deactivate(self) -> None:  # noqa: D102 - Qt 接口
        self.clear_preview()
        super().deactivate()

    # ------------------------------------------------------------------ 提交
    def _map_ring(self, points: list[QgsPointXY]) -> list[list[float]]:
        return [[float(point.x()), float(point.y())] for point in points]

    def commit_polygon(self, points: list[QgsPointXY], text: str | None = None) -> int:
        """把绘制的面栅格化为一次可撤销的 Mask 编辑。"""
        if len(points) < 3:
            self.context.notify("至少需要 3 个点", level=2)
            return 0
        cache = self.context.mask_cache
        if cache is None:
            self.context.notify("请先初始化分割图层", level=2)
            return 0
        label_id = int(self.context.active_label_id())
        if label_id <= 0:
            self.context.notify("请先选择一个活动标签", level=2)
            return 0
        ring = self._map_ring(points)
        ring.append(list(ring[0]))
        geometry = QgsGeometry.fromPolygonXY(
            [[QgsPointXY(x, y) for x, y in ring]]
        )
        if geometry.isEmpty():
            return 0
        patch = rasterize_wkt_into_mask(cache.mask, geometry.asWkt(), label_id, cache.geotransform)
        self.clear_preview()
        if not push_patches(cache.layer, cache, [patch], text or self.command_text):
            return 0
        self.context.notify(
            f"已绘制 {self.command_text}（标签 {label_id}），可用 Ctrl+Z 撤销", level=1
        )
        return 1

    def _pixel_distance(self, first: QgsPointXY, second: QgsPointXY) -> float:
        cache = self.context.mask_cache
        if cache is None:
            return 0.0
        x1, y1 = map_to_pixel(first.x(), first.y(), cache.geotransform)
        x2, y2 = map_to_pixel(second.x(), second.y(), cache.geotransform)
        return math.hypot(x1 - x2, y1 - y2)


class RectangleDrawTool(_BaseDrawTool):
    """按下-拖动-抬起画矩形。"""

    tool_name = "rectangle"
    command_text = "画矩形"

    def __init__(self, canvas, context) -> None:
        super().__init__(canvas, context)
        self._origin: QgsPointXY | None = None

    def canvasPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._origin = self._convert(QgsPointXY(event.mapPoint()))
        self._update_preview(self._origin)

    def canvasMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._origin is None:
            return
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        self._update_preview(self._convert(QgsPointXY(event.mapPoint())))

    def canvasReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton or self._origin is None:
            return
        corner = self._convert(QgsPointXY(event.mapPoint()))
        origin = self._origin
        self._origin = None
        if self._pixel_distance(origin, corner) < 1.0:
            self.clear_preview()
            self.context.notify("矩形太小，已忽略", level=2)
            return
        points = [
            QgsPointXY(origin.x(), origin.y()),
            QgsPointXY(corner.x(), origin.y()),
            QgsPointXY(corner.x(), corner.y()),
            QgsPointXY(origin.x(), corner.y()),
        ]
        self.commit_polygon(points, "画矩形")

    def _update_preview(self, corner: QgsPointXY) -> None:
        origin = self._origin
        if origin is None:
            return
        self._ensure_rubber().reset(Qgis.GeometryType.Polygon)
        geometry = QgsGeometry.fromPolygonXY(
            [
                [
                    QgsPointXY(origin.x(), origin.y()),
                    QgsPointXY(corner.x(), origin.y()),
                    QgsPointXY(corner.x(), corner.y()),
                    QgsPointXY(origin.x(), corner.y()),
                    QgsPointXY(origin.x(), origin.y()),
                ]
            ]
        )
        self._preview_geometry(geometry)


class PolygonDrawTool(_BaseDrawTool):
    """多边形：按下拖动连续绘制；也支持逐点单击 + 双击/右键/回车结束。"""

    tool_name = "polygon"
    command_text = "画多边形"

    def __init__(self, canvas, context) -> None:
        super().__init__(canvas, context)
        self._points: list[QgsPointXY] = []
        self._dragging = False

    def canvasPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() == Qt.MouseButton.RightButton:
            self._finish()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = self._convert(QgsPointXY(event.mapPoint()))
        self._dragging = True
        self._points.append(point)
        self._refresh_preview()

    def canvasMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        point = self._convert(QgsPointXY(event.mapPoint()))
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            # 连续绘制：按最小像素间距采点，避免抖动产生大量顶点
            if not self._points or self._pixel_distance(self._points[-1], point) >= MIN_FREEHAND_DISTANCE_PX:
                self._points.append(point)
                self._refresh_preview()
        elif self._points:
            self._cursor_point = point
            self._refresh_preview(cursor=point)

    def canvasReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._dragging = False
        # 与桌面版一致，松开鼠标仅停止采点，草稿等用户确认后再提交。

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._finish()
            event.ignore()  # 消费（画布的按键语义是"反着的"，见 paint_tool 注释）
        elif key == Qt.Key.Key_Escape:
            self.cancel()
            event.ignore()
        elif key == Qt.Key.Key_Backspace and self._points:
            self._points.pop()
            self._refresh_preview()
            event.ignore()
        else:
            super().keyPressEvent(event)

    def canvasDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        self._finish()

    def cancel(self) -> None:
        self._points = []
        self._dragging = False
        self.clear_preview()
        self.context.notify("已取消多边形绘制", level=1)

    def _finish(self) -> None:
        points = list(self._points)
        self._points = []
        self._dragging = False
        if len(points) < 3:
            self.clear_preview()
            self.context.notify("多边形至少需要 3 个点", level=2)
            return
        self.commit_polygon(points, "画多边形")

    def _refresh_preview(self, cursor: QgsPointXY | None = None) -> None:
        if not self._points:
            self.clear_preview()
            return
        self._ensure_rubber().reset(Qgis.GeometryType.Polygon)
        points = list(self._points)
        if cursor is not None:
            points.append(cursor)
        if len(points) < 2:
            return
        ring = points + [points[0]]
        geometry = QgsGeometry.fromPolygonXY(
            [[QgsPointXY(point.x(), point.y()) for point in ring]]
        )
        self._preview_geometry(geometry)


__all__ = ["RectangleDrawTool", "PolygonDrawTool"]
