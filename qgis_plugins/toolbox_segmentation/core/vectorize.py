"""Mask → 标注记录（"栅格转矢量"）。导出成果与"从 Mask 刷新矢量"都用它。

实现用 ``gdal.Polygonize``（与桌面版一致），不做轮廓追踪的重复造轮子；
输出统一换算回**像素空间**供导出器/记录使用。
"""

from __future__ import annotations

import numpy as np
from osgeo import gdal, ogr, osr

from .burn import (
    PIXEL_GEOTRANSFORM,
    map_to_pixel,
    memory_vector_driver,
    window_geotransform,
)
from .mask_ops import ensure_mask_shape
from .models import AnnotationRecord
from .wkt import simplify_ring


def _polygonize_binary(
    binary: np.ndarray,
    bbox: tuple[int, int, int, int],
    geotransform: tuple[float, float, float, float, float, float],
    connectivity: int,
) -> list[tuple[list[list[float]], list[list[list[float]]]]]:
    """把二值窗口多边形化，返回若干 (外环, 内环)（像素空间，全局坐标）。"""
    x0, y0, width, height = (int(value) for value in bbox)
    if width <= 0 or height <= 0 or not binary.any():
        return []
    dataset = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_Byte)
    vector = None
    try:
        dataset.SetGeoTransform(window_geotransform(geotransform, x0, y0))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        dataset.SetProjection(srs.ExportToWkt())
        band = dataset.GetRasterBand(1)
        band.WriteArray(binary.astype(np.uint8))
        band.SetNoDataValue(0)

        vector = memory_vector_driver().CreateDataSource("polygonize")
        layer = vector.CreateLayer("polygons", srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn("value", ogr.OFTInteger))
        options = ["8CONNECTED=8"] if int(connectivity) == 8 else []
        gdal.Polygonize(band, band, layer, 0, options, callback=None)

        geometries: list[tuple[list[list[float]], list[list[list[float]]]]] = []
        for feature in layer:
            geometry = feature.GetGeometryRef()
            if geometry is None or geometry.IsEmpty():
                continue
            name = geometry.GetGeometryName()
            parts = (
                [geometry.GetGeometryRef(i) for i in range(geometry.GetGeometryCount())]
                if name == "MULTIPOLYGON"
                else [geometry]
            )
            for part in parts:
                if part is None or part.GetGeometryName() != "POLYGON":
                    continue
                exterior_ring = part.GetGeometryRef(0)
                if exterior_ring is None:
                    continue
                exterior = [
                    list(map_to_pixel(exterior_ring.GetX(i), exterior_ring.GetY(i), geotransform))
                    for i in range(exterior_ring.GetPointCount())
                ]
                holes: list[list[list[float]]] = []
                for ring_index in range(1, part.GetGeometryCount()):
                    ring = part.GetGeometryRef(ring_index)
                    if ring is None:
                        continue
                    holes.append(
                        [
                            list(map_to_pixel(ring.GetX(i), ring.GetY(i), geotransform))
                            for i in range(ring.GetPointCount())
                        ]
                    )
                geometries.append((exterior, holes))
        return geometries
    finally:
        vector = None
        dataset = None


def _records_from_polygons(
    polygons: list[tuple[list[list[float]], list[list[list[float]]]]],
    label_id: int,
    source_tool: str,
    *,
    simplify_tolerance: float = 0.0,
    min_area: int = 1,
) -> list[AnnotationRecord]:
    """把 (外环, 内环) 列表转成标注记录（像素空间）。"""
    records: list[AnnotationRecord] = []
    for exterior, holes in polygons:
        if len(exterior) < 4:
            continue
        if simplify_tolerance > 0:
            exterior = simplify_ring(exterior, simplify_tolerance)
            holes = [simplify_ring(ring, simplify_tolerance) for ring in holes]
        record = AnnotationRecord.from_rings(
            label_id=int(label_id),
            exterior=[[round(x, 3), round(y, 3)] for x, y in exterior],
            holes=[[[round(x, 3), round(y, 3)] for x, y in ring] for ring in holes],
            source_tool=source_tool,
        )
        if min_area > 1 and _pixel_area(record) < int(min_area):
            continue
        records.append(record)
    return records


def binary_window_to_records(
    binary: np.ndarray,
    bbox: tuple[int, int, int, int],
    label_id: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    connectivity: int = 8,
    source_tool: str = "magic_wand",
    simplify_tolerance: float = 0.0,
    min_area: int = 1,
) -> list[AnnotationRecord]:
    """把一个**只有 bbox 大小**的二值窗口转成标注记录（全局像素坐标）。

    与 :func:`mask_window_to_records` 的区别：后者需要整幅 Mask，本函数只要这一小块，
    因此适合魔法棒预览这种"只有局部掩膜"的场景（大图上不必分配整幅数组）。
    """
    x0, y0, width, height = (int(value) for value in bbox)
    window = np.asarray(binary)
    if window.shape != (height, width):
        window = window[:height, :width]
    polygons = _polygonize_binary(
        window.astype(bool), (x0, y0, width, height), geotransform, connectivity
    )
    return _records_from_polygons(
        polygons,
        label_id,
        source_tool,
        simplify_tolerance=simplify_tolerance,
        min_area=min_area,
    )


def mask_window_to_records(
    mask: np.ndarray,
    bbox: tuple[int, int, int, int],
    label_id: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    connectivity: int = 8,
    source_tool: str = "magic_wand",
    simplify_tolerance: float = 0.0,
    min_area: int = 1,
) -> list[AnnotationRecord]:
    """把 Mask 中某个标签值的连通区域转成标注记录（像素空间）。

    ``simplify_tolerance`` > 0 时会简化环（像素化边界通常有大量锯齿顶点）。
    """
    x0, y0, width, height = (int(value) for value in bbox)
    window = mask[y0:y0 + height, x0:x0 + width]
    binary = window == int(label_id)
    polygons = _polygonize_binary(binary, (x0, y0, width, height), geotransform, connectivity)
    return _records_from_polygons(
        polygons,
        label_id,
        source_tool,
        simplify_tolerance=simplify_tolerance,
        min_area=min_area,
    )


def mask_to_records(
    mask: np.ndarray,
    label_ids: list[int] | None = None,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    connectivity: int = 8,
    source_tool: str = "export",
    simplify_tolerance: float = 0.0,
) -> list[AnnotationRecord]:
    """整幅 Mask → 标注记录（默认按 Mask 中出现的所有非零标签逐个多边形化）。

    逐标签处理是刻意的：``gdal.Polygonize`` 对"所有非零像素"只给出一张外轮廓，
    无法区分不同类别（桌面版导出矢量时也是按类别值分别 polygonize）。
    """
    mask = np.asarray(mask)
    label_ids = (
        [int(value) for value in np.unique(mask) if int(value) != 0]
        if label_ids is None
        else [int(value) for value in label_ids if int(value) != 0]
    )
    height, width = mask.shape
    records: list[AnnotationRecord] = []
    for label_id in label_ids:
        if not np.any(mask == label_id):
            continue
        records.extend(
            mask_window_to_records(
                mask,
                (0, 0, width, height),
                label_id,
                geotransform,
                connectivity=connectivity,
                source_tool=source_tool,
                simplify_tolerance=simplify_tolerance,
            )
        )
    return records


def records_to_mask(
    records: list[AnnotationRecord],
    width: int,
    height: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
) -> np.ndarray:
    """标注记录 → Mask（等价于 :func:`core.burn.rebuild_mask_from_records`，此处提供语义化别名）。"""
    from .burn import rebuild_mask_from_records

    return rebuild_mask_from_records(width, height, records, geotransform)


def _pixel_area(record: AnnotationRecord) -> int:
    """用 shoelace 公式估计环的像素面积（用于最小面积过滤）。"""
    total = 0.0
    for ring in [record.exterior, *record.holes]:
        if len(ring) < 3:
            continue
        area = 0.0
        for index in range(len(ring) - 1):
            x1, y1 = ring[index]
            x2, y2 = ring[index + 1]
            area += x1 * y2 - x2 * y1
        total += area / 2.0
    return int(abs(total))


__all__ = [
    "binary_window_to_records",
    "ensure_mask_shape",
    "mask_to_records",
    "mask_window_to_records",
    "records_to_mask",
]
