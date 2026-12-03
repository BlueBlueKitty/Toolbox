"""Phase 5：数据集导出（COCO / YOLO / VOC）与掩膜导入导出测试。

导出逻辑全部在 ``core/export.py``（纯 Python + numpy + osgeo），所以能在项目 .venv 里直接测。
"""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import numpy as np
import pytest
from osgeo import gdal

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "qgis_plugins"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from toolbox_segmentation.core.export import (  # noqa: E402
    build_coco,
    build_voc_xml,
    build_yolo_lines,
    coco_category_map,
    export_dataset,
    mask_instances,
    sanitize_name,
    yolo_class_map,
)
from toolbox_segmentation.core.models import LabelClass  # noqa: E402
from toolbox_segmentation.core import project_io  # noqa: E402
from toolbox_segmentation.core.project_io import read_mask_tif, write_mask_tif  # noqa: E402


def test_geotiff_export_cleans_up_when_destination_cannot_be_replaced(tmp_path, monkeypatch):
    destination = tmp_path / "image_mask.tif"
    destination.write_bytes(b"existing export")

    def reject_replace(source, target):
        raise PermissionError("destination is locked")

    monkeypatch.setattr(project_io.os, "replace", reject_replace)
    with pytest.raises(PermissionError, match="destination is locked"):
        write_mask_tif(destination, np.array([[0, 1]], dtype=np.uint16))

    assert list(tmp_path.iterdir()) == [destination]
    assert destination.read_bytes() == b"existing export"


def test_paletted_geotiff_export_when_tiles_flush_during_write(tmp_path):
    mask = np.zeros((512, 512), dtype=np.uint16)
    mask[256:, :] = 1
    destination = tmp_path / "mask.tif"
    cache_size = gdal.GetCacheMax()
    exceptions_enabled = gdal.GetUseExceptions()
    try:
        gdal.SetCacheMax(1)
        gdal.UseExceptions()
        write_mask_tif(destination, mask, labels=labels())
    finally:
        gdal.SetCacheMax(cache_size)
        if not exceptions_enabled:
            gdal.DontUseExceptions()

    dataset = gdal.Open(str(destination))
    band = dataset.GetRasterBand(1)
    assert band.GetColorInterpretation() == gdal.GCI_PaletteIndex
    assert band.GetRasterColorTable().GetColorEntry(1)[:3] == (29, 78, 216)
    assert band.GetNoDataValue() == 0
    np.testing.assert_array_equal(band.ReadAsArray(), mask)


def labels() -> list[LabelClass]:
    return [
        LabelClass(id=1, name="水体", color="#1d4ed8", shortcut="1"),
        LabelClass(id=5, name="道路", color="#dc2626", shortcut="2"),
    ]


def two_blob_mask() -> np.ndarray:
    """两个水体（10×10 与 6×6）+ 一条道路（横条），互不相邻。"""
    mask = np.zeros((40, 50), dtype=np.uint16)
    mask[5:15, 5:15] = 1
    mask[20:26, 30:36] = 1
    mask[32:35, 5:45] = 5
    return mask


def test_instance_splitting() -> None:
    instances = mask_instances(two_blob_mask())
    assert len(instances) == 3, [(i.label_id, i.bbox) for i in instances]
    assert [i.label_id for i in instances] == [1, 1, 5]
    assert instances[0].bbox == (5, 5, 10, 10)
    assert instances[0].pixel_area == 100
    assert instances[1].bbox == (30, 20, 6, 6)
    assert instances[2].bbox == (5, 32, 40, 3)
    assert instances[2].pixel_area == 120


def test_min_area_filters_instances() -> None:
    mask = two_blob_mask()
    kept = mask_instances(mask, min_area=50)
    assert {item.pixel_area for item in kept} == {100, 120}


def test_diagonal_blobs_are_separate_for_4_connectivity() -> None:
    mask = np.zeros((10, 10), dtype=np.uint16)
    mask[2, 2] = 1
    mask[3, 3] = 1
    assert len(mask_instances(mask, connectivity=8)) == 1
    assert len(mask_instances(mask, connectivity=4)) == 2


def test_coco_structure_and_category_ids() -> None:
    instances = mask_instances(two_blob_mask())
    payload = build_coco(instances, labels(), image_name="scene.tif", width=50, height=40)
    assert payload["images"][0]["file_name"] == "scene.tif"
    assert [item["id"] for item in payload["categories"]] == [1, 2]
    assert [item["name"] for item in payload["categories"]] == ["水体", "道路"]
    assert len(payload["annotations"]) == 3
    water = payload["annotations"][0]
    assert water["category_id"] == 1 and water["bbox"] == [5, 5, 10, 10]
    assert water["area"] == 100.0
    assert water["segmentation"], "COCO 应包含多边形分割"
    flat = water["segmentation"][0]
    assert len(flat) >= 8 and len(flat) % 2 == 0
    road = payload["annotations"][2]
    assert road["category_id"] == 2 and road["bbox"] == [5, 32, 40, 3]
    assert coco_category_map(labels()) == {1: 1, 5: 2}


def test_unknown_label_values_are_skipped() -> None:
    mask = two_blob_mask()
    mask[0:3, 0:3] = 99  # 标签表里没有 99
    instances = mask_instances(mask)
    assert any(item.label_id == 99 for item in instances)
    payload = build_coco(instances, labels(), image_name="x.tif", width=50, height=40)
    assert all(item["category_id"] in (1, 2) for item in payload["annotations"])
    assert len(payload["annotations"]) == 3, "未定义类别不应进入标注"


def test_yolo_lines_are_normalized_and_contiguous() -> None:
    instances = mask_instances(two_blob_mask())
    lines = build_yolo_lines(instances, labels(), width=50, height=40)
    assert yolo_class_map(labels()) == {1: 0, 5: 1}
    assert len(lines) == 3
    first = lines[0].split()
    assert first[0] == "0"
    values = [float(value) for value in first[1:]]
    assert all(0.0 <= value <= 1.0 for value in values)
    assert len(values) >= 6 and len(values) % 2 == 0
    assert min(values[::2]) == 5 / 50.0
    assert max(values[::2]) == 15 / 50.0
    assert min(values[1::2]) == 5 / 40.0
    assert max(values[1::2]) == 15 / 40.0
    assert lines[2].split()[0] == "1"


def test_voc_xml_parses_with_expected_boxes() -> None:
    instances = mask_instances(two_blob_mask())
    xml = build_voc_xml(
        instances, labels(), image_name="scene.tif", width=50, height=40
    )
    root = ElementTree.fromstring(xml)
    assert root.findtext("filename") == "scene.tif"
    assert root.findtext("size/width") == "50"
    objects = root.findall("object")
    assert [item.findtext("name") for item in objects] == ["水体", "水体", "道路"]
    first = objects[0].find("bndbox")
    assert (first.findtext("xmin"), first.findtext("ymin")) == ("6", "6")
    assert (first.findtext("xmax"), first.findtext("ymax")) == ("15", "15")


def test_export_dataset_writes_files() -> None:
    workdir = ROOT / "spikes" / "_pytest_tmp"
    workdir.mkdir(parents=True, exist_ok=True)
    mask = two_blob_mask()

    coco_dir = workdir / "export_coco"
    result = export_dataset("coco", coco_dir, mask, labels(), image_stem="scene")
    assert result["instances"] == 3
    payload = json.loads(Path(result["files"]["annotations"]).read_text(encoding="utf-8"))
    assert len(payload["annotations"]) == 3

    yolo_dir = workdir / "export_yolo"
    result = export_dataset("yolo", yolo_dir, mask, labels(), image_stem="scene")
    label_file = Path(result["files"]["labels"])
    assert label_file.read_text(encoding="utf-8").count("\n") == 3
    assert Path(result["files"]["classes"]).read_text(encoding="utf-8").split() == ["水体", "道路"]

    voc_dir = workdir / "export_voc"
    result = export_dataset("voc", voc_dir, mask, labels(), image_stem="scene")
    assert Path(result["files"]["annotation"]).is_file()

    try:
        export_dataset("cityscapes", workdir, mask, labels())
    except ValueError as exc:
        assert "不支持的数据集格式" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("未知格式应当报错")


def test_sanitize_name() -> None:
    # 中文类别名会被保留（isalnum 为真），只替换空格等分隔符
    assert sanitize_name("水体 1") == "水体_1"
    assert sanitize_name("water-body") == "water-body"
    assert sanitize_name("!!!") == "class"
    assert sanitize_name("") == "class"


def test_mask_tif_roundtrip_for_import_export() -> None:
    """导出掩膜 → 再导入，必须逐像素一致（Phase 5 的导入/导出基础）。"""
    workdir = ROOT / "spikes" / "_pytest_tmp"
    workdir.mkdir(parents=True, exist_ok=True)
    mask = two_blob_mask()
    path = write_mask_tif(
        workdir / "phase5_mask.tif", mask, (100.0, 0.5, 0.0, 200.0, 0.0, -0.5), None
    )
    restored, metadata = read_mask_tif(path)
    assert np.array_equal(restored, mask)
    assert metadata["geotransform"][:2] == (100.0, 0.5)


def test_coco_hole_rle_decodes_exactly():
    mask = np.zeros((12, 15), dtype=np.uint16)
    mask[1:11, 2:13] = 1
    mask[4:8, 5:10] = 0
    payload = build_coco(mask_instances(mask), labels(), image_name="hole.tif", width=15, height=12)
    rle = payload["annotations"][0]["segmentation"]
    decoded = []
    value = 0
    for count in rle["counts"]:
        decoded.extend([value] * count)
        value = 1 - value
    assert np.array_equal(np.array(decoded).reshape(mask.shape, order="F"), mask > 0)


def test_mask_alignment_and_palette(tmp_path):
    from toolbox_segmentation.core.mask_io import read_aligned_mask, write_palette_mask
    from osgeo import osr, gdal
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(3857)
    mask = np.zeros((4,4), dtype=np.uint16)
    mask[1:3,1:3] = 5
    source = tmp_path / "mask.tif"
    mask_labels = [LabelClass(5, "水体", "#1d4ed8"), LabelClass(512, "备用", "#22aa44")]
    write_mask_tif(source, mask, (0, 1, 0, 4, 0, -1), crs.ExportToWkt(), labels=mask_labels)
    raster = gdal.Open(str(source))
    band = raster.GetRasterBand(1)
    assert band.GetColorInterpretation() == gdal.GCI_PaletteIndex
    assert band.GetColorTable().GetColorEntry(5)[:3] == (29, 78, 216)
    assert band.GetColorTable().GetColorEntry(512)[:3] == (34, 170, 68)
    assert np.array_equal(raster.ReadAsArray(), mask)
    band = raster = None
    aligned = read_aligned_mask(source,4,4,(1,1,0,4,0,-1),crs.ExportToWkt())
    assert np.all(aligned[1:3,0:2] == 5) and np.count_nonzero(aligned) == 4
    for suffix in ("png", "bmp"):
        destination = tmp_path / f"palette.{suffix}"
        write_palette_mask(destination, mask, mask_labels)
        dataset = gdal.Open(str(destination))
        assert dataset.RasterCount == 1
        assert dataset.GetRasterBand(1).GetColorTable().GetColorEntry(1)[:3] == (29, 78, 216)
        assert np.count_nonzero(dataset.ReadAsArray()) == 4
        assert Path(str(destination) + ".labels.json").is_file()
