"""Mask 像素级操作：连通域、填孔、区域选择。

这些函数替代桌面版里的三处 OpenCV 用法（QGIS 环境没有 cv2）：

============================  ==========================================
桌面版 (cv2)                   本模块
============================  ==========================================
``cv2.floodFill``（填全孔）      :func:`fill_all_holes`（边界连通域取反）
``cv2.connectedComponentsWithStats``（填小孔/组件选择）
                                :func:`connected_components`（游程 + 并查集）
``cv2.floodFill``（魔法棒区域生长）由 ``magic_wand.py`` 使用本模块的连通域实现
============================  ==========================================

实现要点：按行做**游程（run）**编码，再用**并查集**把相邻行的游程连起来，
绝大部分工作在 numpy 向量层完成，Python 只循环"游程数量"级别，避免逐像素循环。
"""

from __future__ import annotations

import numpy as np


def ensure_mask_shape(
    mask: np.ndarray | None, height: int, width: int, dtype=np.uint16
) -> np.ndarray:
    """把 Mask 调整到 (height, width)；已有内容按左上角对齐保留。"""
    if mask is None:
        return np.zeros((int(height), int(width)), dtype=dtype)
    if mask.shape == (int(height), int(width)):
        return mask
    updated = np.zeros((int(height), int(width)), dtype=mask.dtype)
    min_h = min(int(height), mask.shape[0])
    min_w = min(int(width), mask.shape[1])
    updated[:min_h, :min_w] = mask[:min_h, :min_w]
    return updated


def _row_runs(row: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """求一行里连续 True 的游程，返回 (起点数组, 终点数组[开区间])。"""
    if not row.any():
        empty = np.empty(0, dtype=np.int64)
        return empty, empty
    padded = np.zeros(row.size + 2, dtype=np.int8)
    padded[1:-1] = row.view(np.int8)
    diff = np.diff(padded)
    starts = np.flatnonzero(diff == 1)
    ends = np.flatnonzero(diff == -1)
    return starts, ends


def connected_components(
    binary: np.ndarray, connectivity: int = 8
) -> tuple[np.ndarray, int]:
    """二值图的连通域标记。

    返回 ``(labels, count)``，``labels`` 为 int32 数组，背景为 0，连通域编号从 1 开始。
    ``connectivity`` ∈ {4, 8}，与 OpenCV 的 `connectedComponents` 语义一致。
    """
    binary = np.asarray(binary, dtype=bool)
    height, width = binary.shape
    labels = np.zeros((height, width), dtype=np.int32)
    if height == 0 or width == 0 or not binary.any():
        return labels, 0

    parent: list[int] = [0]  # 0 号占位（背景）
    runs: list[tuple[int, int, int, int]] = []  # (row, start, end, run_id)

    def find(node: int) -> int:
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:  # 路径压缩
            parent[node], node = root, parent[node]
        return root

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left == root_right:
            return
        if root_left < root_right:
            parent[root_right] = root_left
        else:
            parent[root_left] = root_right

    previous: tuple[np.ndarray, np.ndarray, list[int]] | None = None
    next_id = 1
    for row_index in range(height):
        starts, ends = _row_runs(binary[row_index])
        if starts.size == 0:
            previous = None
            continue
        run_ids: list[int] = []
        for start, end in zip(starts.tolist(), ends.tolist()):
            run_ids.append(next_id)
            runs.append((row_index, start, end, next_id))
            parent.append(next_id)
            next_id += 1

        if previous is not None:
            prev_starts, prev_ends, prev_ids = previous
            cursor = 0
            for index, start in enumerate(starts.tolist()):
                end = int(ends[index])
                # 4 连通：区间必须真正重叠（prev_end > start）
                # 8 连通：允许对角接触（prev_end == start 也算连通）
                if connectivity == 8:
                    while cursor < len(prev_starts) and prev_ends[cursor] < start:
                        cursor += 1
                    limit = end + 1  # ps <= e  ⇔  ps < e + 1
                else:
                    while cursor < len(prev_starts) and prev_ends[cursor] <= start:
                        cursor += 1
                    limit = end  # ps < e
                probe = cursor
                while probe < len(prev_starts) and prev_starts[probe] < limit:
                    union(run_ids[index], prev_ids[probe])
                    probe += 1
        previous = (starts, ends, run_ids)

    root_to_label: dict[int, int] = {}
    for row_index, start, end, run_id in runs:
        root = find(run_id)
        label = root_to_label.get(root)
        if label is None:
            label = len(root_to_label) + 1
            root_to_label[root] = label
        labels[row_index, start:end] = label
    return labels, len(root_to_label)


def component_sizes(labels: np.ndarray, count: int) -> np.ndarray:
    """统计每个连通域的像素数（下标 0 为背景，恒为 0）。"""
    sizes = np.zeros(count + 1, dtype=np.int64)
    if count:
        sizes += np.bincount(labels.ravel(), minlength=count + 1)[: count + 1]
    sizes[0] = 0
    return sizes


def component_mask_at(
    values: np.ndarray, row: int, col: int, connectivity: int = 8
) -> np.ndarray:
    """返回"点击处所在的同值连通区域"的二值掩膜（浏览模式的区域选择）。

    与桌面版行为一致：判断依据是 **像素值相同**（而不是"非零"），
    所以同一个标签的多个不连通斑块会被区分开。
    """
    values = np.asarray(values)
    height, width = values.shape
    if not (0 <= int(row) < height and 0 <= int(col) < width):
        return np.zeros(values.shape, dtype=bool)
    target_value = values[int(row), int(col)]
    binary = values == target_value
    labels, _ = connected_components(binary, connectivity)
    target_label = labels[int(row), int(col)]
    if target_label == 0:
        return np.zeros(values.shape, dtype=bool)
    return labels == target_label


def component_window_at(
    values: np.ndarray, row: int, col: int
) -> tuple[int, int, np.ndarray]:
    """返回有效种子所在的 8 连通区及其紧凑窗口，坐标顺序为列、行。"""
    height, width = values.shape
    left, top, right, bottom = col, row, col + 1, row + 1
    padding = 128
    while True:
        region = component_mask_at(values[top:bottom, left:right], row - top, col - left)
        expand_left = left > 0 and region[:, 0].any()
        expand_top = top > 0 and region[0].any()
        expand_right = right < width and region[:, -1].any()
        expand_bottom = bottom < height and region[-1].any()
        if not (expand_left or expand_top or expand_right or expand_bottom):
            rows = np.flatnonzero(region.any(axis=1))
            cols = np.flatnonzero(region.any(axis=0))
            x, y = int(cols[0]), int(rows[0])
            return left + x, top + y, region[y:rows[-1] + 1, x:cols[-1] + 1].copy()
        # 只有连通区触及窗口边缘的一侧才需要继续搜索。
        left = max(0, left - padding) if expand_left else left
        top = max(0, top - padding) if expand_top else top
        right = min(width, right + padding) if expand_right else right
        bottom = min(height, bottom + padding) if expand_bottom else bottom
        padding *= 4


def fill_all_holes(mask: np.ndarray) -> np.ndarray:
    """填掉所有被前景完全包围的孔洞（替代 ``cv2.floodFill`` 的边界扩散写法）。

    做法：对反相图做 4 连通标记，凡是**接触图像边界**的连通域都属于"外部背景"，
    剩下的反相像素就是孔洞。
    """
    binary = (np.asarray(mask) > 0).astype(np.uint8)
    if binary.size == 0 or not binary.any():
        return binary
    inverted = (binary == 0).astype(np.uint8)
    labels, count = connected_components(inverted, connectivity=4)
    if count == 0:
        return binary
    border_labels = set(np.unique(labels[0, :]).tolist())
    border_labels.update(np.unique(labels[-1, :]).tolist())
    border_labels.update(np.unique(labels[:, 0]).tolist())
    border_labels.update(np.unique(labels[:, -1]).tolist())
    border_labels.discard(0)
    holes = (inverted > 0) & ~np.isin(labels, list(border_labels))
    if not holes.any():
        return binary
    filled = binary.copy()
    filled[holes] = 1
    return filled


def fill_small_holes(mask: np.ndarray, max_hole_area: int) -> np.ndarray:
    """填掉面积不超过 ``max_hole_area`` 且不接触边界的孔洞。

    与桌面版 ``GeometryService.fill_small_holes`` 语义一致（8 连通、排除边界接触的连通域）。
    """
    binary = (np.asarray(mask) > 0).astype(np.uint8)
    if max_hole_area <= 0 or binary.size == 0 or not binary.any():
        return binary
    inverted = (binary == 0).astype(np.uint8)
    labels, count = connected_components(inverted, connectivity=8)
    if count == 0:
        return binary
    sizes = component_sizes(labels, count)
    height, width = binary.shape
    border_labels = set(np.unique(labels[0, :]).tolist())
    border_labels.update(np.unique(labels[-1, :]).tolist())
    border_labels.update(np.unique(labels[:, 0]).tolist())
    border_labels.update(np.unique(labels[:, -1]).tolist())
    border_labels.discard(0)
    # 需要填补的连通域：面积足够小、且不接触边界
    fill_lut = np.zeros(count + 1, dtype=bool)
    fill_lut[1:] = sizes[1:] <= int(max_hole_area)
    if border_labels:
        fill_lut[list(border_labels)] = False
    fill_lut[0] = False
    del height, width
    holes = fill_lut[labels]
    if not holes.any():
        return binary
    filled = binary.copy()
    filled[holes] = 1
    return filled
