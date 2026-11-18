"""几何/包围盒纯函数（由桌面版 ``geometry_service.py`` 的纯 numpy 子集迁移）。

本模块**不做**任何栅格化/多边形化（那两件事分别在 ``rasterize.py`` / ``vectorize.py``，
依赖 osgeo），也不依赖 shapely —— 需要 GEOS 能力时由 adapters 层用 ``QgsGeometry`` 承担。
"""

from __future__ import annotations

import numpy as np

from .models import AnnotationRecord, LabelClass, round_image_coord

# 未定义标签值的中性灰（与桌面版一致）
UNKNOWN_COLOR = "#94a3b8"


def rectangle_to_polygon(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
    """矩形（任意对角）→ 闭合的 5 点环。"""
    left, right = sorted((float(x1), float(x2)))
    top, bottom = sorted((float(y1), float(y2)))
    return [
        [left, top],
        [right, top],
        [right, bottom],
        [left, bottom],
        [left, top],
    ]


def ensure_closed(points: list[list[float]]) -> list[list[float]]:
    """保证环闭合（首尾点相同）。"""
    if not points:
        return []
    if points[0] != points[-1]:
        return list(points) + [list(points[0])]
    return list(points)


def ring_bbox(ring: list[list[float]]) -> list[float] | None:
    """由环计算 [xmin, ymin, xmax, ymax]（像素坐标）。"""
    if not ring:
        return None
    xs = [float(point[0]) for point in ring]
    ys = [float(point[1]) for point in ring]
    return [min(xs), min(ys), max(xs), max(ys)]


def refresh_record_metadata(record: AnnotationRecord) -> None:
    """就地重算记录的 bbox 与 updated_at。"""
    bbox = ring_bbox(record.exterior)
    record.bbox = [round_image_coord(value) for value in bbox] if bbox else None
    from .models import utc_now_iso

    record.updated_at = utc_now_iso()


def record_pixel_bbox(record: AnnotationRecord) -> tuple[int, int, int, int] | None:
    """记录 → 整数像素包围盒 (x, y, w, h)。"""
    if record.bbox is None:
        return None
    x0 = int(np.floor(record.bbox[0]))
    y0 = int(np.floor(record.bbox[1]))
    x1 = int(np.ceil(record.bbox[2]))
    y1 = int(np.ceil(record.bbox[3]))
    width = max(1, x1 - x0 + 1)
    height = max(1, y1 - y0 + 1)
    return x0, y0, width, height


def affected_bbox_from_records(*records_or_lists) -> tuple[int, int, int, int] | None:
    """由一条或多条记录（或记录列表）求合并后的 (x, y, w, h) 包围盒。"""
    boxes: list[list[float]] = []
    for item in records_or_lists:
        if item is None:
            continue
        if isinstance(item, AnnotationRecord):
            if item.bbox is not None:
                boxes.append(item.bbox)
            continue
        for record in item:
            if record is not None and record.bbox is not None:
                boxes.append(record.bbox)
    if not boxes:
        return None
    min_x = int(np.floor(min(box[0] for box in boxes)))
    min_y = int(np.floor(min(box[1] for box in boxes)))
    max_x = int(np.ceil(max(box[2] for box in boxes)))
    max_y = int(np.ceil(max(box[3] for box in boxes)))
    return min_x, min_y, max(0, max_x - min_x + 1), max(0, max_y - min_y + 1)


def bbox_intersects(
    bbox_a: list[float] | tuple[float, float, float, float] | None,
    bbox_b: tuple[float, int, int, int] | None,
) -> bool:
    """判断 xyxy 包围盒（a）与 xywh 包围盒（b）是否相交。

    注意：桌面版这个函数就是 xyxy/xywh 混用的不对称语义，这里**统一为 xywh 入参**，
    由 :func:`bbox_xyxy_intersects_xywh` 提供 xyxy 版本，避免踩老坑。
    """
    if bbox_a is None or bbox_b is None:
        return False
    ax0, ay0, aw, ah = bbox_a
    bx0, by0, bw, bh = bbox_b
    return not (
        ax0 + aw <= bx0 or bx0 + bw <= ax0 or ay0 + ah <= by0 or by0 + bh <= ay0
    )


def bbox_xyxy_intersects_xywh(
    bbox_xyxy: list[float] | tuple[float, float, float, float] | None,
    bbox_xywh: tuple[int, int, int, int] | None,
) -> bool:
    """xyxy 与 xywh 两种写法的相交判断（显式命名，避免语义混淆）。"""
    if bbox_xyxy is None or bbox_xywh is None:
        return False
    ax0, ay0, ax1, ay1 = (float(value) for value in bbox_xyxy)
    bx0, by0, bw, bh = bbox_xywh
    bx1 = bx0 + bw
    by1 = by0 + bh
    return not (ax1 < bx0 or bx1 < ax0 or ay1 < by0 or by1 < ay0)


def clip_bbox_to_shape(
    bbox: tuple[int, int, int, int], height: int, width: int
) -> tuple[int, int, int, int] | None:
    """把 (x, y, w, h) 裁剪到图像范围内；完全落在范围外时返回 None。"""
    x, y, w, h = (int(value) for value in bbox)
    if w <= 0 or h <= 0:
        return None
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def colorize_mask(mask: np.ndarray, label_lookup: dict[int, LabelClass]) -> np.ndarray:
    """Mask → RGBA（未知值用中性灰，不可见标签跳过）。"""
    rgba = np.zeros((mask.shape[0], mask.shape[1], 4), dtype=np.uint8)
    for label_id, label in label_lookup.items():
        if int(label_id) == 0:
            continue
        if hasattr(label, "visible") and not label.visible:
            continue
        color = str(label.color).lstrip("#")
        if len(color) != 6:
            continue
        rgb = [int(color[index:index + 2], 16) for index in (0, 2, 4)]
        rgba[mask == int(label_id)] = [rgb[0], rgb[1], rgb[2], 255]
    unknown = (mask != 0) & ~np.isin(mask, list(label_lookup))
    neutral = UNKNOWN_COLOR.lstrip("#")
    rgba[unknown] = [
        int(neutral[0:2], 16),
        int(neutral[2:4], 16),
        int(neutral[4:6], 16),
        255,
    ]
    return rgba


def merge_mask_bbox(
    base_mask: np.ndarray | None,
    base_bbox: tuple[int, int, int, int] | None,
    incoming_mask: np.ndarray,
    incoming_bbox: tuple[int, int, int, int],
    mode: str,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """把两块二值 Mask 按 bbox 对齐后合并（魔法棒"合并预览"用）。"""
    if base_mask is None or base_bbox is None or mode == "replace":
        return incoming_mask.copy(), tuple(incoming_bbox)

    bx, by, bw, bh = (int(value) for value in base_bbox)
    ix, iy, iw, ih = (int(value) for value in incoming_bbox)
    min_x = min(bx, ix)
    min_y = min(by, iy)
    max_x = max(bx + bw, ix + iw)
    max_y = max(by + bh, iy + ih)
    width = max_x - min_x
    height = max_y - min_y

    merged_base = np.zeros((height, width), dtype=np.uint8)
    merged_incoming = np.zeros((height, width), dtype=np.uint8)
    merged_base[by - min_y:by - min_y + bh, bx - min_x:bx - min_x + bw] = (
        base_mask > 0
    ).astype(np.uint8)
    merged_incoming[iy - min_y:iy - min_y + ih, ix - min_x:ix - min_x + iw] = (
        incoming_mask > 0
    ).astype(np.uint8)

    if mode == "add":
        merged = np.maximum(merged_base, merged_incoming)
    elif mode == "subtract":
        merged = merged_base.copy()
        merged[merged_incoming > 0] = 0
    elif mode == "intersect":
        merged = ((merged_base > 0) & (merged_incoming > 0)).astype(np.uint8)
    else:
        merged = merged_incoming

    rows, cols = np.where(merged > 0)
    if rows.size == 0:
        return np.zeros((1, 1), dtype=np.uint8), (0, 0, 0, 0)
    out_x = int(cols.min())
    out_y = int(rows.min())
    out_w = int(cols.max() - out_x + 1)
    out_h = int(rows.max() - out_y + 1)
    cropped = merged[out_y:out_y + out_h, out_x:out_x + out_w].astype(np.uint8)
    return cropped, (min_x + out_x, min_y + out_y, out_w, out_h)
