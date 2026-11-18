"""把矢量几何**烧录**进 Mask（Mask 是唯一权威数据）。

坐标约定（重要）：

* ``AnnotationRecord``、``MaskPatch.bbox``、Mask 数组都是**像素空间**（x=列、y=行，y 向下）；
* 本模块的 WKT 参数是**地图空间**（QGIS 图层里的几何），配合 ``geotransform`` 交给
  ``gdal.RasterizeLayer`` 直接栅格化 —— 因此不需要手工做坐标换算，地理参考与虚拟参考都适用；
* 纯像素空间的测试可以直接用 ``geotransform=(0, 1, 0, 0, 0, 1)``（此时地图坐标 == 像素坐标）。

"重烧录"语义（编辑既有要素时）：在**旧几何范围内、只清除像素值等于该要素原标签**的区域，
再烧录新几何 —— 不会误伤其他标签，也不会擦掉背景之外的其它分类。
"""

from __future__ import annotations

import math

import numpy as np
from osgeo import gdal, ogr, osr

from .models import AnnotationRecord, MaskPatch
from .wkt import record_to_wkt

# 一个"像素即坐标、y 向下"的仿射变换，用于纯像素空间的调用与测试。
PIXEL_GEOTRANSFORM: tuple[float, float, float, float, float, float] = (0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _invert_geotransform(
    geotransform: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """求仿射变换的逆（只支持无旋转的 6 参数情形，旋转栅格不参与分割）。"""
    gt0, gt1, gt2, gt3, gt4, gt5 = (float(value) for value in geotransform)
    if abs(gt2) > 1e-12 or abs(gt4) > 1e-12:
        raise ValueError("暂不支持带旋转的仿射变换")
    if abs(gt1) < 1e-12 or abs(gt5) < 1e-12:
        raise ValueError("仿射变换的像素尺寸不能为 0")
    inv1 = 1.0 / gt1
    inv5 = 1.0 / gt5
    return (-gt0 * inv1, inv1, 0.0, -gt3 * inv5, 0.0, inv5)


def map_to_pixel(
    x: float, y: float, geotransform: tuple[float, float, float, float, float, float]
) -> tuple[float, float]:
    """地图坐标 → 像素坐标（可以是小数，列/行）。"""
    inv = _invert_geotransform(geotransform)
    col = inv[0] + inv[1] * float(x) + inv[2] * float(y)
    row = inv[3] + inv[4] * float(x) + inv[5] * float(y)
    return col, row


def pixel_to_map(
    col: float, row: float, geotransform: tuple[float, float, float, float, float, float]
) -> tuple[float, float]:
    """像素坐标 → 地图坐标。"""
    gt0, gt1, gt2, gt3, gt4, gt5 = (float(value) for value in geotransform)
    x = gt0 + gt1 * float(col) + gt2 * float(row)
    y = gt3 + gt4 * float(col) + gt5 * float(row)
    return x, y


def window_geotransform(
    geotransform: tuple[float, float, float, float, float, float], x0: int, y0: int
) -> tuple[float, float, float, float, float, float]:
    """求某个像素窗口（左上角 x0/y0）对应的仿射变换。"""
    gt0, gt1, gt2, gt3, gt4, gt5 = (float(value) for value in geotransform)
    return (
        gt0 + gt1 * x0 + gt2 * y0,
        gt1,
        gt2,
        gt3 + gt4 * x0 + gt5 * y0,
        gt4,
        gt5,
    )


def geometry_envelope_pixel_bbox(
    wkt: str,
    geotransform: tuple[float, float, float, float, float, float],
    *,
    expand: int = 1,
) -> tuple[int, int, int, int] | None:
    """几何的地图包围盒 → 像素包围盒 (x, y, w, h)（向外扩 ``expand`` 像素）。"""
    geometry = ogr.CreateGeometryFromWkt(wkt)
    if geometry is None or geometry.IsEmpty():
        return None
    min_x, max_x, min_y, max_y = geometry.GetEnvelope()
    corners = [
        map_to_pixel(min_x, min_y, geotransform),
        map_to_pixel(min_x, max_y, geotransform),
        map_to_pixel(max_x, min_y, geotransform),
        map_to_pixel(max_x, max_y, geotransform),
    ]
    cols = [point[0] for point in corners]
    rows = [point[1] for point in corners]
    x0 = int(math.floor(min(cols))) - int(expand)
    y0 = int(math.floor(min(rows))) - int(expand)
    x1 = int(math.ceil(max(cols))) + int(expand)
    y1 = int(math.ceil(max(rows))) + int(expand)
    width = max(0, x1 - x0 + 1)
    height = max(0, y1 - y0 + 1)
    if width <= 0 or height <= 0:
        return None
    return x0, y0, width, height


def _clip_bbox(
    bbox: tuple[int, int, int, int], height: int, width: int
) -> tuple[int, int, int, int] | None:
    x, y, w, h = (int(value) for value in bbox)
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def memory_raster_driver():
    """取 GDAL 内存栅格驱动（``MEM``；老版本 GDAL 里叫 ``MEM`` 也一直可用）。"""
    driver = gdal.GetDriverByName("MEM")
    if driver is None:
        raise RuntimeError("GDAL 缺少 MEM 栅格驱动")
    return driver


def memory_vector_driver():
    """取 OGR 内存矢量驱动。

    GDAL < 3.11 里叫 ``Memory``，3.11 起正式名是 ``MEM``（旧名仍可用但会告警），
    这里按版本自动挑，保证 .venv（旧 GDAL）与 QGIS（3.13）都能跑。
    """
    for name in ("MEM", "Memory"):
        driver = ogr.GetDriverByName(name)
        if driver is not None:
            return driver
    raise RuntimeError("OGR 缺少内存矢量驱动（MEM/Memory）")


def _rasterize_wkt(
    wkt: str,
    label_id: int,
    bbox: tuple[int, int, int, int],
    geotransform: tuple[float, float, float, float, float, float],
    all_touched: bool,
) -> np.ndarray:
    """把一个几何按 ``label_id`` 栅格化到 bbox 大小的 uint16 窗口。"""
    x0, y0, width, height = (int(value) for value in bbox)
    dataset = memory_raster_driver().Create("", width, height, 1, gdal.GDT_UInt16)
    try:
        dataset.SetGeoTransform(window_geotransform(geotransform, x0, y0))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        dataset.SetProjection(srs.ExportToWkt())
        memory = memory_vector_driver().CreateDataSource("burn")
        try:
            layer = memory.CreateLayer("burn", srs, ogr.wkbPolygon)
            layer.CreateField(ogr.FieldDefn("label_id", ogr.OFTInteger))
            geometry = ogr.CreateGeometryFromWkt(wkt)
            if geometry is None or geometry.IsEmpty():
                return np.zeros((height, width), dtype=np.uint16)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField("label_id", int(label_id))
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
            options = ["ATTRIBUTE=label_id"]
            if all_touched:
                options.append("ALL_TOUCHED=TRUE")
            gdal.RasterizeLayer(dataset, [1], layer, options=options)
        finally:
            memory = None
        band = dataset.GetRasterBand(1)
        return band.ReadAsArray().astype(np.uint16)
    finally:
        dataset = None


def rasterize_wkt_window(
    wkt: str,
    label_id: int,
    bbox: tuple[int, int, int, int],
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    all_touched: bool = False,
) -> np.ndarray:
    """把几何栅格化到指定像素窗口，返回该窗口的 uint16 数组（0 = 未覆盖）。"""
    return _rasterize_wkt(wkt, label_id, bbox, geotransform, all_touched)


def union_bbox(
    first: tuple[int, int, int, int] | None, second: tuple[int, int, int, int] | None
) -> tuple[int, int, int, int] | None:
    """两个 (x, y, w, h) 的并集包围盒。"""
    boxes = [box for box in (first, second) if box is not None]
    if not boxes:
        return None
    x0 = min(box[0] for box in boxes)
    y0 = min(box[1] for box in boxes)
    x1 = max(box[0] + box[2] for box in boxes)
    y1 = max(box[1] + box[3] for box in boxes)
    return x0, y0, x1 - x0, y1 - y0


def compute_feature_patches(
    mask: np.ndarray,
    old_wkt: str | None,
    old_label_id: int,
    new_wkt: str | None,
    new_label_id: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    all_touched: bool = False,
) -> list[MaskPatch]:
    """计算"要素从旧状态变到新状态"的 Mask 补丁，**不修改 mask**。

    * ``old_wkt is None`` → 新增要素（只烧录）
    * ``new_wkt is None`` → 删除要素（只清除该标签的旧区域）
    * 两者都有 → 清除旧标签区域 + 烧录新几何，合并成**一个**覆盖并集包围盒的补丁

    只复制并集包围盒这一小块（而不是整幅 Mask），因此大图上也很便宜。
    """
    if old_wkt is None and new_wkt is None:
        return []
    height, width = mask.shape
    bbox_old = (
        geometry_envelope_pixel_bbox(old_wkt, geotransform) if old_wkt else None
    )
    bbox_new = (
        geometry_envelope_pixel_bbox(new_wkt, geotransform) if new_wkt else None
    )
    raw_union = union_bbox(bbox_old, bbox_new)
    if raw_union is None:
        return []
    union = _clip_bbox(raw_union, height, width)
    if union is None:
        return []
    x0, y0, box_width, box_height = union
    before = mask[y0:y0 + box_height, x0:x0 + box_width].copy()
    after = before.copy()

    if bbox_old is not None:
        ox0, oy0, old_width, old_height = bbox_old
        local_x0 = max(ox0 - x0, 0)
        local_y0 = max(oy0 - y0, 0)
        local_x1 = min(ox0 - x0 + old_width, box_width)
        local_y1 = min(oy0 - y0 + old_height, box_height)
        if local_x1 > local_x0 and local_y1 > local_y0:
            region = after[local_y0:local_y1, local_x0:local_x1]
            # 只清除"像素值等于该要素原标签"的地方，不碰其他标签与背景
            region[region == int(old_label_id)] = 0

    if new_wkt:
        burned = _rasterize_wkt(new_wkt, new_label_id, union, geotransform, all_touched)
        overlap = burned > 0
        if overlap.any():
            after[overlap] = burned[overlap]

    if np.array_equal(before, after):
        return []
    return [MaskPatch(union, before, after)]


def rasterize_wkt_into_mask(
    mask: np.ndarray,
    wkt: str,
    label_id: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    all_touched: bool = False,
) -> MaskPatch:
    """把一个地图空间几何烧录进 Mask，返回该次修改的补丁。

    烧录是**覆盖**语义：新标签直接覆盖旧像素（与桌面版"一个像素只有一个标签"一致）。
    """
    height, width = mask.shape
    raw_bbox = geometry_envelope_pixel_bbox(wkt, geotransform)
    if raw_bbox is None:
        return MaskPatch((0, 0, 0, 0), None, None)
    bbox = _clip_bbox(raw_bbox, height, width)
    if bbox is None:
        return MaskPatch((0, 0, 0, 0), None, None)
    x0, y0, box_width, box_height = bbox
    before = mask[y0:y0 + box_height, x0:x0 + box_width].copy()
    burned = _rasterize_wkt(wkt, label_id, bbox, geotransform, all_touched)
    after = before.copy()
    overlap = burned > 0
    if not overlap.any():
        return MaskPatch(bbox, before, before.copy())
    after[overlap] = burned[overlap]
    return MaskPatch(bbox, before, after)


def clear_label_in_bbox(
    mask: np.ndarray, bbox: tuple[int, int, int, int], label_id: int
) -> MaskPatch:
    """清除 bbox 内像素值等于 ``label_id`` 的区域（只动这个标签，不碰别的）。"""
    height, width = mask.shape
    clipped = _clip_bbox(bbox, height, width)
    if clipped is None:
        return MaskPatch((0, 0, 0, 0), None, None)
    x0, y0, box_width, box_height = clipped
    before = mask[y0:y0 + box_height, x0:x0 + box_width].copy()
    after = before.copy()
    target = after == int(label_id)
    if not target.any():
        return MaskPatch(clipped, before, before.copy())
    after[target] = 0
    return MaskPatch(clipped, before, after)


def reburn_wkt(
    mask: np.ndarray,
    old_wkt: str | None,
    new_wkt: str,
    old_label_id: int,
    new_label_id: int,
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
    *,
    all_touched: bool = False,
) -> list[MaskPatch]:
    """要素被编辑/改标签后的"撤销旧烧录 + 重新烧录"，返回需要作为一个批次提交的补丁列表。

    旧区域的清除范围严格限制为"旧几何包围盒内、像素值等于旧标签"的像素，
    因此不会破坏其他标签，也不会破坏手工笔刷在别处画的内容。
    """
    patches: list[MaskPatch] = []
    if old_wkt:
        old_bbox = geometry_envelope_pixel_bbox(old_wkt, geotransform)
        if old_bbox is not None:
            clear_patch = clear_label_in_bbox(mask, old_bbox, old_label_id)
            if not clear_patch.is_empty() and not clear_patch.equal():
                _apply_patch_in_place(mask, clear_patch)
                patches.append(clear_patch)
    burn_patch = rasterize_wkt_into_mask(
        mask, new_wkt, new_label_id, geotransform, all_touched=all_touched
    )
    if not burn_patch.is_empty() and not burn_patch.equal():
        _apply_patch_in_place(mask, burn_patch)
        patches.append(burn_patch)
    return patches


def _apply_patch_in_place(mask: np.ndarray, patch: MaskPatch) -> None:
    """把补丁写进 Mask（内部使用；命令栈负责可撤销性）。"""
    x, y, width, height = (int(value) for value in patch.bbox)
    if width <= 0 or height <= 0:
        return
    if patch.after is None:
        mask[y:y + height, x:x + width] = 0
    else:
        mask[y:y + height, x:x + width] = patch.after


def rebuild_mask_from_records(
    width: int,
    height: int,
    records: list[AnnotationRecord],
    geotransform: tuple[float, float, float, float, float, float] = PIXEL_GEOTRANSFORM,
) -> np.ndarray:
    """由标注记录（像素空间）整幅重建 Mask（"从矢量重建 Mask"动作）。"""
    mask = np.zeros((int(height), int(width)), dtype=np.uint16)
    for record in records:
        if record.label_id <= 0:
            continue
        wkt = record_to_wkt(record)
        if not wkt:
            continue
        patch = rasterize_wkt_into_mask(mask, wkt, record.label_id, geotransform)
        if not patch.is_empty() and patch.after is not None:
            _apply_patch_in_place(mask, patch)
    return mask
