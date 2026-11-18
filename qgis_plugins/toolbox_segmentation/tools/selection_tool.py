"""Mask 同值连通区域选择、多选和批量改类。"""
import math
import numpy as np
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QColor
from qgis.core import Qgis
from qgis.gui import QgsMapTool, QgsRubberBand
from ..adapters.crs_utils import transform_point
from ..adapters.geometry_ops import rings_to_geometry
from ..adapters.undo import push_mask_patch
from ..core.burn import map_to_pixel, pixel_to_map
from ..core.mask_ops import component_mask_at
from ..core.vectorize import binary_window_to_records


class MaskSelectionTool(QgsMapTool):
    """选择以 Mask 为准，不依赖是否存在矢量标注。"""
    def __init__(self, canvas, context):
        super().__init__(canvas)
        self.canvas, self.context = canvas, context
        self.regions = []
        self.band = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
        self.band.setColor(QColor(255, 255, 0, 35))
        self.band.setStrokeColor(QColor("#ffff00"))
        self.band.setLineStyle(Qt.PenStyle.DashLine)
        self.timer = QTimer()
        self.timer.setInterval(120)
        self.timer.timeout.connect(self._animate)
        self.phase = False

    def _animate(self):
        self.phase = not self.phase
        self.band.setStrokeColor(QColor("#ffff00" if self.phase else "#202020"))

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
            region = component_mask_at(cache.mask, y, x)
            duplicate = next((i for i, r in enumerate(self.regions) if r[y, x]), None)
            if duplicate is None:
                self.regions.append(region)
            else:
                self.regions.pop(duplicate)
        self.redraw()

    def redraw(self):
        self.band.reset(Qgis.GeometryType.Polygon)
        cache = self.context.mask_cache
        for region in self.regions:
            ys, xs = np.where(region)
            if not len(xs):
                continue
            x, y, w, h = int(xs.min()), int(ys.min()), int(xs.max()-xs.min()+1), int(ys.max()-ys.min()+1)
            for record in binary_window_to_records(region[y:y+h, x:x+w], (x,y,w,h), 1, cache.geotransform):
                outer = [list(pixel_to_map(*p, cache.geotransform)) for p in record.exterior]
                holes = [[list(pixel_to_map(*p, cache.geotransform)) for p in ring] for ring in record.holes]
                self.band.addGeometry(rings_to_geometry(outer, holes), cache.layer)
        if self.regions:
            self.timer.start()
        else:
            self.timer.stop()
        self.context.notify(f"选中 {len(self.regions)} 个区域，{sum(int(r.sum()) for r in self.regions)} 像素；Delete 删除，点击标签改类", 1)

    def assign(self, value):
        if not self.regions:
            return False
        selected = np.logical_or.reduce(self.regions)
        ys, xs = np.where(selected)
        x,y,w,h = int(xs.min()),int(ys.min()),int(xs.max()-xs.min()+1),int(ys.max()-ys.min()+1)
        cache = self.context.mask_cache
        before = cache.mask[y:y+h,x:x+w].copy()
        after = before.copy()
        after[selected[y:y+h,x:x+w]] = value
        push_mask_patch(self.context.annotation_layer.layer, cache, (x,y,w,h), before, after, "区域改类" if value else "删除区域")
        self.regions.clear()
        self.redraw()
        return True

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
        self.timer.stop()
        self.band.reset(Qgis.GeometryType.Polygon)
        super().deactivate()
