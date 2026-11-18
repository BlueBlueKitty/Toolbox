"""绘制工具：矩形与多边形（支持"按下左键拖动连续绘制"）。

与桌面版一致：画出来的图形**直接成为标注要素**，再经由 ``BurnController`` 自动烧录进 Mask
（所以撤销是一次 Ctrl+Z 同时回退几何与像素，与原生数字化工具完全一致的路径）。

为了走同一条链路，提交时使用 QGIS 的编辑命令宏：

    layer.beginEditCommand("画矩形")   # = undoStack()->beginMacro()
    layer.addFeature(feature)         # 触发 featureAdded → 烧录（并入同一个宏）
    layer.endEditCommand()

多边形支持两种画法（都体现在同一个工具里）：

* **按下左键拖动 = 连续绘制**（freehand）：移动过程中按最小像素间距采点；
* 单击-单击-单击 + **双击/右键/回车** 结束：逐点勾画（与 QGIS 原生做法一致）。
"""

from __future__ import annotations

import math

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis, QgsFeature, QgsGeometry, QgsPointXY, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand

from ..adapters.crs_utils import transform_point
from ..core.burn import map_to_pixel, pixel_to_map
from ..core.models import utc_now_iso

PREVIEW_COLOR = "#ff8c00"
MIN_FREEHAND_DISTANCE_PX = 2.0   # 连续绘制时的最小采点间距（图像像素）
CLOSE_DISTANCE_PX = 8.0          # 单击模式下判定"闭合多边形"的距离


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
    def _layer_crs(self):
        """标注图层的 CRS：采集到的点一律先换算到它，预览与提交才不会偏。"""
        annotation = self.context.annotation_layer
        layer = annotation.layer if annotation is not None else None
        return layer.crs() if layer is not None else None

    def _convert(self, point: QgsPointXY) -> QgsPointXY:
        """画布坐标 → 标注图层坐标。"""
        return transform_point(point, self.context.canvas_crs(), self._layer_crs())

    # ------------------------------------------------------------------ 预览
    def _ensure_rubber(self) -> QgsRubberBand:
        if self._rubber is None:
            band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
            color = self.context.active_label_color()
            band.setColor(QColor(color.red(), color.green(), color.blue(), 90))
            band.setStrokeColor(QColor(color.red(), color.green(), color.blue(), 230))
            band.setWidth(2)
            self._rubber = band
        return self._rubber

    def _preview_geometry(self, geometry):
        """把几何加进预览（带图层 → 由 QGIS 换算 CRS 显示）。"""
        annotation = self.context.annotation_layer
        layer = annotation.layer if annotation is not None else None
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
        """把一串地图坐标点作为面要素提交（自动烧录进 Mask）。"""
        if len(points) < 3:
            self.context.notify("至少需要 3 个点", level=2)
            return 0
        annotation = self.context.annotation_layer
        if annotation is None:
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
        layer = annotation.layer
        feature = QgsFeature(layer.fields())
        feature.setGeometry(geometry)
        attributes = [None] * len(layer.fields())
        label_index = annotation.label_field_index
        if label_index >= 0:
            attributes[label_index] = int(label_id)
        name_index = annotation.field_index("label")
        if name_index >= 0:
            label = self.context.label_name(label_id)
            attributes[name_index] = label
        source_index = annotation.field_index("source_tool")
        if source_index >= 0:
            attributes[source_index] = self.tool_name
        area_index = annotation.field_index("pixel_area")
        if area_index >= 0:
            attributes[area_index] = float(geometry.area())
        updated_index = annotation.field_index("updated_at")
        if updated_index >= 0:
            attributes[updated_index] = utc_now_iso()
        feature.setAttributes(attributes)

        layer.beginEditCommand(text or self.command_text)
        ok = layer.addFeature(feature)
        layer.endEditCommand()
        self.clear_preview()
        if not ok:
            self.context.notify("要素创建失败", level=2)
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
        if self._points and self._pixel_distance(self._points[0], point) <= CLOSE_DISTANCE_PX:
            self._finish()
            return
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
        if not self._dragging:
            return
        self._dragging = False
        # 按下-拖动-抬起 视为连续绘制一次成面；只点一下则等待后续单击
        if len(self._points) >= 3 and self._is_freehand():
            self._finish()

    def _is_freehand(self) -> bool:
        return len(self._points) >= 3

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
