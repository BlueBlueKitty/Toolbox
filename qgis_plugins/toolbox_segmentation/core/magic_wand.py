"""魔法棒区域生长（numpy 实现，替代 OpenCV 的 ``cv2.floodFill``）。

与桌面版语义对齐的要点：

* 容差判定与 cv2 的 ``FLOODFILL_FIXED_RANGE`` 一致 —— 每个像素都与**种子值**比较，
  而不是与邻居比较：候选 = 所有通道 ``|p - seed| <= threshold``；
* ``threshold = tolerance + 1``（tolerance > 0 时），与桌面版 ``_grow_region`` 一致；
* 区域生长 = "候选掩膜里包含种子的那个连通域"，因此可以用
  :func:`core.mask_ops.connected_components`（游程 + 并查集）一次算出，
  不必逐像素 flood fill；
* 比较模式支持 ``rgba``/``rgb``/``r``/``g``/``b``/``h``/``s``/``v``，
  HSV 按 OpenCV 的 8 位标度（H: 0-179、S/V: 0-255）计算。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .mask_ops import connected_components, fill_all_holes, fill_small_holes
from .models import MagicWandParams


@dataclass
class WandResult:
    """一次区域生长的结果（掩膜是**局部**的，配合 bbox 使用）。"""

    seed: tuple[int, int]
    bbox: tuple[int, int, int, int]  # 全局像素 (x, y, w, h)
    mask: np.ndarray  # 局部 uint8，1 = 选中
    pixel_area: int = 0  # 实际选中的像素数（被最小面积过滤时为 0）
    filtered_by_min_area: bool = False
    measured_area: int = 0  # 过滤前测到的原始面积，用于提示用户
    params: MagicWandParams = field(default_factory=MagicWandParams)

    def is_empty(self) -> bool:
        return self.pixel_area <= 0 or self.mask.size == 0


def rgb_to_hsv_opencv(rgb: np.ndarray) -> np.ndarray:
    """RGB(uint8) → HSV(uint8)，标度与 ``cv2.cvtColor(..., COLOR_RGB2HSV)`` 一致。

    H ∈ [0, 180)、S/V ∈ [0, 255]。用浮点中间量再取整，与 OpenCV 的定点实现在
    8 位输入上一致（见 tests/test_qgis_segmentation_core.py 的等价性比对）。
    """
    array = np.asarray(rgb, dtype=np.uint8)
    if array.ndim == 2:
        array = np.repeat(array[..., None], 3, axis=-1)
    rgb_float = array[..., :3].astype(np.float32)
    red, green, blue = rgb_float[..., 0], rgb_float[..., 1], rgb_float[..., 2]
    max_value = np.max(rgb_float, axis=-1)
    min_value = np.min(rgb_float, axis=-1)
    delta = max_value - min_value

    hue = np.zeros_like(max_value)
    nonzero = delta > 0
    with np.errstate(invalid="ignore", divide="ignore"):
        red_is_max = nonzero & (max_value == red)
        green_is_max = nonzero & (max_value == green) & ~red_is_max
        blue_is_max = nonzero & ~red_is_max & ~green_is_max
        hue[red_is_max] = 30.0 * (green[red_is_max] - blue[red_is_max]) / delta[red_is_max]
        hue[green_is_max] = (
            60.0 + 30.0 * (blue[green_is_max] - red[green_is_max]) / delta[green_is_max]
        )
        hue[blue_is_max] = (
            120.0 + 30.0 * (red[blue_is_max] - green[blue_is_max]) / delta[blue_is_max]
        )
    hue = np.mod(np.floor(hue + 0.5), 180.0).astype(np.uint8)

    saturation = np.zeros_like(max_value)
    positive = max_value > 0
    # 与 OpenCV 的 cvRound（四舍五入、.5 远离零）保持一致，避免 ±1 的系统性偏差
    saturation[positive] = np.floor(
        255.0 * delta[positive] / max_value[positive] + 0.5
    ).astype(np.uint8)
    value = np.floor(max_value + 0.5).astype(np.uint8)
    return np.stack([hue, saturation, value], axis=-1)


def prepare_image(image: np.ndarray, params: MagicWandParams) -> np.ndarray:
    """按比较模式把图像准备成用于容差判定的通道数组。"""
    array = np.asarray(image)
    if array.ndim == 2:
        base = array[..., None]
    else:
        base = array
    mode = str(params.similarity_mode or "rgba").lower()
    rgb = (
        base[..., :3]
        if base.shape[-1] >= 3
        else np.repeat(base[..., :1], 3, axis=-1)
    )
    if mode in ("rgb", "rgba"):
        return rgb.astype(np.uint8, copy=False)
    if mode in ("r", "g", "b"):
        index = {"r": 0, "g": 1, "b": 2}[mode]
        return rgb[..., index:index + 1].astype(np.uint8, copy=False)
    if mode in ("h", "s", "v"):
        hsv = rgb_to_hsv_opencv(rgb)
        index = {"h": 0, "s": 1, "v": 2}[mode]
        return hsv[..., index:index + 1]
    return rgb.astype(np.uint8, copy=False)


def candidate_mask(
    prepared: np.ndarray, seed_value: np.ndarray, threshold: int
) -> np.ndarray:
    """候选像素：所有通道与种子值的差都不超过 ``threshold``。

    uint8 输入走快路径（逐通道上下界比较 + 累进与运算，1024×1024 约 4 ms，
    比"整幅 int16 求差"快 4~5 倍）；其它位深回落到通用实现。
    """
    if prepared.dtype == np.uint8:
        seed_int = np.asarray(seed_value, dtype=np.int16).reshape(-1)
        channels = prepared.shape[-1] if prepared.ndim == 3 else 1
        result = None
        for index in range(channels):
            channel = prepared[..., index] if prepared.ndim == 3 else prepared
            low = int(max(0, int(seed_int[index]) - int(threshold)))
            high = int(min(255, int(seed_int[index]) + int(threshold)))
            part = (channel >= low) & (channel <= high)
            result = part if result is None else (result & part)
            if not result.any():
                break
        if result is None:
            return np.zeros(prepared.shape[:2], dtype=bool)
        return result
    if threshold <= 0:
        return np.all(prepared == seed_value, axis=-1)
    difference = np.abs(prepared.astype(np.int32) - np.asarray(seed_value, dtype=np.int32))
    return np.all(difference <= int(threshold), axis=-1)


def _grow_region_numpy(
    prepared: np.ndarray, seed: tuple[int, int], threshold: int, connectivity: int
) -> np.ndarray:
    """候选掩膜 + 游程/并查集连通域（本插件的默认实现，纯 numpy）。"""
    seed_x, seed_y = int(seed[0]), int(seed[1])
    candidates = candidate_mask(prepared, prepared[seed_y, seed_x], threshold)
    if not candidates[seed_y, seed_x]:
        return np.zeros(prepared.shape[:2], dtype=bool)
    labels, _count = connected_components(candidates, int(connectivity or 8))
    target = labels[seed_y, seed_x]
    if target == 0:
        return np.zeros(prepared.shape[:2], dtype=bool)
    return labels == target


def effective_threshold(params: MagicWandParams) -> int:
    """桌面版语义：tolerance > 0 时阈值取 ``tolerance + 1``。"""
    tolerance = int(max(0.0, float(params.tolerance)))
    return tolerance + 1 if tolerance > 0 else 0


def grow_region(
    image: np.ndarray,
    seed: tuple[int, int],
    params: MagicWandParams,
    *,
    backend=None,
) -> np.ndarray:
    """在整幅（或 ROI）图像上做区域生长，返回与图像同尺寸的 bool 掩膜。

    ``backend`` 可传入 ``callable(prepared, seed, threshold, connectivity) -> mask``
    以替换生长实现（适配层用它接入可选的 cv2 快路径）；不传则用纯 numpy 实现。
    """
    prepared = prepare_image(image, params)
    height, width = prepared.shape[:2]
    seed_x, seed_y = int(seed[0]), int(seed[1])
    if not (0 <= seed_x < width and 0 <= seed_y < height):
        return np.zeros((height, width), dtype=bool)
    threshold = effective_threshold(params)
    connectivity = int(params.connectivity or 8)
    if backend is not None:
        return backend(prepared, (seed_x, seed_y), threshold, connectivity)
    return _grow_region_numpy(prepared, (seed_x, seed_y), threshold, connectivity)

def run(
    image: np.ndarray,
    seed: tuple[int, int],
    params: MagicWandParams | None = None,
    roi: tuple[int, int, int, int] | None = None,
    *,
    simplify_bbox: bool = True,
    backend=None,
) -> WandResult:
    """区域生长并裁剪到包围盒；带最小面积过滤与孔洞填补。

    ``roi`` 是全局像素 ``(x, y, w, h)``，用于只在大图的一小块上计算
    （对应桌面版"ROI 从可视范围起步、触边界翻倍"的策略）。
    ``backend`` 见 :func:`grow_region`（适配层用它接入可选的 cv2 快路径）。
    """
    params = params or MagicWandParams()
    array = np.asarray(image)
    seed_x, seed_y = int(seed[0]), int(seed[1])

    if roi is None:
        window = array
        offset_x = offset_y = 0
    else:
        x0, y0, width, height = (int(value) for value in roi)
        height_total, width_total = array.shape[:2]
        x0 = max(0, min(x0, width_total))
        y0 = max(0, min(y0, height_total))
        x1 = max(x0, min(x0 + width, width_total))
        y1 = max(y0, min(y0 + height, height_total))
        if not (x0 <= seed_x < x1 and y0 <= seed_y < y1):
            return WandResult(seed, (0, 0, 0, 0), np.zeros((1, 1), dtype=np.uint8))
        window = array[y0:y1, x0:x1]
        offset_x, offset_y = x0, y0

    region = grow_region(window, (seed_x - offset_x, seed_y - offset_y), params, backend=backend)
    area = int(np.count_nonzero(region))
    if area <= 0:
        return WandResult(seed, (0, 0, 0, 0), np.zeros((1, 1), dtype=np.uint8), params=params)
    if area < int(params.min_area):
        return WandResult(
            seed,
            (0, 0, 0, 0),
            np.zeros((1, 1), dtype=np.uint8),
            pixel_area=0,
            filtered_by_min_area=True,
            measured_area=area,
            params=params,
        )

    # 只找包含前景的行和列，避免为每个选中像素分配坐标。
    rows = np.flatnonzero(region.any(axis=1))
    cols = np.flatnonzero(region.any(axis=0))
    y0, y1 = int(rows[0]), int(rows[-1])
    x0, x1 = int(cols[0]), int(cols[-1])
    local = region[y0:y1 + 1, x0:x1 + 1].astype(np.uint8)
    if params.fill_all_holes:
        local = fill_all_holes(local)
    elif params.fill_small_holes:
        local = fill_small_holes(local, int(params.min_area))
    bbox = (offset_x + x0, offset_y + y0, local.shape[1], local.shape[0])
    pixel_area = area
    if simplify_bbox and (params.fill_all_holes or params.fill_small_holes):
        pixel_area = int(np.count_nonzero(local))
    return WandResult(
        seed=seed,
        bbox=bbox,
        mask=local,
        pixel_area=pixel_area,
        params=params,
    )


def roi_around_seed(
    seed: tuple[int, int],
    image_shape: tuple[int, int],
    radius: int,
) -> tuple[int, int, int, int]:
    """以种子为中心、给定半径（像素）求 ROI，并裁剪到图像范围内。"""
    height, width = int(image_shape[0]), int(image_shape[1])
    radius = max(1, int(radius))
    x0 = max(0, int(seed[0]) - radius)
    y0 = max(0, int(seed[1]) - radius)
    x1 = min(width, int(seed[0]) + radius + 1)
    y1 = min(height, int(seed[1]) + radius + 1)
    return x0, y0, max(0, x1 - x0), max(0, y1 - y0)


def touches_roi_border(
    result: WandResult,
    roi: tuple[int, int, int, int],
    image_shape: tuple[int, int],
) -> bool:
    """结果是否触及仍有图像像素可供扩张的 ROI 边界。"""
    if result.is_empty():
        return False
    roi_x, roi_y, roi_width, roi_height = (int(value) for value in roi)
    x, y, width, height = result.bbox
    image_height, image_width = image_shape
    roi_right = roi_x + roi_width
    roi_bottom = roi_y + roi_height
    return (
        (roi_x > 0 and x <= roi_x)
        or (roi_y > 0 and y <= roi_y)
        or (roi_right < image_width and x + width >= roi_right)
        or (roi_bottom < image_height and y + height >= roi_bottom)
    )
