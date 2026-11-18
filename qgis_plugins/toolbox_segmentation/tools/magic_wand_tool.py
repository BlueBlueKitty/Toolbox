"""魔法棒地图工具：单击取种子 → 区域生长 → **预览** → 确认后才写入 Mask。

与桌面版一致的交互（真机反馈 #4）：

* 单击 = 取种子生成**预览**（不直接改 Mask），预览描边颜色 = **活动标签的颜色**；
* **单次选区**：新点击替换上一次预览；**合并选取**：多次点击累加进同一个预览；
* 面板「确认预览」/ ``Enter`` = 把预览写成一条可撤销的 Mask 补丁；
  面板「取消预览」/ ``Esc`` = 丢弃预览（不产生历史）；
* ``Ctrl+滚轮`` 调**容差**（``Ctrl+Shift+滚轮`` 每次 ±5），面板数值同步；
* 参数（比较模式/连通性/容差/最小面积/填孔）来自参数面板。
"""

from __future__ import annotations

import math

import numpy as np
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand

from ..adapters.undo import MaskPatchCommand, push_command
from ..adapters.crs_utils import transform_point
from ..core import magic_wand
from ..core.burn import map_to_pixel, pixel_to_map
from ..core.models import MagicWandParams, MaskPatch
from ..core.vectorize import binary_window_to_records
from ..adapters.geometry_ops import rings_to_geometry

WHEEL_TOLERANCE_STEP = 1
WHEEL_TOLERANCE_SHIFT_STEP = 5


class MagicWandTool(QgsMapTool):
    """在给定画布上工作的魔法棒工具（预览 + 确认）。"""

    def __init__(self, canvas, context) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.context = context
        self.params = _copy_params(context.wand_params())
        self._selection_mode = str(getattr(context, "selection_mode", "single"))
        self._results: list = []  # 累积的 WandResult（合并选取时多个）
        self._rubber: QgsRubberBand | None = None
        self._redo = []
        self._seed_point = None
        self._recompute = QTimer()
        self._recompute.setSingleShot(True)
        self._recompute.setInterval(250)
        self._recompute.timeout.connect(self.recompute)
        self.only_new = True
        self._busy = False
        self._cancelled = False
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.canvas.installEventFilter(self)

    # ------------------------------------------------------------------ 预览
    def _ensure_rubber(self) -> QgsRubberBand:
        if self._rubber is None:
            band = QgsRubberBand(self.canvas, Qgis.GeometryType.Polygon)
            band.setWidth(2)
            self._rubber = band
        return self._rubber

    def _apply_preview_color(self) -> None:
        """预览颜色跟随活动标签（真机反馈 #7）。"""
        band = self._ensure_rubber()
        color = self.context.active_label_color()
        band.setColor(QColor(color.red(), color.green(), color.blue(), 70))
        band.setStrokeColor(QColor(color.red(), color.green(), color.blue(), 235))

    def has_preview(self) -> bool:
        return bool(self._results)

    def total_pixels(self) -> int:
        combined = self._combined()
        if not combined:
            return 0
        bbox, mask = combined
        if self.only_new:
            x,y,w,h = bbox
            mask = mask & (self.context.mask_cache.mask[y:y+h,x:x+w] == 0)
        return int(mask.sum())

    def clear_preview(self) -> None:
        self._results = []
        self._redo = []
        self._seed_point = None
        self._recompute.stop()
        if self._rubber is not None:
            self._rubber.reset(Qgis.GeometryType.Polygon)
        self.context.notify_preview(None)

    # ------------------------------------------------------------------ 参数
    def set_selection_mode(self, mode: str) -> None:
        self._selection_mode = "merge" if str(mode) == "merge" else "single"
        if self._selection_mode == "single" and len(self._results) > 1:
            self._results = self._results[-1:]
            self._redraw_preview()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        """``Ctrl+滚轮`` 调容差（消费 = accept，见 ``qgsmaptool.cpp:202``）。"""
        modifiers = event.modifiers()
        if not (modifiers & Qt.KeyboardModifier.ControlModifier):
            event.ignore()
            return
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        step = (
            WHEEL_TOLERANCE_SHIFT_STEP
            if (modifiers & Qt.KeyboardModifier.ShiftModifier)
            else WHEEL_TOLERANCE_STEP
        )
        notches = max(1, int(round(abs(delta) / 120.0)))
        change = step * notches
        tolerance = int(self.params.tolerance) + (change if delta > 0 else -change)
        tolerance = max(0, min(255, tolerance))
        self.params.tolerance = tolerance
        self.context.set_wand_params(_copy_params(self.params))
        self.context.notify(f"魔法棒容差：{tolerance}", level=1)
        event.accept()

    # ------------------------------------------------------------------ 事件
    def canvasPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._pick(event.mapPoint())

    def eventFilter(self, watched, event):
        from qgis.PyQt.QtCore import QEvent
        if watched is self.canvas and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() in (Qt.Key.Key_Z, Qt.Key.Key_Y) and (self._results or self._redo):
                event.accept()
                if event.type() == QEvent.Type.KeyPress:
                    self.preview_history(event.key() == Qt.Key.Key_Y)
                return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        key = event.key()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_C:
                self._cancelled = True
                event.ignore()
                return
            if key in (Qt.Key.Key_Z, Qt.Key.Key_Y) and (self._results or self._redo):
                self.preview_history(key == Qt.Key.Key_Y)
                event.ignore()
                return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.confirm()
            event.ignore()  # 画布的按键语义是"反着的"：ignore() 才表示已消费
        elif key == Qt.Key.Key_Escape:
            self.clear_preview()
            self.context.notify("已取消魔法棒预览", level=1)
            event.ignore()
        else:
            super().keyPressEvent(event)

    def deactivate(self) -> None:  # noqa: D102 - Qt 接口
        if self.has_preview() and not self._busy:
            from qgis.PyQt.QtWidgets import QMessageBox
            if QMessageBox.question(self.canvas, "未确认预览", "切换工具前是否应用魔法棒预览？", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                self.confirm()
        self._cancelled = True
        self.canvas.removeEventFilter(self)
        self.clear_preview()
        super().deactivate()

    # ------------------------------------------------------------------ 逻辑
    def recompute(self):
        if self._seed_point is not None and not self._busy:
            point = self._seed_point
            if self._results:
                self._results.pop()
            self._pick(point)

    def parameters_changed(self):
        if self._seed_point is not None:
            self._recompute.start()

    def preview_history(self, redo=False):
        if redo and self._redo:
            self._results.append(self._redo.pop())
        elif not redo and self._results:
            self._redo.append(self._results.pop())
        if self._results:
            self._redraw_preview()
        else:
            if self._rubber is not None:
                self._rubber.reset(Qgis.GeometryType.Polygon)
            self.context.notify_preview(None)

    def _pick(self, point: QgsPointXY) -> None:
        if self._busy:
            return
        self._seed_point = QgsPointXY(point)
        self._busy = True
        self._cancelled = False
        try:
            self._pick_inner(point)
        except Exception as exc:
            self.context.notify(f"识别失败：{exc}", level=2)
        finally:
            self._busy = False

    def _pick_inner(self, point: QgsPointXY) -> None:
        cache = self.context.mask_cache
        if cache is None:
            self.context.notify("请先导入底图并初始化分割图层", level=2)
            return
        # 画布坐标 → 栅格坐标（工程 CRS 与影像 CRS 不同时必须换算，否则整体错位）
        point = transform_point(
            point, self.context.canvas_crs(), self.context.mask_crs()
        )
        col, row = map_to_pixel(point.x(), point.y(), cache.geotransform)
        seed_x, seed_y = int(math.floor(col)), int(math.floor(row))
        if not (0 <= seed_x < cache.width and 0 <= seed_y < cache.height):
            self.context.notify("种子点落在图像之外", level=2)
            return

        from ..adapters.wand_source import (
            map_from_pixel,
            pixel_from_map,
            sample_canvas_mapped,
            viewport_radius,
        )

        backend = None
        try:
            from ..adapters import wand_cv2

            backend = wand_cv2.backend()
        except Exception:  # pragma: no cover - 没有可选后端
            backend = None
        radius = viewport_radius(self.canvas, cache.geotransform)
        seed_map = (point.x(), point.y())
        result = None
        for attempt in range(20):
            roi = magic_wand.roi_around_seed(
                (seed_x, seed_y), (cache.height, cache.width), radius
            )
            if roi[2] <= 0 or roi[3] <= 0:
                break
            rgb, mapping = sample_canvas_mapped(
                self.canvas,
                cache.geotransform,
                roi,
                self.context.mask_crs(),
                layers=self.context.sample_layers(),
            )
            # 种子在**渲染图**里的位置：不能假设渲染网格与 ROI 网格 1:1
            local_col, local_row = pixel_from_map(mapping, seed_map[0], seed_map[1])
            # 纯数组识别放到工作线程；局部事件循环允许进度取消，地图点击由 busy 守卫拦截。
            from concurrent.futures import ThreadPoolExecutor
            from qgis.PyQt.QtCore import QEventLoop
            from qgis.PyQt.QtWidgets import QProgressDialog
            progress = QProgressDialog("正在识别（Ctrl+C 可取消）", "取消", 0, 0, self.canvas)
            progress.setMinimumDuration(0)
            progress.canceled.connect(lambda: setattr(self, "_cancelled", True))
            executor = ThreadPoolExecutor(max_workers=1)
            future = executor.submit(magic_wand.run, rgb, (int(local_col), int(local_row)), _copy_params(self.params), backend=backend)
            loop = QEventLoop()
            poll = QTimer()
            poll.timeout.connect(lambda: loop.quit() if future.done() or self._cancelled else None)
            poll.start(30)
            loop.exec()
            poll.stop()
            progress.canceled.disconnect()
            progress.close()
            executor.shutdown(wait=False)
            if self._cancelled:
                return
            result = future.result()
            if result.is_empty():
                break
            # 按实际 visibleExtent 将渲染网格重采样到 Mask 网格（非方形像元也适用）。
            bx, by, bw, bh = result.bbox
            left, top = map_from_pixel(mapping, bx, by)
            right, bottom = map_from_pixel(mapping, bx+bw, by+bh)
            bbox = _snap_bbox_to_pixels(cache, (min(left,right), max(left,right), min(top,bottom), max(top,bottom)))
            x, y, w, h = bbox
            xx = cache.geotransform[0] + (np.arange(x,x+w)+.5) * cache.geotransform[1]
            yy = cache.geotransform[3] + (np.arange(y,y+h)+.5) * cache.geotransform[5]
            cols = np.floor((xx-mapping["x_min"])/mapping["x_scale"]).astype(int)-bx
            rows = np.floor((mapping["y_max"]-yy)/mapping["y_scale"]).astype(int)-by
            valid = (rows[:,None] >= 0) & (rows[:,None] < bh) & (cols[None,:] >= 0) & (cols[None,:] < bw)
            result.mask = np.where(valid, result.mask[np.clip(rows,0,bh-1)[:,None],np.clip(cols,0,bw-1)[None,:]],0).astype(np.uint8)
            result.bbox = bbox
            result.pixel_area = int(result.mask.sum())
            if not magic_wand.touches_roi_border(result, roi) or (roi[2] == cache.width and roi[3] == cache.height):
                break
            radius *= 2
            self.context.notify(f"区域触到 ROI 边界，扩大范围重算（半径 {radius}）", level=1)

        if result is None or result.is_empty():
            if result is not None and result.filtered_by_min_area:
                self.context.notify(
                    f"区域仅 {result.measured_area} 像素，小于最小面积 {self.params.min_area}",
                    level=2,
                )
            else:
                self.context.notify("该点没有可生长的区域", level=2)
            return

        self._redo = []
        if self._selection_mode == "merge":
            self._results.append(result)
        else:
            self._results = [result]
        self._redraw_preview()
        self.context.notify(
            f"预览 {self.total_pixels()} 像素（"
            + ("合并选取" if self._selection_mode == "merge" else "单次选区")
            + "）；点「确认预览」写入 Mask，Esc 取消",
            level=1,
        )

    def _combined(self):
        """把累积结果合成一个 (bbox, mask)：多块时取并集包围盒。"""
        if not self._results:
            return None
        if len(self._results) == 1:
            result = self._results[0]
            return result.bbox, np.asarray(result.mask) > 0
        x0 = min(result.bbox[0] for result in self._results)
        y0 = min(result.bbox[1] for result in self._results)
        x1 = max(result.bbox[0] + result.bbox[2] for result in self._results)
        y1 = max(result.bbox[1] + result.bbox[3] for result in self._results)
        mask = np.zeros((y1 - y0, x1 - x0), dtype=bool)
        for result in self._results:
            bx, by, bw, bh = result.bbox
            mask[by - y0:by - y0 + bh, bx - x0:bx - x0 + bw] |= np.asarray(result.mask) > 0
        return (x0, y0, x1 - x0, y1 - y0), mask

    def _redraw_preview(self) -> None:
        combined = self._combined()
        if combined is None:
            self.clear_preview()
            return
        bbox, mask = combined
        cache = self.context.mask_cache
        if self.only_new:
            x, y, w, h = bbox
            mask = mask & (cache.mask[y:y+h, x:x+w] == 0)
        band = self._ensure_rubber()
        band.reset(Qgis.GeometryType.Polygon)
        self._apply_preview_color()
        records = binary_window_to_records(
            mask,
            bbox,
            self.context.active_label_id(),
            cache.geotransform,
            connectivity=int(self.params.connectivity or 8),
            source_tool="magic_wand",
        )
        for record in records:
            exterior = [
                list(pixel_to_map(x, y, cache.geotransform)) for x, y in record.exterior
            ]
            holes = [
                [list(pixel_to_map(x, y, cache.geotransform)) for x, y in ring]
                for ring in record.holes
            ]
            geometry = rings_to_geometry(exterior, holes)
            if not geometry.isNull():
                # 传图层：QGIS 会把几何从栅格 CRS 换算到画布 CRS 再画（避免预览错位）
                band.addGeometry(geometry, cache.layer)
        self.context.notify_preview(self.total_pixels())

    def confirm(self) -> int:
        """把预览写进 Mask（一条可撤销命令）；返回写入的像素数。"""
        combined = self._combined()
        if combined is None:
            return 0
        cache = self.context.mask_cache
        annotation = self.context.annotation_layer
        bbox, mask = combined
        label_id = self.context.active_label_id()
        if label_id <= 0:
            self.context.notify("请先选择一个活动标签", level=2)
            return 0
        x, y, width, height = bbox
        before = cache.mask[y:y + height, x:x + width].copy()
        mask = mask & (before == 0)
        if not mask.any():
            self.clear_preview()
            self.context.notify("预览没有新增像素", level=1)
            return 0
        after = before.copy()
        after[mask] = np.uint16(label_id)
        patch = MaskPatch(tuple(bbox), before, after)
        if not push_command(
            annotation.layer, MaskPatchCommand(cache, patch.bbox, patch.before, patch.after, "魔法棒")
        ):
            return 0
        written = int(mask.sum())
        self.clear_preview()
        self.context.notify(f"魔法棒已写入 {written} 像素（标签 {label_id}）", level=0)
        return written


def _snap_bbox_to_pixels(cache, bbox_map) -> tuple[int, int, int, int]:
    """把（图像 CRS 的）地图范围吸附回图像像素包围盒。"""
    x_min, x_max, y_min, y_max = (float(value) for value in bbox_map)
    col_min, row_max = map_to_pixel(x_min, y_min, cache.geotransform)
    col_max, row_min = map_to_pixel(x_max, y_max, cache.geotransform)
    x0 = int(math.floor(min(col_min, col_max)))
    y0 = int(math.floor(min(row_min, row_max)))
    x1 = int(math.ceil(max(col_min, col_max)))
    y1 = int(math.ceil(max(row_min, row_max)))
    x0 = max(0, min(x0, cache.width - 1))
    y0 = max(0, min(y0, cache.height - 1))
    x1 = max(x0 + 1, min(x1, cache.width))
    y1 = max(y0 + 1, min(y1, cache.height))
    return x0, y0, x1 - x0, y1 - y0


def _copy_params(params: MagicWandParams) -> MagicWandParams:
    """轻量复制，避免工具与面板共用同一个对象造成意外串改。"""
    return MagicWandParams(
        tolerance=int(params.tolerance),
        connectivity=int(params.connectivity),
        min_area=int(params.min_area),
        similarity_mode=str(params.similarity_mode),
        fill_small_holes=bool(params.fill_small_holes),
        fill_all_holes=bool(params.fill_all_holes),
    )
