"""点击查询原始像素、渲染 RGB 与 Mask 类别。"""
import math
from qgis.gui import QgsMapTool
from qgis.core import QgsPointXY
from ..adapters.crs_utils import transform_point
from ..core.burn import map_to_pixel, pixel_to_map
from ..adapters.wand_source import sample_canvas


class PixelInfoTool(QgsMapTool):
    def __init__(self, canvas, context):
        super().__init__(canvas)
        self.canvas, self.context = canvas, context

    def canvasPressEvent(self, event):
        cache = self.context.mask_cache
        point = transform_point(event.mapPoint(), self.context.canvas_crs(), self.context.mask_crs())
        x,y = map_to_pixel(point.x(), point.y(), cache.geotransform)
        x,y = math.floor(x),math.floor(y)
        if not (0 <= x < cache.width and 0 <= y < cache.height):
            return
        rgb = sample_canvas(self.canvas, cache.geotransform, (x,y,1,1), self.context.mask_crs(), self.context.sample_layers())[0,0].tolist()
        raw = []
        for layer in self.context.sample_layers():
            provider = layer.dataProvider()
            center = QgsPointXY(*pixel_to_map(x+.5,y+.5,cache.geotransform))
            center = transform_point(center, cache.layer.crs(), layer.crs())
            raw.append([provider.sample(center, band)[0] for band in range(1, provider.bandCount()+1)])
        value = int(cache.mask[y,x])
        message = f"行 {y} 列 {x} | 渲染 RGB {rgb} | 原值 {raw} | Mask {value} {self.context.label_name(value)} | 坐标 {point.x():.6f}, {point.y():.6f}"
        self.context.notify(message, 1)
        from qgis.PyQt.QtWidgets import QToolTip
        QToolTip.showText(event.globalPosition().toPoint(), message, self.canvas)
