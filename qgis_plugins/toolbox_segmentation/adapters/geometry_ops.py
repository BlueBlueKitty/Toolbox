"""几何适配：QgsGeometry ↔ 核心层的环/WKT 表示。

* QGIS 图层里的要素是**地图坐标**（交给 gdal.RasterizeLayer 直接栅格化）；
* 核心层的 ``AnnotationRecord`` 是**像素坐标**（导出用）；
* 两个空间的换算只在本模块发生。
"""

from __future__ import annotations

from typing import Iterable

from qgis.core import QgsGeometry, QgsPointXY, QgsRectangle

from ..core.burn import map_to_pixel, pixel_to_map
from ..core.models import AnnotationRecord
from ..core.wkt import record_to_wkt, rings_to_wkt


def geometry_to_wkt(geometry: QgsGeometry) -> str:
    """QgsGeometry → WKT（空几何返回空串）。"""
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return ""
    return geometry.asWkt()


def rings_to_geometry(exterior: Iterable[Iterable[float]], holes=None) -> QgsGeometry:
    """由环构造 QgsGeometry（坐标原样使用）。"""
    points = [QgsPointXY(float(x), float(y)) for x, y in exterior]
    polygon = [points]
    for hole in holes or []:
        ring = [QgsPointXY(float(x), float(y)) for x, y in hole]
        if len(ring) >= 3:
            polygon.append(ring)
    if not polygon or len(polygon[0]) < 3:
        return QgsGeometry()
    return QgsGeometry.fromPolygonXY(polygon)


def geometry_to_pixel_rings(
    geometry: QgsGeometry,
    geotransform: tuple[float, float, float, float, float, float],
) -> tuple[list[list[float]], list[list[list[float]]]]:
    """QgsGeometry（地图坐标）→ 像素空间环（外环 + 内环）。

    多部件几何只取面积最大的那个面（与核心层 :func:`wkt_to_rings` 的约定一致）。
    """
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return [], []
    candidate = geometry
    if candidate.isMultipart():
        parts = candidate.asGeometryCollection()
        if not parts:
            return [], []
        candidate = max(parts, key=lambda item: item.area())
    polygon = candidate.asPolygon()
    if not polygon:
        return [], []
    exterior = [
        list(map_to_pixel(point.x(), point.y(), geotransform)) for point in polygon[0]
    ]
    holes = [
        [list(map_to_pixel(point.x(), point.y(), geotransform)) for point in ring]
        for ring in polygon[1:]
    ]
    return exterior, holes


def record_to_geometry(
    record: AnnotationRecord,
    geotransform: tuple[float, float, float, float, float, float],
) -> QgsGeometry:
    """AnnotationRecord（像素坐标）→ QgsGeometry（地图坐标）。"""
    exterior = [list(pixel_to_map(x, y, geotransform)) for x, y in record.exterior]
    holes = [
        [list(pixel_to_map(x, y, geotransform)) for x, y in ring] for ring in record.holes
    ]
    return rings_to_geometry(exterior, holes)


def records_to_wkt(records: list[AnnotationRecord]) -> list[str]:
    """一批记录 → WKT 列表（像素空间；用于纯像素测试与导出）。"""
    return [wkt for wkt in (record_to_wkt(record) for record in records) if wkt]


def make_valid(geometry: QgsGeometry) -> QgsGeometry:
    """几何修复：GEOS 的 makeValid，失败时退回原几何。"""
    if geometry is None or geometry.isNull():
        return geometry
    if geometry.isGeosValid():
        return geometry
    try:
        fixed = geometry.makeValid()
    except Exception:  # pragma: no cover - 仅极端几何
        fixed = geometry
    if fixed is None or fixed.isNull() or fixed.isEmpty():
        return geometry
    return fixed


def pixel_bbox_from_geometry(
    geometry: QgsGeometry,
    geotransform: tuple[float, float, float, float, float, float],
    *,
    expand: int = 1,
) -> tuple[int, int, int, int] | None:
    """几何（地图坐标）→ 像素包围盒 (x, y, w, h)。"""
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return None
    rectangle = geometry.boundingBox()
    corners = [
        map_to_pixel(rectangle.xMinimum(), rectangle.yMinimum(), geotransform),
        map_to_pixel(rectangle.xMinimum(), rectangle.yMaximum(), geotransform),
        map_to_pixel(rectangle.xMaximum(), rectangle.yMinimum(), geotransform),
        map_to_pixel(rectangle.xMaximum(), rectangle.yMaximum(), geotransform),
    ]
    cols = [point[0] for point in corners]
    rows = [point[1] for point in corners]
    import math

    x0 = int(math.floor(min(cols))) - int(expand)
    y0 = int(math.floor(min(rows))) - int(expand)
    x1 = int(math.ceil(max(cols))) + int(expand)
    y1 = int(math.ceil(max(rows))) + int(expand)
    width = max(1, x1 - x0 + 1)
    height = max(1, y1 - y0 + 1)
    return x0, y0, width, height


def expand_rectangle(rectangle: QgsRectangle, ratio: float = 0.05) -> QgsRectangle:
    """按比例扩大矩形（用于受影响区域重绘/缓存失效）。"""
    clone = QgsRectangle(rectangle)
    clone.grow(rectangle.width() * ratio + 1e-9)
    return clone
