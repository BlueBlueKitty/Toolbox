"""笔刷 / 橡皮擦地图工具（Phase 3）。

语义与桌面版对齐：

* **按下 → 拖动 → 抬起**：一整笔（stroke）在抬起时提交为**一条**可撤销的 Mask 补丁
  （桌面版也是"会话内累积并集 bbox，抬起时单条补丁"）；
* 笔刷写**活动标签值**，橡皮擦写 0；
* 足迹可以是**圆形**或**矩形**（桌面版的"矩形样式"）；
* 半径以**图像像素**为单位（与桌面版一致），绘制时直接在像素空间盖章，
  足迹预览才换算成地图单位；
* 键盘/滚轮：``Esc`` 取消当前笔画（不产生历史）；``]``/``=``/``+`` 半径 +1、``[``/``-`` 半径 −1；
  **``Ctrl+滚轮`` 调半径**（每格 ±1，``Ctrl+Shift+滚轮`` 每格 ±5），不按 Ctrl 时滚轮照常缩放地图；
  按键需要画布有焦点（焦点在别的 Dock 上时不会到达地图工具）；
* 半径与足迹形状由插件持久化到 ``~/.toolbox/qgis_segmentation.ini`` 的 ``[brush]``，
  并同步到标签面板里的控件。

撤销实现要点：每一笔盖章前先记下"盖章前该窗口的像素"，抬起时按**逆序**把这些原始值
回填进并集窗口，就得到整笔的 ``before``；这样任意重叠、任意路径都能精确回退，且不需要
在会话开始时预留内存。
"""

from __future__ import annotations

import math

import numpy as np
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand

from ..adapters.undo import MaskPatchCommand, push_command
from ..adapters.crs_utils import transform_point
from ..core.burn import map_to_pixel
from ..core.models import MaskPatch

MIN_RADIUS_PX = 1
MAX_RADIUS_PX = 400
WHEEL_STEP = 1          # Ctrl+滚轮 每格增减
WHEEL_SHIFT_STEP = 5    # Ctrl+Shift+滚轮 每格增减（快速调）


def stamp_shape(radius: int, rectangle: bool) -> np.ndarray:
    """生成一个 (d, d) 的足迹布尔掩膜（d = 2*radius+1）。"""
    radius = max(MIN_RADIUS_PX, int(radius))
    size = radius * 2 + 1
    if rectangle:
        return np.ones((size, size), dtype=bool)
    offsets = np.arange(size) - radius
    yy, xx = np.meshgrid(offsets, offsets, indexing="ij")
    return (xx * xx + yy * yy) <= radius * radius + radius * 0.5


class PaintTool(QgsMapTool):
    """笔刷（``erase=False``）或橡皮擦（``erase=True``）。"""

    def __init__(self, canvas, context, *, erase: bool = False) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.context = context
        self.erase = bool(erase)
        # 笔刷与橡皮擦**各自独立**的半径/足迹（真机反馈 #4）
        if self.erase:
            self.radius_px = int(getattr(context, "eraser_radius_px", 12))
            self.rectangle = bool(getattr(context, "eraser_rectangle", False))
        else:
            self.radius_px = int(getattr(context, "brush_radius_px", 10))
            self.rectangle = bool(getattr(context, "brush_rectangle", False))
        self._session: dict | None = None
        self._stamp_count = 0
        self._footprint: QgsRubberBand | None = None
        self._last_point = None
        self.setCursor(Qt.CursorShape.CrossCursor)

    # ------------------------------------------------------------------ 足迹
    def _ensure_footprint(self) -> QgsRubberBand:
        if self._footprint is None:
            band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
            band.setWidth(1)
            self._footprint = band
        return self._footprint

    def _footprint_color(self) -> QColor:
        """笔刷 = 活动标签颜色；橡皮擦 = 白色描边（真机反馈 #7）。"""
        if self.erase:
            return QColor(255, 255, 255, 220)
        color = self.context.active_label_color()
        color.setAlpha(210)
        return color

    def refresh_footprint(self) -> None:
        """参数被面板/滚轮改过之后重画足迹（沿用最后一次鼠标位置）。"""
        self.update_footprint(self._last_point)

    def update_footprint(self, point: QgsPointXY | None) -> None:
        """在光标处显示足迹（半径按图像像素换算成地图单位）。

        足迹在**栅格 CRS** 里构造，再交给画布按 CRS 换算显示（``addGeometry(geom, layer)``），
        这样工程 CRS 与影像 CRS 不一致时足迹也不会偏。
        """
        band = self._ensure_footprint()
        band.reset(Qgis.GeometryType.Polygon)
        if point is None:
            return
        cache = self.context.mask_cache
        if cache is None:
            return
        band.setColor(self._footprint_color())
        point = transform_point(
            point, self.context.canvas_crs(), self.context.mask_crs()
        )
        geotransform = cache.geotransform
        pixel_size = abs(float(geotransform[1])) or 1.0
        radius = max(MIN_RADIUS_PX, int(self.radius_px)) * pixel_size
        if self.rectangle:
            corners = [
                (point.x() - radius, point.y() - radius),
                (point.x() + radius, point.y() - radius),
                (point.x() + radius, point.y() + radius),
                (point.x() - radius, point.y() + radius),
            ]
            band.addGeometry(_polygon_geometry(corners), cache.layer)
            return
        steps = 24
        corners = [
            (
                point.x() + radius * math.cos(2 * math.pi * index / steps),
                point.y() + radius * math.sin(2 * math.pi * index / steps),
            )
            for index in range(steps)
        ]
        band.addGeometry(_polygon_geometry(corners), cache.layer)

    # ------------------------------------------------------------------ 事件
    def canvasPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.begin_stroke()
        self.paint_map_point(event.mapPoint())

    def canvasMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        self._last_point = event.mapPoint()
        self.update_footprint(self._last_point)
        if self._session is None:
            return
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        self.paint_map_point(self._last_point)

    def canvasReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        painted = self.end_stroke()
        if painted:
            self.context.notify(
                f"{'橡皮擦' if self.erase else '笔刷'}完成一笔：{painted} 像素", level=1
            )

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        """快捷键：``Esc`` 取消本笔；``]``/``=``/``+`` 半径 +1；``[``/``-`` 半径 −1。

        必须调用 ``event.ignore()``：QGIS 画布先把事件 ``accept()`` 再转给地图工具，
        而**工具 ignore() 才表示"已消费"**（``qgsmapcanvas.cpp:2314-2327`` 的注释说明这是历史遗留的
        反向语义）。不调用的话，``-``/``+`` 会同时触发画布默认的**缩放**。
        """
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.cancel_stroke()
            self.context.notify("已取消当前笔画", level=1)
            event.ignore()
        elif key in (Qt.Key.Key_BracketLeft, Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
            self.set_radius(self.radius_px - 1)
            event.ignore()
        elif key in (Qt.Key.Key_BracketRight, Qt.Key.Key_Equal, Qt.Key.Key_Plus):
            self.set_radius(self.radius_px + 1)
            event.ignore()
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        """``Ctrl+滚轮`` 调半径（与桌面版一致）；不按 Ctrl 时让画布照常缩放。

        注意这里与 :meth:`keyPressEvent` 的语义**相反**：
        ``QgsMapTool::wheelEvent`` 默认实现是 ``e->ignore()``，画布检查 ``e->isAccepted()``
        （``maptools/qgsmaptool.cpp:202-205``、``qgsmapcanvas.cpp:2680-2685``），
        所以"我消费了这个滚轮"要调 ``accept()``。
        """
        modifiers = event.modifiers()
        if not (modifiers & Qt.KeyboardModifier.ControlModifier):
            event.ignore()  # 交给画布缩放
            return
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        step = (
            WHEEL_SHIFT_STEP
            if (modifiers & Qt.KeyboardModifier.ShiftModifier)
            else WHEEL_STEP
        )
        # 普通鼠标一格 120；精密鼠标给更小的增量，按刻度数换算
        notches = max(1, int(round(abs(delta) / 120.0)))
        change = step * notches
        self.set_radius(self.radius_px + (change if delta > 0 else -change))
        event.accept()  # 消费掉，避免同时缩放画布

    def deactivate(self) -> None:  # noqa: D102 - Qt 接口
        self.cancel_stroke()
        if self._footprint is not None:
            self._footprint.reset(Qgis.GeometryType.Polygon)
        super().deactivate()

    # ------------------------------------------------------------------ 会话
    def set_radius(self, radius: int) -> int:
        """设置半径（图像像素）：写回**本工具**（笔刷或橡皮擦）的参数。"""
        self.radius_px = int(max(MIN_RADIUS_PX, min(MAX_RADIUS_PX, int(radius))))
        if self.erase:
            self.context.set_eraser_radius(self.radius_px)
        else:
            self.context.set_brush_radius(self.radius_px)
        self.context.notify(
            f"{'橡皮擦' if self.erase else '笔刷'}半径：{self.radius_px} 像素", level=1
        )
        self.refresh_footprint()
        return self.radius_px

    def set_footprint(self, rectangle: bool) -> bool:
        """切换圆形/矩形足迹（同步到对应工具的设置）。"""
        self.rectangle = bool(rectangle)
        if self.erase:
            self.context.set_eraser_footprint(self.rectangle)
        else:
            self.context.set_brush_footprint(self.rectangle)
        self.refresh_footprint()
        return self.rectangle

    def begin_stroke(self) -> None:
        """开始一笔（清空上一次会话）。"""
        self._session = {"stamps": [], "painted": 0}

    def paint_map_point(self, point: QgsPointXY) -> int:
        """按地图坐标盖章（先把画布坐标换算到栅格 CRS，再换算成像素）。"""
        cache = self.context.mask_cache
        if cache is None:
            return 0
        point = transform_point(
            point, self.context.canvas_crs(), self.context.mask_crs()
        )
        col, row = map_to_pixel(point.x(), point.y(), cache.geotransform)
        return self.paint_at_pixel(int(math.floor(col)), int(math.floor(row)))

    def paint_at_pixel(self, pixel_x: int, pixel_y: int) -> int:
        """在像素位置盖一次足迹；返回本次新写入的像素数。"""
        cache = self.context.mask_cache
        if cache is None:
            return 0
        if self._session is None:
            self.begin_stroke()
        value = 0 if self.erase else int(self.context.active_label_id())
        if not self.erase and value <= 0:
            self.context.notify("请先选择一个活动标签", level=2)
            return 0

        stamp = stamp_shape(self.radius_px, self.rectangle)
        size = stamp.shape[0]
        radius = size // 2
        x0 = int(pixel_x) - radius
        y0 = int(pixel_y) - radius
        # 裁剪到图像范围
        src_x0 = max(0, -x0)
        src_y0 = max(0, -y0)
        dst_x0 = max(0, x0)
        dst_y0 = max(0, y0)
        width = min(size - src_x0, cache.width - dst_x0)
        height = min(size - src_y0, cache.height - dst_y0)
        if width <= 0 or height <= 0:
            return 0
        window_stamp = stamp[src_y0:src_y0 + height, src_x0:src_x0 + width]
        bbox = (dst_x0, dst_y0, width, height)
        before = cache.mask[dst_y0:dst_y0 + height, dst_x0:dst_x0 + width].copy()
        after = before.copy()
        modified = window_stamp & (after != np.uint16(value))
        if not modified.any():
            return 0
        after[window_stamp] = np.uint16(value)
        cache.apply_patch(bbox, after)
        self._stamp_count += 1
        if self._stamp_count % 2 == 0:  # 节流刷新，拖动更顺滑
            cache.flush()
        self._session["stamps"].append((bbox, before, modified))
        written = int(modified.sum())
        self._session["painted"] += written
        return written

    def end_stroke(self) -> int:
        """提交这一笔：压入一条可撤销的 Mask 补丁，返回写入像素数。"""
        session = self._session
        self._session = None
        if not session or not session["stamps"]:
            return 0
        cache = self.context.mask_cache
        annotation = self.context.annotation_layer
        if cache is None or annotation is None:
            return 0
        stamps = session["stamps"]
        union = _union_bbox([item[0] for item in stamps])
        after = cache.mask[union[1]:union[1] + union[3], union[0]:union[0] + union[2]].copy()
        before = after.copy()
        # 逆序回填"盖章前的原值"，重叠区域自然得到最初的值
        for bbox, before_window, modified in reversed(stamps):
            offset_x = bbox[0] - union[0]
            offset_y = bbox[1] - union[1]
            target = before[offset_y:offset_y + bbox[3], offset_x:offset_x + bbox[2]]
            target[modified] = before_window[modified]
        patch = MaskPatch(tuple(union), before, after)
        text = "橡皮擦" if self.erase else "笔刷"
        if not push_command(
            annotation.layer, MaskPatchCommand(cache, patch.bbox, patch.before, patch.after, text)
        ):
            return 0
        cache.flush()
        return int(session["painted"])

    def cancel_stroke(self) -> int:
        """放弃当前笔画：把这一笔改过的像素还原（不产生历史）。"""
        session = self._session
        self._session = None
        if not session or not session["stamps"]:
            return 0
        cache = self.context.mask_cache
        if cache is None:
            return 0
        restored = 0
        for bbox, before_window, modified in reversed(session["stamps"]):
            after = cache.mask[bbox[1]:bbox[1] + bbox[3], bbox[0]:bbox[0] + bbox[2]].copy()
            after[modified] = before_window[modified]
            cache.apply_patch(bbox, after)
            restored += int(modified.sum())
        cache.flush()
        return restored


def _union_bbox(boxes: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    """若干 (x, y, w, h) 的并集包围盒。"""
    x0 = min(box[0] for box in boxes)
    y0 = min(box[1] for box in boxes)
    x1 = max(box[0] + box[2] for box in boxes)
    y1 = max(box[1] + box[3] for box in boxes)
    return x0, y0, x1 - x0, y1 - y0


def _polygon_geometry(corners: list[tuple[float, float]]):
    """由角点构造 QgsGeometry（自动闭合）。"""
    from ..adapters.geometry_ops import rings_to_geometry

    return rings_to_geometry(list(corners) + [corners[0]])
