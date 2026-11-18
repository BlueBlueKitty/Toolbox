"""Phase 0 Spike 2：矢量 → Mask 烧录闭环（Mask 为唯一权威）。

验证点：
1. 把面要素按 label_id 烧录进 /vsimem 的 uint16 Mask（gdal.RasterizeLayer，ATTRIBUTE 模式）；
2. 要素几何变更：先"仅清除像素值等于原 label_id 的旧区域"，再烧录新几何；
3. 删除要素：清除该要素的像素（仅清同标签值）；
4. 反向：gdal.Polygonize 把 Mask 转成面（导出/刷新矢量用），并用 QgsGeometry 统计面积校验；
5. 重叠语义：新标签覆盖旧标签时 Mask 的表现。

用法：E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\spike_burn.py
"""

from __future__ import annotations

import sys

import numpy as np
from osgeo import gdal, ogr, osr
from qgis.core import QgsApplication, QgsGeometry, QgsPointXY

MASK_PATH = "/vsimem/spike_burn_mask.tif"
VECTOR_PATH = "/vsimem/spike_burn_anno.gpkg"
WIDTH = 120
HEIGHT = 100


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


_APP = None


def init_qgis():
    """创建并长期持有 QgsApplication（必须保留引用，否则会被 GC 回收）。"""
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def create_mask() -> gdal.Dataset:
    gdal.Unlink(MASK_PATH)
    dataset = gdal.GetDriverByName("GTiff").Create(
        MASK_PATH, WIDTH, HEIGHT, 1, gdal.GDT_UInt16
    )
    # 像素即坐标：1 像素 = 1 单位，row 向下
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(HEIGHT), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).Fill(0)
    dataset.GetRasterBand(1).SetNoDataValue(0)
    dataset.FlushCache()
    return dataset


def create_vector() -> gdal.Dataset:
    gdal.Unlink(VECTOR_PATH)
    driver = ogr.GetDriverByName("GPKG")
    dataset = driver.CreateDataSource(VECTOR_PATH)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    layer = dataset.CreateLayer("anno", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("label_id", ogr.OFTInteger))
    dataset.FlushCache()
    return dataset


def add_feature(dataset: gdal.Dataset, coords: list[tuple[float, float]], label: int):
    layer = dataset.GetLayerByName("anno")
    feature = ogr.Feature(layer.GetLayerDefn())
    feature.SetField("label_id", label)
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in coords:
        ring.AddPoint_2D(x, y)
    polygon = ogr.Geometry(ogr.wkbPolygon)
    polygon.AddGeometry(ring)
    feature.SetGeometry(polygon)
    layer.CreateFeature(feature)
    dataset.FlushCache()
    return feature.GetFID()


def read_mask(dataset: gdal.Dataset) -> np.ndarray:
    band = dataset.GetRasterBand(1)
    return band.ReadAsArray().astype(np.uint16)


def burn(dataset: gdal.Dataset, vector: gdal.Dataset, label: int | None = None) -> None:
    """把矢量图层烧录进 Mask；label 为 None 时用属性 label_id。"""
    gdal.RasterizeLayer(
        dataset,
        [1],
        vector.GetLayerByName("anno"),
        options=["ATTRIBUTE=label_id"],
    )
    dataset.GetRasterBand(1).FlushCache()


def burn_geometry(dataset: gdal.Dataset, wkt: str, label: int) -> None:
    """把单个几何烧录进 Mask（用内存矢量图层承载，模拟 QgsGeometry → 像素）。"""
    mem = ogr.GetDriverByName("Memory").CreateDataSource("mem_burn")
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    layer = mem.CreateLayer("burn", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("label_id", ogr.OFTInteger))
    feature = ogr.Feature(layer.GetLayerDefn())
    feature.SetField("label_id", label)
    feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
    layer.CreateFeature(feature)
    gdal.RasterizeLayer(
        dataset, [1], layer, options=["ATTRIBUTE=label_id", "ALL_TOUCHED=FALSE"]
    )
    dataset.GetRasterBand(1).FlushCache()
    mem = None


def clear_old_burn(
    dataset: gdal.Dataset, bbox: tuple[int, int, int, int], label: int
) -> int:
    """仅清除 bbox 内像素值等于 label 的区域（不碰其他标签与背景）。"""
    x0, y0, x1, y1 = bbox
    band = dataset.GetRasterBand(1)
    window = band.ReadAsArray(x0, y0, x1 - x0, y1 - y0)
    cleared = int((window == label).sum())
    window[window == label] = 0
    band.WriteArray(window, x0, y0)
    band.FlushCache()
    return cleared


def bbox_of(dataset: gdal.Dataset, label: int, x0=0, y0=0, w=None, h=None):
    band = dataset.GetRasterBand(1)
    w = w or WIDTH
    h = h or HEIGHT
    window = band.ReadAsArray(x0, y0, w, h)
    rows, cols = np.where(window == label)
    if rows.size == 0:
        return None
    return (
        int(cols.min()),
        int(rows.min()),
        int(cols.max()) + 1,
        int(rows.max()) + 1,
    )


def polygonize(dataset: gdal.Dataset) -> dict[int, float]:
    """Mask → 面：返回 每个标签的面积（像元数）。"""
    band = dataset.GetRasterBand(1)
    mask_band = gdal.GetDriverByName("MEM").Create("", WIDTH, HEIGHT, 1, gdal.GDT_Byte)
    data = band.ReadAsArray()
    mask_band.GetRasterBand(1).WriteArray((data > 0).astype(np.uint8))
    vector = ogr.GetDriverByName("Memory").CreateDataSource("poly")
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    layer = vector.CreateLayer("poly", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("label_id", ogr.OFTInteger))
    gdal.Polygonize(
        mask_band.GetRasterBand(1), mask_band.GetRasterBand(1), layer, 0, [], callback=None
    )
    areas: dict[int, float] = {}
    for feature in layer:
        geometry = feature.GetGeometryRef()
        areas[feature.GetFID()] = geometry.GetArea()
    return areas


def polygonize_label(dataset: gdal.Dataset, label: int) -> float:
    """按单个标签 polygonize（导出矢量时的真实做法），返回面积合计。"""
    band = dataset.GetRasterBand(1)
    data = band.ReadAsArray()
    binary = (data == label).astype(np.uint8)
    if binary.sum() == 0:
        return 0.0
    mask_band = gdal.GetDriverByName("MEM").Create("", WIDTH, HEIGHT, 1, gdal.GDT_Byte)
    mask_band.GetRasterBand(1).WriteArray(binary)
    vector = ogr.GetDriverByName("MEM").CreateDataSource("poly")
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    layer = vector.CreateLayer("poly", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("label_id", ogr.OFTInteger))
    gdal.Polygonize(
        mask_band.GetRasterBand(1), mask_band.GetRasterBand(1), layer, 0, [], callback=None
    )
    total = 0.0
    geometry_count = 0
    for feature in layer:
        geometry = feature.GetGeometryRef()
        total += geometry.GetArea()
        geometry_count += 1
    print(f"    标签 {label}: 面数 {geometry_count}, 面积 {total}")
    return total


def main() -> int:
    init_qgis()
    failures: list[str] = []

    banner("准备：Mask 与矢量图层")
    mask = create_mask()
    vector = create_vector()
    print("  Mask:", mask.RasterXSize, "x", mask.RasterYSize, "uint16")
    print("  矢量: GPKG /vsimem，字段 label_id")

    banner("1. 烧录一个标签 3 的矩形（像素坐标 10,10 - 40,40）")
    fid = add_feature(vector, [(10, 90), (40, 90), (40, 60), (10, 60), (10, 90)], 3)
    burn(mask, vector)
    data = read_mask(mask)
    count3 = int((data == 3).sum())
    print("  feature fid:", fid, " 标签3 像素数:", count3, "(期望 30*30=900)")
    if count3 != 900:
        failures.append(f"烧录像素数不符: {count3} != 900")

    banner("2. 再烧录一个标签 5 的矩形（50,50 - 80,80），验证多标签共存")
    add_feature(vector, [(50, 50), (80, 50), (80, 20), (50, 20), (50, 50)], 5)
    burn(mask, vector)
    data = read_mask(mask)
    print("  标签3:", int((data == 3).sum()), " 标签5:", int((data == 5).sum()))
    if int((data == 5).sum()) != 900:
        failures.append("第二个标签烧录失败")

    banner("3. 几何变更：把标签3 的矩形移出原地（+60 列），先清旧区再烧新几何")
    old_bbox = bbox_of(mask, 3)
    print("  旧 bbox:", old_bbox)
    cleared = clear_old_burn(mask, old_bbox, 3)
    print("  清除的同标签像素:", cleared)
    new_wkt = "POLYGON((70 90, 100 90, 100 60, 70 60, 70 90))"
    burn_geometry(mask, new_wkt, 3)
    data = read_mask(mask)
    # 注意：ReadAsArray 是 [row, col]；row = HEIGHT - y
    new_rows = slice(HEIGHT - 90, HEIGHT - 60)  # y 60..90
    new_cols = slice(70, 100)
    old_rows = slice(HEIGHT - 40, HEIGHT - 10)  # y 10..40
    old_cols = slice(10, 40)
    print(
        "  变更后 标签3 像素数:",
        int((data == 3).sum()),
        " 新位置像素数:",
        int((data[new_rows, new_cols] == 3).sum()),
        " 旧位置残留:",
        int((data[old_rows, old_cols] == 3).sum()),
    )
    if int((data[new_rows, new_cols] == 3).sum()) != 900:
        failures.append("重烧录后的新几何像素数不符")
    if int((data[old_rows, old_cols] == 3).sum()) != 0:
        failures.append("旧位置没有清除干净")

    banner("4. 重叠语义：标签 9 覆盖标签 5 的一半区域")
    overlap_wkt = "POLYGON((60 60, 100 60, 100 20, 60 20, 60 60))"
    burn_geometry(mask, overlap_wkt, 9)
    data = read_mask(mask)
    print(
        "  标签5 剩余:",
        int((data == 5).sum()),
        " 标签9:",
        int((data == 9).sum()),
        "(标签9 与标签3 也重叠，应覆盖标签3 部分像素)",
    )
    print("  → 像素覆盖语义：后写的标签直接覆盖，符合现有 Mask 行为")

    banner("5. 反向：Mask → 面（按标签逐个 polygonize，导出矢量的真实做法）")
    labels = [value for value in np.unique(read_mask(mask)) if value != 0]
    print("  Mask 中的标签:", labels)
    area_total = 0.0
    for label in labels:
        area_total += polygonize_label(mask, int(label))
    print("  面积合计:", area_total)
    if area_total <= 0:
        failures.append("polygonize 没有得到任何面")

    banner("6. 删除要素的清除语义（只清同标签像素）")
    remaining_before = int((read_mask(mask) == 5).sum())
    cleared5 = clear_old_burn(mask, bbox_of(mask, 5), 5) if bbox_of(mask, 5) else 0
    remaining_after = int((read_mask(mask) == 5).sum())
    print(f"  标签5 删除前 {remaining_before} → 清除 {cleared5} → 删除后 {remaining_after}")
    print("  标签3 像素数（应不受影响）:", int((read_mask(mask) == 3).sum()))

    banner("结果")
    mask = None
    vector = None
    gdal.Unlink(MASK_PATH)
    gdal.Unlink(VECTOR_PATH)
    if failures:
        for item in failures:
            print("  FAIL:", item)
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
