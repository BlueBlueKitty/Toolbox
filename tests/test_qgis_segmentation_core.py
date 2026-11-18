"""Phase 1 核心层单测：Mask 像素操作、烧录、多边形化、命令栈、工程持久化。

这些测试跑在**项目 .venv** 里（numpy 1.26 + osgeo + cv2），
目的是在完全不依赖 QGIS 的前提下验证核心语义；
其中 cv2 只作为**参考实现**参与等价性比对（QGIS 环境里没有 cv2）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "qgis_plugins"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from toolbox_segmentation.core import (  # noqa: E402
    CommandStack,
    LabelClass,
    LabelStore,
    MaskPatchCommand,
    affected_bbox_from_records,
    bbox_intersects,
    colorize_mask,
    component_mask_at,
    connected_components,
    ensure_closed,
    ensure_mask_shape,
    fill_all_holes,
    fill_small_holes,
    merge_mask_bbox,
    rectangle_to_polygon,
    refresh_record_metadata,
)
from toolbox_segmentation.core import AnnotationRecord  # noqa: E402
from toolbox_segmentation.core.burn import (  # noqa: E402
    PIXEL_GEOTRANSFORM,
    clear_label_in_bbox,
    geometry_envelope_pixel_bbox,
    map_to_pixel,
    pixel_to_map,
    rasterize_wkt_into_mask,
    reburn_wkt,
    rebuild_mask_from_records,
)
from toolbox_segmentation.core.project_io import (  # noqa: E402
    load_autosave,
    pixel_geotransform,
    read_mask_tif,
    read_state_json,
    save_autosave,
    sidecar_paths,
    write_mask_tif,
    write_state_json,
)
from toolbox_segmentation.core.vectorize import (  # noqa: E402
    mask_to_records,
    mask_window_to_records,
    records_to_mask,
)
from toolbox_segmentation.core.wkt import record_to_wkt, simplify_ring, wkt_to_rings  # noqa: E402

try:  # cv2 只用于等价性比对
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


# 沙箱约束：DSH 受限模式下**子进程不能新建目录**，而且只有 DSH 文件工具创建的目录可写
# （`tests/` 这类既有目录对子进程只读）。因此这里不用 pytest 的 tmp_path（它必须新建目录），
# 改用一个预先存在、且对子进程可写的固定目录。
# 运行方式（必须带 --basetemp，否则 pytest 会在系统临时目录里卡住）：
#   .venv\Scripts\python.exe -m pytest tests/test_qgis_segmentation_core.py -q \
#       -p no:cacheprovider --basetemp=spikes/_pytest_tmp
# 真正在 QGIS / 桌面上跑时不存在这些限制。
WORKDIR = ROOT / "spikes" / "_pytest_tmp"


@pytest.fixture()
def workdir() -> Path:
    """返回可写的工作目录（被测代码只往里写文件，不建目录）。"""
    if not WORKDIR.is_dir():
        pytest.skip(f"缺少临时目录 {WORKDIR}（沙箱下子进程无法创建目录）")
    return WORKDIR


def cleanup(*paths: Path) -> None:
    """尽力清理测试产物；删不掉也不让测试失败。"""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def pixel_wkt(x0: float, y0: float, x1: float, y1: float) -> str:
    """像素空间矩形（x=列, y=行）→ WKT（配合 PIXEL_GEOTRANSFORM 使用）。"""
    return (
        f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"
    )


# --------------------------------------------------------------------------- #
# 连通域 / 填孔
# --------------------------------------------------------------------------- #

def _bfs_reference_components(binary: np.ndarray, connectivity: int) -> np.ndarray:
    """暴力 BFS 参考实现，用于校验游程+并查集的结果。"""
    height, width = binary.shape
    labels = np.zeros((height, width), dtype=np.int32)
    if connectivity == 8:
        offsets = [
            (-1, -1), (-1, 0), (-1, 1),
            (0, -1), (0, 1),
            (1, -1), (1, 0), (1, 1),
        ]
    else:
        offsets = [(-1, 0), (1, 0), (0, -1), (0, 1)]
    current = 0
    for row in range(height):
        for col in range(width):
            if not binary[row, col] or labels[row, col] != 0:
                continue
            current += 1
            stack = [(row, col)]
            labels[row, col] = current
            while stack:
                y, x = stack.pop()
                for dy, dx in offsets:
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < height and 0 <= nx < width:
                        if binary[ny, nx] and labels[ny, nx] == 0:
                            labels[ny, nx] = current
                            stack.append((ny, nx))
    return labels


def _same_partition(labels_a: np.ndarray, labels_b: np.ndarray) -> bool:
    """两组连通域编号是否表达同一个划分。"""
    pairs_a, pairs_b = {}, {}
    for value in np.unique(labels_a):
        if value == 0:
            continue
        pairs_a.setdefault(value, set()).add(value)
    for value in np.unique(labels_b):
        if value == 0:
            continue
        pairs_b.setdefault(value, set()).add(value)
    # 用"每个像素的分组是否一一对应"判断：任取一组代表像素
    for value in np.unique(labels_a):
        if value == 0:
            continue
        mask = labels_a == value
        if len(np.unique(labels_b[mask])) != 1:
            return False
    for value in np.unique(labels_b):
        if value == 0:
            continue
        mask = labels_b == value
        if len(np.unique(labels_a[mask])) != 1:
            return False
    return True


@pytest.mark.parametrize("connectivity", [4, 8])
def test_connected_components_matches_bruteforce(connectivity: int) -> None:
    rng = np.random.default_rng(20260101)
    binary = rng.random((24, 31)) > 0.62
    labels, count = connected_components(binary, connectivity=connectivity)
    reference = _bfs_reference_components(binary, connectivity)
    assert count == int(reference.max())
    assert _same_partition(labels, reference)


def test_diagonal_pixels_4_vs_8_connectivity() -> None:
    binary = np.zeros((3, 3), dtype=bool)
    binary[0, 0] = True
    binary[1, 1] = True
    binary[2, 2] = True
    _, count8 = connected_components(binary, connectivity=8)
    _, count4 = connected_components(binary, connectivity=4)
    assert count8 == 1
    assert count4 == 3


def test_fill_all_holes_closes_ring() -> None:
    mask = np.zeros((20, 20), dtype=np.uint16)
    mask[2:18, 2:18] = 5
    mask[6:14, 6:14] = 0  # 内部孔洞
    filled = fill_all_holes(mask)
    assert filled[6:14, 6:14].all()
    # 背景不受影响
    assert filled[0, 0] == 0 and filled[-1, -1] == 0


def test_fill_all_holes_ignores_open_notch() -> None:
    mask = np.zeros((12, 12), dtype=np.uint16)
    mask[2:10, 2:10] = 1
    mask[2:6, 2:4] = 0  # 与边界连通的缺口，不是孔洞
    filled = fill_all_holes(mask)
    assert filled[2:6, 2:4].sum() == 0


def test_fill_small_holes_only_small_ones() -> None:
    mask = np.zeros((40, 40), dtype=np.uint16)
    mask[2:38, 2:38] = 1
    mask[5:9, 5:9] = 0        # 16 像素小孔
    mask[20:30, 20:30] = 0    # 100 像素大孔
    filled = fill_small_holes(mask, max_hole_area=25)
    assert filled[5:9, 5:9].all()
    assert filled[20:30, 20:30].sum() == 0


@pytest.mark.skipif(cv2 is None, reason="需要 cv2 作为参考实现")
def test_fill_holes_matches_cv2_reference() -> None:
    rng = np.random.default_rng(7)
    mask = (rng.random((48, 48)) > 0.45).astype(np.uint8)
    mask[0, :] = 0
    mask[-1, :] = 0
    mask[:, 0] = 0
    mask[:, -1] = 0
    mask[10:30, 10:30] = 1
    mask[16:22, 16:22] = 0  # 明确的小孔
    mask[12:14, 26:28] = 0  # 贴着前景的小孔

    # cv2 参考：从边界 floodFill 反相图，剩余前景即孔洞
    padded = np.pad(mask, 1, mode="constant", constant_values=0)
    inverted = (1 - padded).astype(np.uint8)
    flood_mask = np.zeros((mask.shape[0] + 4, mask.shape[1] + 4), dtype=np.uint8)
    cv2.floodFill(inverted, flood_mask, seedPoint=(0, 0), newVal=0, flags=4)
    holes = inverted[1:-1, 1:-1]
    reference = mask.copy()
    reference[holes > 0] = 1

    assert np.array_equal(fill_all_holes(mask), reference)

    # 填小孔参考：cv2.connectedComponentsWithStats
    binary = mask.astype(np.uint8)
    inverted_full = 1 - binary
    count, labels, stats, _ = cv2.connectedComponentsWithStats(inverted_full, connectivity=8)
    height, width = binary.shape
    reference_small = binary.copy()
    if count > 1:
        left = stats[:, cv2.CC_STAT_LEFT]
        top = stats[:, cv2.CC_STAT_TOP]
        comp_w = stats[:, cv2.CC_STAT_WIDTH]
        comp_h = stats[:, cv2.CC_STAT_HEIGHT]
        area = stats[:, cv2.CC_STAT_AREA]
        touches_border = (
            (left == 0) | (top == 0) | (left + comp_w >= width) | (top + comp_h >= height)
        )
        fill_lut = (area <= 25) & (~touches_border)
        fill_lut[0] = False
        reference_small[fill_lut[labels]] = 1

    assert np.array_equal(fill_small_holes(mask, 25), reference_small)


def test_component_mask_at_isolates_same_value_patch() -> None:
    values = np.zeros((20, 30), dtype=np.uint16)
    values[2:6, 2:6] = 3
    values[10:14, 20:24] = 3  # 同值但不连通
    first = component_mask_at(values, 3, 3, connectivity=8)
    second = component_mask_at(values, 11, 21, connectivity=8)
    assert first.sum() == 16 and second.sum() == 16
    assert not (first & second).any()


def test_ensure_mask_shape_keeps_top_left() -> None:
    mask = np.ones((4, 4), dtype=np.uint16)
    enlarged = ensure_mask_shape(mask, 6, 6)
    assert enlarged.shape == (6, 6)
    assert enlarged[:4, :4].sum() == 16
    assert enlarged[4:, :].sum() == 0
    shrunk = ensure_mask_shape(mask, 2, 2)
    assert shrunk.shape == (2, 2) and shrunk.sum() == 4


# --------------------------------------------------------------------------- #
# 烧录（矢量 → Mask）
# --------------------------------------------------------------------------- #

def test_burn_rectangle_lands_on_expected_pixels() -> None:
    mask = np.zeros((100, 100), dtype=np.uint16)
    patch = rasterize_wkt_into_mask(mask, pixel_wkt(10, 20, 40, 50), 7)
    # 包围盒会向外扩 1 像素（保证边界像素也被覆盖）
    assert patch.bbox == (9, 19, 33, 33)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, patch)
    assert int((mask == 7).sum()) == 900
    assert mask[20:50, 10:40].sum() == 7 * 900
    assert mask[19, 10] == 0 and mask[50, 10] == 0 and mask[20, 9] == 0 and mask[20, 40] == 0


def test_burn_is_overwrite_semantics() -> None:
    mask = np.zeros((20, 20), dtype=np.uint16)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(0, 0, 10, 10), 3))
    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(5, 5, 15, 15), 9))
    assert int((mask == 3).sum()) == 75   # 100 - 25（被覆盖）
    assert int((mask == 9).sum()) == 100


def test_clear_label_only_touches_that_label() -> None:
    mask = np.zeros((20, 40), dtype=np.uint16)
    mask[0:10, 0:10] = 7
    mask[0:10, 10:20] = 9
    patch = clear_label_in_bbox(mask, (0, 0, 20, 20), 7)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, patch)
    assert int((mask == 7).sum()) == 0
    assert int((mask == 9).sum()) == 100


def test_reburn_moves_geometry_and_clears_old_area() -> None:
    mask = np.zeros((100, 100), dtype=np.uint16)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(10, 10, 40, 40), 3))
    assert int((mask == 3).sum()) == 900

    patches = reburn_wkt(mask, pixel_wkt(10, 10, 40, 40), pixel_wkt(60, 60, 90, 90), 3, 3)
    assert len(patches) == 2  # 先清除旧区域，再烧录新几何
    assert int((mask == 3).sum()) == 900
    assert int((mask[60:90, 60:90] == 3).sum()) == 900
    assert int((mask[10:40, 10:40] == 3).sum()) == 0


def test_reburn_with_label_change_and_other_labels_untouched() -> None:
    mask = np.zeros((60, 60), dtype=np.uint16)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(0, 0, 20, 20), 3))
    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(30, 30, 50, 50), 9))
    patches = reburn_wkt(mask, pixel_wkt(0, 0, 20, 20), pixel_wkt(0, 0, 20, 20), 3, 9)
    assert patches
    assert int((mask == 3).sum()) == 0
    assert int((mask == 9).sum()) == 400 + 400


def test_rebuild_mask_from_records() -> None:
    records = [
        AnnotationRecord.from_rings(3, rectangle_to_polygon(1, 1, 11, 11)),
        AnnotationRecord.from_rings(5, rectangle_to_polygon(20, 20, 30, 30)),
    ]
    mask = rebuild_mask_from_records(40, 40, records)
    assert int((mask == 3).sum()) == 100
    assert int((mask == 5).sum()) == 100


def test_geometry_envelope_pixel_bbox_expands() -> None:
    bbox = geometry_envelope_pixel_bbox(pixel_wkt(5, 6, 10, 12), PIXEL_GEOTRANSFORM)
    # 外扩 1 像素：x 4..11、y 5..13 → (4, 5, 8, 9)
    assert bbox == (4, 5, 8, 9)


def test_map_pixel_roundtrip_with_virtual_geotransform() -> None:
    gt = pixel_geotransform(64)  # (0,1,0,64,0,-1)
    assert map_to_pixel(10.0, 54.0, gt) == (10.0, 10.0)
    assert pixel_to_map(10.0, 10.0, gt) == (10.0, 54.0)


def test_burn_with_north_up_geotransform_uses_map_coordinates() -> None:
    gt = pixel_geotransform(50)
    mask = np.zeros((50, 50), dtype=np.uint16)
    # 地图坐标 y=40..45（即 row 5..10），x=3..8
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    wkt = "POLYGON((3 45, 8 45, 8 40, 3 40, 3 45))"
    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, wkt, 4, gt))
    assert int((mask == 4).sum()) == 25
    assert mask[5:10, 3:8].sum() == 4 * 25


# --------------------------------------------------------------------------- #
# 多边形化（Mask → 矢量）
# --------------------------------------------------------------------------- #

def test_mask_window_to_records_roundtrip_area() -> None:
    mask = np.zeros((80, 80), dtype=np.uint16)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(10, 20, 40, 50), 7))
    records = mask_window_to_records(mask, (0, 0, 80, 80), 7)
    assert len(records) == 1
    record = records[0]
    assert record.label_id == 7
    assert record.bbox == [10.0, 20.0, 40.0, 50.0]
    # 面积（shoelace）应约等于像素数
    ring = record.exterior
    area = 0.0
    for index in range(len(ring) - 1):
        x1, y1 = ring[index]
        x2, y2 = ring[index + 1]
        area += x1 * y2 - x2 * y1
    assert abs(area / 2.0) == pytest.approx(900.0, rel=0.02)


def test_mask_window_to_records_preserves_holes() -> None:
    mask = np.zeros((60, 60), dtype=np.uint16)
    mask[10:50, 10:50] = 2
    mask[25:35, 25:35] = 0
    records = mask_window_to_records(mask, (0, 0, 60, 60), 2)
    assert len(records) == 1
    assert len(records[0].holes) == 1


def test_mask_to_records_splits_by_label() -> None:
    mask = np.zeros((40, 40), dtype=np.uint16)
    mask[0:10, 0:10] = 1
    mask[20:30, 20:30] = 2
    records = mask_to_records(mask)
    assert sorted(record.label_id for record in records) == [1, 2]


def test_records_to_mask_roundtrip() -> None:
    mask = np.zeros((50, 50), dtype=np.uint16)
    from toolbox_segmentation.core.burn import _apply_patch_in_place

    _apply_patch_in_place(mask, rasterize_wkt_into_mask(mask, pixel_wkt(5, 5, 25, 25), 6))
    records = mask_window_to_records(mask, (0, 0, 50, 50), 6)
    rebuilt = records_to_mask(records, 50, 50)
    assert int((rebuilt == 6).sum()) == int((mask == 6).sum())


def test_simplify_ring_reduces_collinear_points() -> None:
    ring = [[0, 0], [1, 0], [2, 0], [3, 0], [3, 3], [0, 3], [0, 0]]
    simplified = simplify_ring(ring, tolerance=0.5)
    assert len(simplified) < len(ring)
    assert simplified[0] == [0, 0]


def test_record_to_wkt_and_back() -> None:
    record = AnnotationRecord.from_rings(3, rectangle_to_polygon(2, 3, 12, 13))
    wkt = record_to_wkt(record)
    exterior, holes = wkt_to_rings(wkt)
    assert len(exterior) >= 4
    assert holes == []
    assert min(point[0] for point in exterior) == pytest.approx(2.0)
    assert max(point[1] for point in exterior) == pytest.approx(13.0)


# --------------------------------------------------------------------------- #
# 命令栈
# --------------------------------------------------------------------------- #

def test_mask_patch_command_undo_redo() -> None:
    class Document:
        def __init__(self) -> None:
            self.mask_data = np.zeros((10, 10), dtype=np.uint16)
            self.annotations: list[AnnotationRecord] = []

    document = Document()
    before = document.mask_data[2:5, 2:5].copy()
    after = before.copy()
    after[:] = 9
    stack = CommandStack(document)
    stack.push(MaskPatchCommand((2, 2, 3, 3), before, after))
    assert int((document.mask_data == 9).sum()) == 9

    assert stack.undo() is True
    assert int((document.mask_data == 9).sum()) == 0
    assert stack.redo() is True
    assert int((document.mask_data == 9).sum()) == 9
    assert stack.undo_depth() == 1


def test_command_stack_grows_mask_when_patch_outside() -> None:
    class Document:
        def __init__(self) -> None:
            self.mask_data = np.zeros((4, 4), dtype=np.uint16)
            self.annotations: list[AnnotationRecord] = []

    document = Document()
    patch = np.full((3, 3), 5, dtype=np.uint16)
    stack = CommandStack(document)
    stack.push(MaskPatchCommand((6, 6, 3, 3), None, patch))
    assert document.mask_data.shape == (9, 9)
    assert int((document.mask_data == 5).sum()) == 9


# --------------------------------------------------------------------------- #
# 纯几何辅助
# --------------------------------------------------------------------------- #

def test_geometry_helpers() -> None:
    assert rectangle_to_polygon(10, 10, 0, 0) == [
        [0.0, 0.0],
        [10.0, 0.0],
        [10.0, 10.0],
        [0.0, 10.0],
        [0.0, 0.0],
    ]
    assert ensure_closed([[0, 0], [1, 1]]) == [[0, 0], [1, 1], [0, 0]]

    record = AnnotationRecord.from_rings(1, rectangle_to_polygon(5, 5, 15, 25))
    refresh_record_metadata(record)
    assert affected_bbox_from_records(record) == (5, 5, 11, 21)
    assert bbox_intersects((0, 0, 10, 10), (5, 5, 10, 10)) is True
    assert bbox_intersects((0, 0, 4, 4), (5, 5, 10, 10)) is False


def test_colorize_mask_marks_unknown_values() -> None:
    mask = np.zeros((4, 4), dtype=np.uint16)
    mask[0, 0] = 1
    mask[1, 1] = 7  # 未定义值
    labels = {1: LabelClass(id=1, name="a", color="#ff0000", shortcut="1")}
    rgba = colorize_mask(mask, labels)
    assert tuple(rgba[0, 0]) == (255, 0, 0, 255)
    assert tuple(rgba[1, 1]) == (148, 163, 184, 255)
    assert tuple(rgba[2, 2]) == (0, 0, 0, 0)


def test_merge_mask_bbox_modes() -> None:
    base = np.ones((4, 4), dtype=np.uint8)
    incoming = np.ones((2, 2), dtype=np.uint8)
    merged, bbox = merge_mask_bbox(base, (0, 0, 4, 4), incoming, (1, 1, 2, 2), "add")
    assert bbox == (0, 0, 4, 4) and merged.sum() == 16
    merged, bbox = merge_mask_bbox(base, (0, 0, 4, 4), incoming, (1, 1, 2, 2), "subtract")
    assert merged.sum() == 12
    merged, bbox = merge_mask_bbox(base, (0, 0, 4, 4), incoming, (1, 1, 2, 2), "intersect")
    assert merged.sum() == 4


def test_label_store_next_available_id_and_rename() -> None:
    store = LabelStore()
    assert store.next_available_id() == 2
    store.add_label(LabelClass(id=2, name="水", color="#00ff00", shortcut="2"))
    assert store.next_available_id() == 3
    store.rename_value(2, 9)
    assert store.get(9) is not None and store.get(2) is None
    store.remove_label(9)
    assert store.get(9) is None
    assert store.visible_lookup()[1] is True


# --------------------------------------------------------------------------- #
# 工程持久化
# --------------------------------------------------------------------------- #

def test_mask_tif_roundtrip(workdir: Path) -> None:
    mask = np.zeros((32, 48), dtype=np.uint16)
    mask[5:15, 10:30] = 4
    path = workdir / "core_mask_roundtrip.tif"
    gt = pixel_geotransform(32)
    try:
        write_mask_tif(path, mask, gt, crs_wkt=None)
        loaded, metadata = read_mask_tif(path)
        assert np.array_equal(loaded, mask)
        assert metadata["width"] == 48 and metadata["height"] == 32
        assert metadata["geotransform"] == pytest.approx(gt)
        assert metadata["nodata"] == 0
    finally:
        cleanup(path)


def test_sidecar_paths_layout(workdir: Path) -> None:
    paths = sidecar_paths(str(workdir), "研究区.qgz")
    assert paths["dir"].endswith("研究区_segmentation")
    assert paths["mask"].endswith("mask.tif")
    assert paths["annotations"].endswith("annotations.gpkg")


def test_state_json_and_autosave_roundtrip(workdir: Path) -> None:
    state_path = workdir / "core_state.json"
    autosave_path = workdir / "core_state.autosave"
    mask_snapshot = autosave_path.with_suffix(".mask.tif")
    mask = np.zeros((8, 8), dtype=np.uint16)
    mask[2:4, 2:4] = 3
    try:
        write_state_json(state_path, {"labels": [{"id": 1}], "active_label_id": 1})
        assert read_state_json(state_path)["active_label_id"] == 1

        save_autosave(autosave_path, {"labels": [{"id": 3}]}, mask=mask)
        state, loaded_mask = load_autosave(autosave_path)
        assert state["labels"] == [{"id": 3}]
        assert loaded_mask is not None and np.array_equal(loaded_mask, mask)
        assert read_state_json(workdir / "core_missing.json") == {}
    finally:
        cleanup(state_path, autosave_path, mask_snapshot)


def test_document_state_json_roundtrip() -> None:
    from toolbox_segmentation.core.models import DocumentState

    state = DocumentState(active_label_id=3, magic_panel_settings={"tolerance": 20})
    restored = DocumentState.from_json(state.to_json())
    assert restored.active_label_id == 3
    assert restored.magic_panel_settings["tolerance"] == 20
    assert DocumentState.from_json("not json").active_label_id is None
