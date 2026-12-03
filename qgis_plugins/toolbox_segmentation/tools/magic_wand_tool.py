"""魔法棒地图工具：单击取种子 → 区域生长 → **预览** → 确认后才写入 Mask。

与桌面版一致的交互（真机反馈 #4）：

* 单击 = 取种子生成**预览**（不直接改 Mask），预览填充使用活动标签的颜色；
* **单次选区**：新点击替换上一次预览；**合并选取**：多次点击累加进同一个预览；
* 面板「确认预览」/ ``Enter`` = 把预览写成一条可撤销的 Mask 补丁；
  面板「取消预览」/ ``Esc`` = 丢弃预览（不产生历史）；
* ``Ctrl+滚轮`` 调**容差**（``Ctrl+Shift+滚轮`` 每次 ±5），面板数值同步；
* 参数（比较模式/连通性/容差/最小面积/填孔）来自参数面板。
"""

from __future__ import annotations

import math
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from qgis.PyQt.QtCore import QEvent, QEventLoop, QObject, Qt, QTimer, pyqtSignal
from qgis.core import QgsPointXY
from qgis.gui import QgsMapTool

from ..adapters.undo import MaskPatchCommand, push_command
from ..adapters.crs_utils import transform_point
from ..adapters.qt_utils import is_alive
from ..core import magic_wand
from ..core.burn import map_to_pixel
from ..core.models import MagicWandParams, MaskPatch

WHEEL_TOLERANCE_STEP = 1
WHEEL_TOLERANCE_SHIFT_STEP = 5
# 渲染 RGB 是 RGBA 数组的视图，按每像素 4 字节限制缓存。
RENDER_CACHE_BYTES = 64 * 1024 * 1024
RENDER_CACHE_WINDOWS = 4
RENDER_SOURCE_SIGNALS = (
    "dataChanged", "dataSourceChanged", "crsChanged", "styleChanged", "rendererChanged", "repaintRequested",
)


class _RecognitionEvents(QObject):
    finished = pyqtSignal()


class MagicWandTool(QgsMapTool):
    """在给定画布上工作的魔法棒工具（预览 + 确认）。"""

    def __init__(self, canvas, context) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.context = context
        self.params = _copy_params(context.wand_params())
        self._selection_mode = str(getattr(context, "selection_mode", "single"))
        self._results: list = []  # 累积的 WandResult（合并选取时多个）
        self._redo = []
        self._seed_point = None
        self._recompute = QTimer()
        self._recompute.setSingleShot(True)
        self._recompute.setInterval(250)
        self._recompute.timeout.connect(self.recompute)
        self._busy = False
        self._cancelled = False
        self._recognition_loop: QEventLoop | None = None
        self._render_source = None
        self._render_key = None
        self._render_cache = OrderedDict()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.canvas.installEventFilter(self)

    # ------------------------------------------------------------------ 预览
    def has_preview(self) -> bool:
        return bool(self._results)

    def total_pixels(self) -> int:
        preview = self._preview_pixels()
        return int(np.count_nonzero(preview[1])) if preview is not None else 0

    def clear_preview(self) -> None:
        if self._busy:
            self._cancel_recognition()
        self._results = []
        self._redo = []
        self._seed_point = None
        self._recompute.stop()
        self.context.clear_mask_preview()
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
        self.context.notify(f"魔法棒容差：{self.params.tolerance}", level=1)
        event.accept()

    # ------------------------------------------------------------------ 事件
    def canvasPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._pick(event.mapPoint())

    def eventFilter(self, watched, event):
        if watched is not self.canvas or event.type() not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            return False
        if not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False
        key = event.key()
        if key == Qt.Key.Key_C and self._busy:
            if event.type() == QEvent.Type.KeyPress:
                self._cancel_recognition()
        elif key in (Qt.Key.Key_Z, Qt.Key.Key_Y) and (self._results or self._redo):
            if event.type() == QEvent.Type.KeyPress:
                self.preview_history(key == Qt.Key.Key_Y)
        else:
            return False
        event.accept()
        return True

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        key = event.key()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_C and self._busy:
                self._cancel_recognition()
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
        self.canvas.removeEventFilter(self)
        self.clear_preview()
        self._set_render_source(None)
        super().deactivate()

    # ------------------------------------------------------------------ 逻辑
    def _cancel_recognition(self) -> None:
        self._cancelled = True
        if self._recognition_loop is not None:
            self._recognition_loop.quit()

    def _invalidate_render_cache(self, *_args) -> None:
        self._render_cache.clear()
        if self._busy:
            self._cancel_recognition()

    def _set_render_source(self, layer) -> None:
        if self._render_source is layer:
            return
        if is_alive(self._render_source):
            for name in RENDER_SOURCE_SIGNALS:
                getattr(self._render_source, name).disconnect(self._invalidate_render_cache)
        self._render_cache.clear()
        self._render_source = layer
        if layer is not None:
            for name in RENDER_SOURCE_SIGNALS:
                getattr(layer, name).connect(self._invalidate_render_cache)

    def _sample_roi(self, layer, geotransform, crs, roi):
        """仅复用同一渲染网格，避免裁切缓存改变重采样结果。"""
        from ..adapters.wand_source import sample_canvas_mapped

        key = (geotransform, crs, self.canvas.layerStyleOverrides(), layer.source())
        if self._render_key != key:
            self._render_cache.clear()
            self._render_key = key
        if roi in self._render_cache:
            self._render_cache.move_to_end(roi)
            return self._render_cache[roi]

        sample = sample_canvas_mapped(self.canvas, geotransform, roi, crs, layers=[layer])
        size = roi[2] * roi[3] * 4
        if size <= RENDER_CACHE_BYTES and not self._cancelled:
            self._render_cache[roi] = sample
            while (
                len(self._render_cache) > RENDER_CACHE_WINDOWS
                or sum(w * h * 4 for _, _, w, h in self._render_cache) > RENDER_CACHE_BYTES
            ):
                self._render_cache.popitem(last=False)
        return sample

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
            self.context.clear_mask_preview()
            self.context.notify_preview(None)

    def _pick(self, point: QgsPointXY) -> None:
        if self._busy:
            return
        self._seed_point = QgsPointXY(point)
        self._busy = True
        self._cancelled = False
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            self._pick_inner(point, executor)
        except Exception as exc:
            self.context.notify(f"识别失败：{exc}", level=2)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
            self._busy = False

    def _pick_inner(self, point: QgsPointXY, executor: ThreadPoolExecutor) -> None:
        cache = self.context.mask_cache
        if cache is None:
            self.context.notify("请先导入底图并初始化分割图层", level=2)
            return
        source_layers = self.context.sample_layers()
        if not source_layers:
            self.context.notify("请先选择有效的分割底图", level=2)
            return
        # 画布坐标 → 栅格坐标（工程 CRS 与影像 CRS 不同时必须换算，否则整体错位）
        source_layer = source_layers[0]
        self._set_render_source(source_layer)
        mask_crs = self.context.mask_crs()
        point = transform_point(point, self.context.canvas_crs(), mask_crs)
        col, row = map_to_pixel(point.x(), point.y(), cache.geotransform)
        seed_x, seed_y = int(math.floor(col)), int(math.floor(row))
        if not (0 <= seed_x < cache.width and 0 <= seed_y < cache.height):
            self.context.notify("种子点落在图像之外", level=2)
            return

        from ..adapters.wand_source import (
            pixel_from_map,
            viewport_radius,
        )

        backend = None
        try:
            from ..adapters import wand_cv2

            backend = wand_cv2.backend()
        except Exception:  # pragma: no cover - 没有可选后端
            backend = None
        radius = viewport_radius(self.canvas, cache.geotransform, mask_crs)
        seed_map = (point.x(), point.y())
        image_shape = (cache.height, cache.width)
        params = _copy_params(self.params)
        result = None
        previous_roi = None
        for _ in range(20):
            roi = magic_wand.roi_around_seed((seed_x, seed_y), image_shape, radius)
            if roi == previous_roi or roi[2] <= 0 or roi[3] <= 0:
                break
            previous_roi = roi
            rgb, mapping = self._sample_roi(source_layer, cache.geotransform, mask_crs, roi)
            if self._cancelled:
                return
            # 种子在**渲染图**里的位置：不能假设渲染网格与 ROI 网格 1:1
            local_col, local_row = pixel_from_map(mapping, seed_map[0], seed_map[1])
            result = self._recognize(
                executor, rgb, (int(local_col), int(local_row)), params, backend
            )
            if result is None:
                return
            if result.is_empty():
                break
            _resample_to_mask_grid(result, cache, mapping)
            if not magic_wand.touches_roi_border(result, roi, image_shape):
                break
            radius *= 2
            self.context.notify(f"区域触到 ROI 边界，扩大范围重算（半径 {radius}）", level=1)

        if result is None or result.is_empty():
            if result is not None and result.filtered_by_min_area:
                self.context.notify(
                    f"区域仅 {result.measured_area} 像素，小于最小面积 {result.params.min_area}",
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
        pixels = self._redraw_preview()
        self.context.notify(
            f"预览 {pixels} 像素（"
            + ("合并选取" if self._selection_mode == "merge" else "单次选区")
            + "）；点「确认预览」写入 Mask，Esc 取消",
            level=1,
        )

    def _recognize(self, executor, rgb, seed, params, backend) -> magic_wand.WandResult | None:
        """在工作线程识别，通过 Qt 信号立即唤醒画布事件循环。"""
        loop = QEventLoop()
        events = _RecognitionEvents()
        # 即使 Future 在进入事件循环前完成，也要排队执行 quit。
        events.finished.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
        future = executor.submit(magic_wand.run, rgb, seed, params, backend=backend)
        future.add_done_callback(lambda _: events.finished.emit())
        self._recognition_loop = loop
        try:
            loop.exec()
        finally:
            self._recognition_loop = None
        if self._cancelled or not future.done():
            return None
        return future.result()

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

    def _preview_pixels(self):
        combined = self._combined()
        if combined is None:
            return None
        bbox, mask = combined
        x, y, w, h = bbox
        return bbox, mask & (self.context.mask_cache.mask[y:y + h, x:x + w] == 0)

    def _redraw_preview(self) -> int:
        preview = self._preview_pixels()
        if preview is None:
            self.clear_preview()
            return 0
        bbox, mask = preview
        self.context.show_mask_preview(mask, bbox, self.context.active_label_color())
        pixels = int(np.count_nonzero(mask))
        self.context.notify_preview(pixels)
        return pixels

    def confirm(self) -> int:
        """把预览写进 Mask（一条可撤销命令）；返回写入的像素数。"""
        combined = self._combined()
        if combined is None:
            return 0
        cache = self.context.mask_cache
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
            cache.layer, MaskPatchCommand(cache, patch.bbox, patch.before, patch.after, "魔法棒")
        ):
            return 0
        written = int(mask.sum())
        self.clear_preview()
        self.context.notify(f"魔法棒已写入 {written} 像素（标签 {label_id}）", level=0)
        return written


def _resample_to_mask_grid(result: magic_wand.WandResult, cache, mapping: dict) -> None:
    """按 QGIS 实际渲染范围映射到 Mask 网格，包括非方形像元。"""
    from ..adapters.wand_source import map_from_pixel

    bx, by, bw, bh = result.bbox
    left, top = map_from_pixel(mapping, bx, by)
    right, bottom = map_from_pixel(mapping, bx + bw, by + bh)
    bbox = _snap_bbox_to_pixels(
        cache, (min(left, right), max(left, right), min(top, bottom), max(top, bottom))
    )
    result.bbox = bbox
    x, y, width, height = bbox
    xx = cache.geotransform[0] + (np.arange(x, x + width) + 0.5) * cache.geotransform[1]
    yy = cache.geotransform[3] + (np.arange(y, y + height) + 0.5) * cache.geotransform[5]
    cols = np.floor((xx - mapping["x_min"]) / mapping["x_scale"]).astype(int) - bx
    rows = np.floor((mapping["y_max"] - yy) / mapping["y_scale"]).astype(int) - by
    if np.array_equal(cols, np.arange(bw)) and np.array_equal(rows, np.arange(bh)):
        return
    valid_rows = (0 <= rows) & (rows < bh)
    valid_cols = (0 <= cols) & (cols < bw)
    sampled = result.mask[np.clip(rows, 0, bh - 1)[:, None], np.clip(cols, 0, bw - 1)[None, :]]
    result.mask = np.where(valid_rows[:, None] & valid_cols[None, :], sampled, 0)
    result.pixel_area = int(np.count_nonzero(result.mask))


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
