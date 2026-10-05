"""QGIS-only adapters for loading VRTs and writing extent GeoPackages."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import math
import os
import uuid
from typing import Mapping, Sequence

try:
    from qgis.PyQt.QtCore import QMetaType

    _FIELD_STRING = QMetaType.Type.QString
    _FIELD_DOUBLE = QMetaType.Type.Double
except ImportError:  # defensive fallback for older QGIS development installs
    from qgis.PyQt.QtCore import QVariant

    _FIELD_STRING = QVariant.String
    _FIELD_DOUBLE = QVariant.Double
from qgis.PyQt.QtGui import QColor
from qgis.core import (
    QgsColorRampShader,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterShader,
    QgsRasterLayer,
    QgsSingleBandPseudoColorRenderer,
    QgsVectorFileWriter,
    QgsVectorLayer,
)

from .core import SlcFootprint


WGS84_AUTHID = "EPSG:4326"


def add_raster_layer(vrt_path: str | os.PathLike[str], name: str | None = None) -> QgsRasterLayer:
    """Open a generated VRT through QGIS' GDAL raster provider."""
    path = Path(vrt_path).resolve()
    layer_name = name or path.name
    layer = QgsRasterLayer(str(path), layer_name, "gdal")
    if not layer.isValid():
        message = layer.error().message() if layer.error() else "未知栅格提供者错误"
        raise RuntimeError(f"QGIS 无法加载 VRT: {path}\n{message}")
    QgsProject.instance().addMapLayer(layer)
    return layer


def apply_angle_pseudocolor_renderer(layer: QgsRasterLayer) -> None:
    """Render radians in a classic blue-to-yellow continuous color ramp."""
    if layer is None or not layer.isValid():
        raise ValueError("无法为无效栅格图层设置 angle 渲染器")

    shader_function = QgsColorRampShader(-math.pi, math.pi)
    try:
        shader_function.setColorRampType("INTERPOLATED")
    except (TypeError, ValueError):
        # Keep a defensive fallback for bindings which expose the enum rather
        # than the QString overload.
        interpolated = getattr(QgsColorRampShader, "Interpolated", None)
        if interpolated is not None:
            shader_function.setColorRampType(interpolated)
    shader_function.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(-math.pi, QColor(0, 0, 255), "-π"),
            QgsColorRampShader.ColorRampItem(-math.pi / 2.0, QColor(0, 220, 255), "-π/2"),
            QgsColorRampShader.ColorRampItem(0.0, QColor(0, 200, 80), "0"),
            QgsColorRampShader.ColorRampItem(math.pi / 2.0, QColor(255, 150, 0), "π/2"),
            QgsColorRampShader.ColorRampItem(math.pi, QColor(255, 255, 0), "π"),
        ]
    )
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(shader_function)
    renderer = QgsSingleBandPseudoColorRenderer(layer.dataProvider(), 1, shader)
    layer.setRenderer(renderer)
    layer.triggerRepaint()


def _polygon_geometry(corners: Sequence[tuple[float, float]]) -> QgsGeometry:
    if len(corners) != 4:
        raise ValueError("范围多边形必须有四个角点")
    points = [QgsPointXY(float(lon), float(lat)) for lon, lat in corners]
    points.append(points[0])
    return QgsGeometry.fromPolygonXY([points])


def _corner_sequence(corners: Mapping[str, tuple[float, float]]) -> list[tuple[float, float]]:
    try:
        return [corners[key] for key in ("UL", "UR", "LR", "LL")]
    except KeyError as exc:
        raise ValueError("SLC 角点必须包含 UL、UR、LR、LL") from exc


def _utm_crs_for_points(points: Sequence[tuple[float, float]]) -> QgsCoordinateReferenceSystem:
    center_lon = sum(point[0] for point in points) / len(points)
    center_lat = sum(point[1] for point in points) / len(points)
    zone = max(1, min(60, int((center_lon + 180.0) // 6.0) + 1))
    epsg = 32600 + zone if center_lat >= 0 else 32700 + zone
    return QgsCoordinateReferenceSystem(f"EPSG:{epsg}")


def expand_extent_corners(
    footprint: SlcFootprint,
    margin_m: float,
) -> list[tuple[float, float]]:
    """Expand the footprint's metric bounding rectangle and return WGS84 corners."""
    margin = float(margin_m)
    if margin < 0 or not margin == margin or margin in (float("inf"), float("-inf")):
        raise ValueError("范围扩展距离必须是非负有限数")

    corners = _corner_sequence(footprint.corners)
    geographic = QgsCoordinateReferenceSystem(WGS84_AUTHID)
    metric = _utm_crs_for_points(corners)
    context = QgsProject.instance().transformContext()
    to_metric = QgsCoordinateTransform(geographic, metric, context)
    to_geographic = QgsCoordinateTransform(metric, geographic, context)
    metric_points = [to_metric.transform(QgsPointXY(lon, lat)) for lon, lat in corners]
    min_x = min(point.x() for point in metric_points) - margin
    max_x = max(point.x() for point in metric_points) + margin
    min_y = min(point.y() for point in metric_points) - margin
    max_y = max(point.y() for point in metric_points) + margin
    expanded_metric = [
        QgsPointXY(min_x, max_y),
        QgsPointXY(max_x, max_y),
        QgsPointXY(max_x, min_y),
        QgsPointXY(min_x, min_y),
    ]
    expanded = [to_geographic.transform(point) for point in expanded_metric]
    return [(point.x(), point.y()) for point in expanded]


def _extent_fields() -> list[QgsField]:
    return [
        QgsField("source_par", _FIELD_STRING),
        QgsField("reference_height_m", _FIELD_DOUBLE),
        QgsField("margin_m", _FIELD_DOUBLE),
        QgsField("min_lon", _FIELD_DOUBLE),
        QgsField("min_lat", _FIELD_DOUBLE),
        QgsField("max_lon", _FIELD_DOUBLE),
        QgsField("max_lat", _FIELD_DOUBLE),
        QgsField("created_at", _FIELD_STRING),
    ]


def _create_polygon_layer(
    name: str,
    corners: Sequence[tuple[float, float]],
    footprint: SlcFootprint,
    margin_m: float,
) -> QgsVectorLayer:
    layer = QgsVectorLayer(f"Polygon?crs={WGS84_AUTHID}", name, "memory")
    if not layer.isValid():
        raise RuntimeError(f"无法创建内存图层: {name}")
    provider = layer.dataProvider()
    provider.addAttributes(_extent_fields())
    layer.updateFields()

    min_lon = min(point[0] for point in corners)
    max_lon = max(point[0] for point in corners)
    min_lat = min(point[1] for point in corners)
    max_lat = max(point[1] for point in corners)
    feature = QgsFeature(layer.fields())
    feature.setGeometry(_polygon_geometry(corners))
    feature.setAttributes(
        [
            str(footprint.source_par),
            float(footprint.reference_height_m),
            float(margin_m),
            float(min_lon),
            float(min_lat),
            float(max_lon),
            float(max_lat),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ]
    )
    if not provider.addFeature(feature):
        raise RuntimeError(f"无法向图层写入范围要素: {name}")
    layer.updateExtents()
    return layer


def _enum_as_int(value) -> int:
    """Normalize Python enum wrappers exposed by different Qt/QGIS builds."""
    try:
        return int(value)
    except (TypeError, ValueError):
        raw_value = getattr(value, "value", value)
        try:
            return int(raw_value)
        except (TypeError, ValueError):
            return 0


def _writer_error_name() -> int:
    """Support the enum spelling used by QGIS 4.x builds."""
    direct = getattr(QgsVectorFileWriter, "NoError", None)
    if direct is not None:
        return _enum_as_int(direct)
    enum = getattr(QgsVectorFileWriter, "WriterError", None)
    if enum is not None and hasattr(enum, "NoError"):
        return _enum_as_int(enum.NoError)
    return 0


def _writer_action(name: str, fallback: int = 0) -> int:
    direct = getattr(QgsVectorFileWriter, name, None)
    if direct is not None:
        return direct
    enum = getattr(QgsVectorFileWriter, "ActionOnExistingFile", None)
    return getattr(enum, name, fallback) if enum is not None else fallback


def _write_vector_layer(
    layer: QgsVectorLayer,
    output_path: Path,
    layer_name: str,
    *,
    create_file: bool,
) -> None:
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = layer_name
    options.fileEncoding = "UTF-8"
    options.actionOnExistingFile = _writer_action(
        "CreateOrOverwriteFile" if create_file else "CreateOrOverwriteLayer"
    )
    writer = getattr(QgsVectorFileWriter, "writeAsVectorFormatV3", None)
    if writer is None:
        writer = QgsVectorFileWriter.writeAsVectorFormatV2
    result = writer(
        layer,
        str(output_path),
        QgsProject.instance().transformContext(),
        options,
    )
    error_code = result[0] if isinstance(result, tuple) else result
    if _enum_as_int(error_code) != _writer_error_name():
        message = result[1] if isinstance(result, tuple) and len(result) > 1 else "未知写入错误"
        raise RuntimeError(f"写入 GeoPackage 图层 {layer_name} 失败: {message}")


def _verify_geopackage(path: Path) -> None:
    for layer_name in ("slc_footprint", "dem_download_extent"):
        uri = f"{path}|layername={layer_name}"
        layer = QgsVectorLayer(uri, layer_name, "ogr")
        if not layer.isValid() or layer.featureCount() != 1:
            raise RuntimeError(f"GeoPackage 校验失败，缺少有效图层: {layer_name}")
        if layer.crs().authid() not in (WGS84_AUTHID, "EPSG:4979"):
            raise RuntimeError(f"图层 {layer_name} 的 CRS 不是 WGS84: {layer.crs().authid()}")
        del layer


def write_range_geopackage(
    footprint: SlcFootprint,
    margin_m: float,
    output_path: str | os.PathLike[str],
    *,
    overwrite: bool = False,
) -> tuple[Path, list[tuple[float, float]]]:
    """Write both range polygons to a validated GeoPackage atomically."""
    destination = Path(output_path).resolve()
    if destination.exists() and not overwrite:
        raise FileExistsError(f"范围 GeoPackage 已存在: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = destination.with_name(
        f".{destination.stem}-{os.getpid()}-{uuid.uuid4().hex}.tmp.gpkg"
    )
    actual_corners = _corner_sequence(footprint.corners)
    dem_corners = expand_extent_corners(footprint, margin_m)
    actual_layer = _create_polygon_layer(
        "slc_footprint", actual_corners, footprint, margin_m
    )
    dem_layer = _create_polygon_layer(
        "dem_download_extent", dem_corners, footprint, margin_m
    )
    try:
        _write_vector_layer(actual_layer, temporary_path, "slc_footprint", create_file=True)
        _write_vector_layer(dem_layer, temporary_path, "dem_download_extent", create_file=False)
        _verify_geopackage(temporary_path)
        os.replace(temporary_path, destination)
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
    return destination, dem_corners


def add_range_layers(gpkg_path: str | os.PathLike[str]) -> list[QgsVectorLayer]:
    """Add the two named GeoPackage layers to the current QGIS project."""
    path = Path(gpkg_path).resolve()
    layers: list[QgsVectorLayer] = []
    for layer_name in ("slc_footprint", "dem_download_extent"):
        layer = QgsVectorLayer(f"{path}|layername={layer_name}", layer_name, "ogr")
        if not layer.isValid():
            raise RuntimeError(f"无法加载 GeoPackage 图层: {layer_name}")
        QgsProject.instance().addMapLayer(layer)
        layers.append(layer)
    return layers
