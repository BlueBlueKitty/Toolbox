"""环/WKT 互转（**像素空间**）。

约定：``AnnotationRecord`` 的环是像素坐标（x=列、y=行，y 向下）。
本模块只做"像素空间环 ↔ WKT 字符串"的转换，不涉及地图坐标；
地图空间 ↔ 像素空间的换算在 ``adapters/coordinate.py``。

WKT 采用 y 向上的常规写法会造成上下翻转，因此这里统一使用
"像素坐标直接当平面坐标"的约定（x 右、y 下），
配合 :data:`core.burn.PIXEL_GEOTRANSFORM` 的仿射变换即可正确栅格化。
"""

from __future__ import annotations

from .models import AnnotationRecord

try:  # osgeo 在项目 .venv 与 QGIS 中都可用
    from osgeo import ogr
except Exception:  # pragma: no cover - 仅在缺少 GDAL 时退化
    ogr = None


def _ring_wkt(ring: list[list[float]], close: bool = True) -> str:
    points = [f"{float(x)} {float(y)}" for x, y in ring]
    if close and points and points[0] != points[-1]:
        points.append(points[0])
    return "(" + ", ".join(points) + ")"


def record_to_wkt(record: AnnotationRecord) -> str:
    """标注记录 → WKT（POLYGON，含内环）。"""
    exterior = list(record.exterior or [])
    if len(exterior) < 3:
        return ""
    parts = [_ring_wkt(exterior)]
    for hole in record.holes or []:
        if len(hole) >= 3:
            parts.append(_ring_wkt(hole))
    return "POLYGON(" + ", ".join(parts) + ")"


def rings_to_wkt(exterior: list[list[float]], holes: list[list[list[float]]] | None = None) -> str:
    """由外环 + 内环直接生成 WKT。"""
    if len(exterior or []) < 3:
        return ""
    parts = [_ring_wkt(exterior)]
    for hole in holes or []:
        if len(hole) >= 3:
            parts.append(_ring_wkt(hole))
    return "POLYGON(" + ", ".join(parts) + ")"


def wkt_to_rings(wkt: str) -> tuple[list[list[float]], list[list[list[float]]]]:
    """WKT → (外环, 内环列表)，坐标原样返回（调用方负责坐标空间）。"""
    if not wkt or ogr is None:
        return [], []
    geometry = ogr.CreateGeometryFromWkt(wkt)
    if geometry is None or geometry.IsEmpty():
        return [], []
    name = geometry.GetGeometryName()
    if name == "MULTIPOLYGON":
        # 取面积最大的那个多边形（其余由调用方按需展开）
        best = None
        best_area = -1.0
        for index in range(geometry.GetGeometryCount()):
            child = geometry.GetGeometryRef(index)
            if child is None:
                continue
            area = child.GetArea()
            if area > best_area:
                best, best_area = child, area
        if best is None:
            return [], []
        geometry = best
    if geometry.GetGeometryName() != "POLYGON":
        return [], []
    exterior_ring = geometry.GetGeometryRef(0)
    if exterior_ring is None:
        return [], []
    exterior = [
        [exterior_ring.GetX(index), exterior_ring.GetY(index)]
        for index in range(exterior_ring.GetPointCount())
    ]
    holes: list[list[list[float]]] = []
    for ring_index in range(1, geometry.GetGeometryCount()):
        ring = geometry.GetGeometryRef(ring_index)
        if ring is None:
            continue
        holes.append(
            [[ring.GetX(index), ring.GetY(index)] for index in range(ring.GetPointCount())]
        )
    return exterior, holes


def simplify_ring(ring: list[list[float]], tolerance: float = 1.0) -> list[list[float]]:
    """按容差简化环（去掉几乎共线的点，减少像素化产生的锯齿顶点）。

    使用 Douglas–Peucker 的迭代实现，不依赖 shapely / GEOS。
    """
    if tolerance <= 0 or len(ring) < 4:
        return list(ring)

    def point_line_distance(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
        dx = bx - ax
        dy = by - ay
        if dx == 0 and dy == 0:
            return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
        t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
        t = max(0.0, min(1.0, t))
        cx = ax + t * dx
        cy = ay + t * dy
        return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5

    keep = [False] * len(ring)
    keep[0] = keep[-1] = True
    stack = [(0, len(ring) - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        max_distance = -1.0
        max_index = start
        ax, ay = ring[start]
        bx, by = ring[end]
        for index in range(start + 1, end):
            distance = point_line_distance(ring[index][0], ring[index][1], ax, ay, bx, by)
            if distance > max_distance:
                max_distance = distance
                max_index = index
        if max_distance > tolerance:
            keep[max_index] = True
            stack.append((start, max_index))
            stack.append((max_index, end))
    simplified = [point for point, flagged in zip(ring, keep) if flagged]
    if len(simplified) < 4:
        return list(ring)
    return simplified
