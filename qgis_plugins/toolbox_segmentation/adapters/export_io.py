"""导入导出适配层：Mask ↔ GeoTIFF、Mask → 矢量、Mask → COCO/YOLO/VOC。

核心计算都在 ``core/``（numpy/osgeo），这里只负责：

* 把像素坐标的标注记录换算到**地图坐标**并写成 QGIS 矢量文件（GeoPackage/Shapefile…）；
* 掩膜 GeoTIFF 的读写（薄封装 ``core.project_io``）；
* 调用 ``core.export`` 写数据集（可选同时复制/导出底图，本阶段只写标注）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

import numpy as np
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QMetaType

from ..core.burn import pixel_to_map
from ..core.export import export_dataset as core_export_dataset
from ..core.models import LabelClass
from ..core.project_io import read_mask_tif, write_mask_tif
from ..core.vectorize import mask_to_records
from .geometry_ops import rings_to_geometry

VECTOR_FILTERS = {
    "GeoPackage (*.gpkg)": ("GPKG", ".gpkg"),
    "ESRI Shapefile (*.shp)": ("ESRI Shapefile", ".shp"),
    "GeoJSON (*.geojson)": ("GeoJSON", ".geojson"),
    "KML (*.kml)": ("KML", ".kml"),
}
MASK_FILTER = "GeoTIFF (*.tif *.tiff)"


def _writer_error_code(result: Any) -> int:
    value = result[0] if isinstance(result, tuple) else result
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(getattr(value, "value", 0))


def _no_error() -> int:
    for name in ("NoError",):
        direct = getattr(QgsVectorFileWriter, name, None)
        if direct is not None:
            try:
                return int(direct)
            except (TypeError, ValueError):
                return int(getattr(direct, "value", 0))
    enum = getattr(QgsVectorFileWriter, "WriterError", None)
    return int(getattr(getattr(enum, "NoError", 0), "value", 0)) if enum is not None else 0


def _driver_for(path: str, driver: str | None = None) -> str:
    if driver:
        return driver
    suffix = Path(path).suffix.lower()
    return {
        ".gpkg": "GPKG",
        ".shp": "ESRI Shapefile",
        ".geojson": "GeoJSON",
        ".json": "GeoJSON",
        ".kml": "KML",
        ".tab": "MapInfo File",
    }.get(suffix, "GPKG")


# --------------------------------------------------------------------------- #
# Mask → 矢量
# --------------------------------------------------------------------------- #
def _ring_area(ring: list[list[float]]) -> float:
    """鞋带公式求环面积（像素单位）。"""
    total = 0.0
    count = len(ring)
    for index in range(count):
        x1, y1 = float(ring[index][0]), float(ring[index][1])
        x2, y2 = float(ring[(index + 1) % count][0]), float(ring[(index + 1) % count][1])
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def record_pixel_area(record) -> float:
    """标注记录的像素面积（外环面积减内环面积）。

    ``AnnotationRecord`` 本身不带面积字段（多边形化后按环计算更准确，
    也与"像素计数"一致：一个 6×6 的方块多边形面积正好是 36）。
    """
    if not record.exterior:
        return 0.0
    area = _ring_area(record.exterior)
    for hole in record.holes or []:
        area -= _ring_area(hole)
    return max(0.0, area)


def records_to_map_geometry(record, geotransform) -> QgsGeometry | None:
    """把像素空间的标注记录换算到地图坐标并构造几何。"""
    exterior = [
        list(pixel_to_map(x, y, geotransform)) for x, y in record.exterior
    ]
    holes = [
        [list(pixel_to_map(x, y, geotransform)) for x, y in ring] for ring in record.holes
    ]
    geometry = rings_to_geometry(exterior, holes)
    return None if geometry.isNull() else geometry


def build_vector_layer(
    records: Iterable[Any],
    labels: Iterable[LabelClass],
    geotransform,
    *,
    crs_authid: str = "EPSG:3857",
    name: str = "分割矢量",
) -> QgsVectorLayer:
    """把标注记录建成内存面图层（字段：``label_id`` / ``label`` / ``pixel_area``）。"""
    layer = QgsVectorLayer(f"Polygon?crs={crs_authid}", name, "memory")
    provider = layer.dataProvider()
    provider.addAttributes(
        [
            QgsField("label_id", QMetaType.Type.Int),
            QgsField("label", QMetaType.Type.QString),
            QgsField("pixel_area", QMetaType.Type.Double),
        ]
    )
    layer.updateFields()
    names = {int(label.id): str(label.name) for label in labels}
    features: list[QgsFeature] = []
    for record in records:
        geometry = records_to_map_geometry(record, geotransform)
        if geometry is None:
            continue
        feature = QgsFeature(layer.fields())
        feature.setGeometry(geometry)
        feature.setAttributes(
            [
                int(record.label_id),
                names.get(int(record.label_id), f"类别 {int(record.label_id)}"),
                float(record_pixel_area(record)),
            ]
        )
        features.append(feature)
    if features:
        provider.addFeatures(features)
    layer.updateExtents()
    return layer


def write_vector_layer(layer: QgsVectorLayer, path: str, driver: str | None = None) -> str:
    """把矢量图层写盘（覆盖同名文件）。"""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = _driver_for(str(destination), driver)
    options.fileEncoding = "UTF-8"
    action = getattr(QgsVectorFileWriter, "CreateOrOverwriteFile", None)
    if action is None:
        enum = getattr(QgsVectorFileWriter, "ActionOnExistingFile", None)
        action = getattr(enum, "CreateOrOverwriteFile", 0) if enum is not None else 0
    options.actionOnExistingFile = action
    writer = getattr(QgsVectorFileWriter, "writeAsVectorFormatV3", None) or getattr(
        QgsVectorFileWriter, "writeAsVectorFormatV2"
    )
    result = writer(
        layer, str(destination), QgsProject.instance().transformContext(), options
    )
    if _writer_error_code(result) != _no_error():
        message = result[1] if isinstance(result, tuple) and len(result) > 1 else "未知错误"
        raise RuntimeError(f"写入矢量失败：{message}")
    return str(destination)


def export_mask_to_vector(
    mask: np.ndarray,
    labels: Iterable[LabelClass],
    geotransform,
    path: str,
    *,
    crs_wkt: str | None = None,
    crs_authid: str = "EPSG:3857",
    simplify_tolerance: float = 0.0,
    connectivity: int = 8,
    driver: str | None = None,
) -> dict[str, Any]:
    """Mask → 矢量文件（逐标签逐连通域多边形化，可选简化容差）。"""
    records = mask_to_records(
        np.asarray(mask),
        None,
        tuple(geotransform),
        connectivity=int(connectivity),
        source_tool="mask_export",
        simplify_tolerance=float(simplify_tolerance),
    )
    layer = build_vector_layer(
        records, labels, geotransform, crs_authid=crs_authid
    )
    if crs_wkt:
        crs = QgsCoordinateReferenceSystem.fromWkt(crs_wkt)
        if crs.isValid():
            layer.setCrs(crs)
    written = write_vector_layer(layer, path, driver)
    return {
        "path": written,
        "features": len(records),
        "layer": layer,
        "simplify_tolerance": float(simplify_tolerance),
    }


# --------------------------------------------------------------------------- #
# Mask ↔ GeoTIFF
# --------------------------------------------------------------------------- #
def export_mask_to_tif(
    mask: np.ndarray, path: str, geotransform, crs_wkt: str | None = None, *, labels=()
) -> str:
    """Mask → GeoTIFF（压缩 + 供 QGIS 直接打开）。"""
    return write_mask_tif(str(path), np.asarray(mask), tuple(geotransform), crs_wkt, compress=True, labels=labels)


def import_mask_from_tif(path: str) -> tuple[np.ndarray, dict[str, Any]]:
    """GeoTIFF → ``(mask, metadata)``。"""
    return read_mask_tif(path)


def mask_import_report(
    imported: np.ndarray, current: np.ndarray | None
) -> dict[str, Any]:
    """比对导入掩膜与当前掩膜的差异（用于提示用户将要发生什么）。"""
    array = np.asarray(imported)
    report: dict[str, Any] = {
        "shape": (int(array.shape[0]), int(array.shape[1])),
        "labels": sorted(int(value) for value in np.unique(array) if int(value) != 0),
        "pixels": int(np.count_nonzero(array)),
        "matches_current": False,
        "changed_pixels": None,
    }
    if current is not None and np.asarray(current).shape == array.shape:
        report["matches_current"] = bool(np.array_equal(current, array))
        report["changed_pixels"] = int(np.count_nonzero(np.asarray(current) != array))
    return report


# --------------------------------------------------------------------------- #
# 数据集导出
# --------------------------------------------------------------------------- #
def export_dataset(
    fmt: str,
    out_dir: str,
    mask: np.ndarray,
    labels: Iterable[LabelClass],
    *,
    image_stem: str = "mask",
    image_name: str | None = None,
    connectivity: int = 8,
    min_area: int = 1,
    include_segmentation: bool = True,
) -> dict[str, Any]:
    """COCO / YOLO / VOC 数据集导出（薄封装 ``core.export``）。"""
    return core_export_dataset(
        fmt,
        out_dir,
        np.asarray(mask),
        list(labels),
        image_stem=image_stem,
        image_name=image_name,
        connectivity=int(connectivity),
        min_area=int(min_area),
        include_segmentation=bool(include_segmentation),
    )
