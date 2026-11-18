"""可选的 cv2 快路径（只在适配层出现，``core/`` 保持零三方依赖）。

QGIS 环境通常**没有** cv2，所以默认走 ``core.magic_wand`` 的纯 numpy 实现；
若环境里恰好装了 opencv（例如桌面版 .venv）且设了 ``TOOLBOX_SEG_USE_CV2=1``，
就用这里的 C 实现，速度与桌面版一致（实测 1024×1024：cv2 约 1.8 ms、numpy 约 8 ms）。

两条路径由 tests/test_qgis_segmentation_magic_wand.py 保证**逐像素一致**。
"""

from __future__ import annotations

import os

import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover - QGIS 里没有 cv2
    cv2 = None

ENV_FLAG = "TOOLBOX_SEG_USE_CV2"


def available() -> bool:
    """cv2 是否存在。"""
    return cv2 is not None


def enabled() -> bool:
    """是否显式启用了 cv2 快路径。"""
    return available() and bool(os.environ.get(ENV_FLAG))


def grow_region_cv2(
    prepared: np.ndarray, seed: tuple[int, int], threshold: int, connectivity: int
) -> np.ndarray:
    """用 ``cv2.floodFill(MASK_ONLY | FIXED_RANGE)`` 复刻桌面版的生长语义。"""
    if cv2 is None:  # pragma: no cover - 调用前应检查
        raise RuntimeError("cv2 不可用")
    work = np.ascontiguousarray(prepared.astype(np.uint8))
    flood = np.zeros((work.shape[0] + 2, work.shape[1] + 2), dtype=np.uint8)
    channels = work.shape[2] if work.ndim == 3 else 1
    diff = threshold if channels == 1 else tuple([threshold] * channels)
    flags = (
        int(connectivity)
        | cv2.FLOODFILL_MASK_ONLY
        | cv2.FLOODFILL_FIXED_RANGE
        | (255 << 8)
    )
    cv2.floodFill(
        work.copy(),
        flood,
        seedPoint=(int(seed[0]), int(seed[1])),
        newVal=0,
        loDiff=diff,
        upDiff=diff,
        flags=flags,
    )
    return flood[1:-1, 1:-1] > 0


def backend():
    """返回当前应使用的生长后端（callable）或 None（表示用 numpy）。"""
    return grow_region_cv2 if enabled() else None
