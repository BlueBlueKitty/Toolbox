"""Clip local global vector products to WGS84 rectangular extents."""
from dataclasses import dataclass
from pathlib import Path
from osgeo import gdal, ogr, osr
from .sources import validate_bounds


@dataclass(frozen=True)
class VectorSource:
    key: str
    title: str
    path: str
    layer: str = ''


VECTOR_SOURCES = [
    VectorSource('grit', 'GRIT 河网', 'D:/Global_Data/GRIT/GRITv1.0_segments_GLOBAL_EPSG4326.gpkg', 'lines'),
    VectorSource('gshhs', 'GSHHS 海岸线', 'D:/Global_Data/coastline/GSHHS/GSHHS_f_L1.shp'),
    VectorSource('tandem_coast', 'TanDEM-X 海岸线', 'D:/Global_Data/coastline/TanDEM-X Coastline/TanDEM-X_hires_coastline_global_2010-2015_V1.shp'),
    VectorSource('gdw', 'GDW 大坝', 'D:/Global_Data/GDW/GDW_barriers_v1_0.shp'),
]


def clip_vector(source, path, output, bounds, cancel=lambda: False, progress=lambda *args: None):
    validate_bounds(bounds)
    if not Path(path).is_file():
        raise ValueError(f'矢量数据文件不存在: {path}')
    if Path(path).resolve() == Path(output).resolve():
        raise ValueError('输出不能覆盖源数据')
    dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
    if dataset is None:
        raise ValueError(f'无法打开矢量数据: {path}')
    layer = dataset.GetLayerByName(source.layer) if source.layer else dataset.GetLayer(0)
    if layer is None or layer.GetSpatialRef() is None:
        raise ValueError('找不到指定图层或图层缺少坐标系')
    name = layer.GetName()
    # Shapefile spatial indexes are portable GDAL sidecars. Create them once
    # beside writable sources; read-only sources remain usable without an index.
    if Path(path).suffix.lower() == '.shp' and not layer.TestCapability(ogr.OLCFastSpatialFilter):
        layer = dataset = None
        progress(-1, '正在为矢量数据建立空间索引（首次使用）…')
        try:
            writable = gdal.OpenEx(str(path), gdal.OF_VECTOR | gdal.OF_UPDATE)
            if writable is not None:
                writable.ExecuteSQL('CREATE SPATIAL INDEX ON "' + name.replace('"', '""') + '"')
                writable = None
        except RuntimeError:
            pass
        dataset = gdal.OpenEx(str(path), gdal.OF_VECTOR)
        if dataset is None: raise ValueError(f'无法重新打开矢量数据: {path}')
        layer = dataset.GetLayerByName(name)
    source_srs = layer.GetSpatialRef().Clone()
    if cancel():
        raise InterruptedError('已取消')
    progress(-1, '正在按研究区裁剪矢量数据…')
    def callback(fraction, message, data):
        return 0 if cancel() else 1
    # For World Mercator the transformed WGS84 rectangle is also a rectangle.
    # Clip it before reprojection to avoid transforming entire continental polygons.
    clip_options = []
    if source_srs.GetAuthorityCode(None) == '3395' and -89 < bounds[1] < bounds[3] < 89:
        wgs84 = osr.SpatialReference(); wgs84.ImportFromEPSG(4326)
        for crs in (wgs84, source_srs): crs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        source_bounds = osr.CoordinateTransformation(wgs84, source_srs).TransformBounds(*bounds, 21)
        clip_options = ['-clipsrc', *[str(v) for v in source_bounds]]
    # Destination clipping retains the exact requested WGS84 bounds.
    options = gdal.VectorTranslateOptions(format='GPKG', layers=[name], layerName=source.key,
        dstSRS='EPSG:4326', geometryType='PROMOTE_TO_MULTI' if source.key in ('gshhs', 'tandem_coast') else None, spatFilter=bounds, spatSRS='EPSG:4326',
        options=clip_options + ['-clipdst', *[str(v) for v in bounds]], callback=callback)
    result = gdal.VectorTranslate(str(output), dataset, options=options)
    if result is None or cancel():
        raise RuntimeError('已取消' if cancel() else '矢量裁剪失败')
    result = None
    dataset = None
    return str(output)
