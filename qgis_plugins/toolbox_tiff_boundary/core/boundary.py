"""Full affine raster footprints and strict GDAL/OGR vector export."""
from pathlib import Path
import tempfile
import zipfile
from osgeo import gdal, ogr, osr


def footprint(path):
    ds = gdal.Open(str(path))
    if ds is None:
        raise ValueError("无法读取 TIFF")
    if ds.GetDriver().ShortName != "GTiff":
        raise ValueError("请选择 TIFF 栅格")
    gt = ds.GetGeoTransform(can_return_null=True)
    if gt is None or not ds.GetProjection():
        raise ValueError("TIFF 缺少地理参考")
    srs = osr.SpatialReference()
    srs.ImportFromWkt(ds.GetProjection())
    if srs.Validate() != 0:
        raise ValueError("TIFF 坐标系无效")
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    points = [gdal.ApplyGeoTransform(gt, x, y) for x, y in
              [(0, 0), (ds.RasterXSize, 0), (ds.RasterXSize, ds.RasterYSize), (0, ds.RasterYSize), (0, 0)]]
    return points, srs


def export_boundary(source, output, wgs84=False):
    """Create a new output only; never destroy an existing or locked dataset."""
    output = Path(output)
    if output.exists():
        raise FileExistsError("输出已存在，请选择新的文件名")
    formats = {".gpkg": "GPKG", ".shp": "ESRI Shapefile", ".kml": "KML", ".kmz": "KML"}
    suffix = output.suffix.lower()
    if suffix not in formats:
        raise ValueError("支持 GeoPackage、Shapefile、KML 和 KMZ")
    points, source_srs = footprint(source)
    target = source_srs.Clone()
    if wgs84 or suffix in (".kml", ".kmz"):
        target.ImportFromEPSG(4326); target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        transform = osr.CoordinateTransformation(source_srs, target)
        if transform is None:
            raise ValueError("无法创建坐标转换")
        import math
        points = [transform.TransformPoint(x, y)[:2] for x, y in points]
        if not all(math.isfinite(v) for point in points for v in point):
            raise ValueError("坐标转换失败")
        if any(abs(x) > 180 or abs(y) > 90 for x, y in points):
            raise ValueError("坐标转换结果超出 WGS84 范围")
    driver = ogr.GetDriverByName(formats[suffix])
    if driver is None:
        raise ValueError(f"当前 GDAL 缺少 {formats[suffix]} 驱动")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Stage all formats together, including Shapefile's sidecars.
    with tempfile.TemporaryDirectory(prefix="toolbox_boundary_", dir=output.parent) as folder:
        stage = Path(folder)/(output.stem + (".kml" if suffix == ".kmz" else suffix))
        ds = driver.CreateDataSource(str(stage))
        if ds is None:
            raise IOError("无法创建输出文件")
        layer = ds.CreateLayer("boundary", target, ogr.wkbPolygon)
        field = ogr.FieldDefn("source", ogr.OFTString); field.SetWidth(254); layer.CreateField(field)
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in points: ring.AddPoint_2D(x, y)
        polygon = ogr.Geometry(ogr.wkbPolygon); polygon.AddGeometry(ring)
        feature = ogr.Feature(layer.GetLayerDefn()); feature.SetGeometry(polygon)
        feature.SetField("source", Path(source).name)
        if layer.CreateFeature(feature) != 0:
            raise IOError("写入外框失败")
        feature = layer = None; ds = None
        if suffix == ".kmz":
            archive = Path(folder)/output.name
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(stage, "doc.kml")
            stage.unlink()
        files = list(Path(folder).iterdir())
        if any((output.parent/f.name).exists() for f in files):
            raise FileExistsError("输出文件或附属文件已存在")
        for file in files: file.rename(output.parent/file.name)
    return str(output)
