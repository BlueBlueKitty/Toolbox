"""DEM color styling and creation of a native-resolution hillshade file."""
import json
import math
import os
from pathlib import Path
from uuid import uuid4

from osgeo import gdal
from qgis.PyQt.QtGui import QColor, QPainter
from qgis.core import (Qgis, QgsColorRampShader, QgsCoordinateReferenceSystem,
    QgsCoordinateTransform, QgsMapLayerStyle, QgsProject, QgsRasterLayer,
    QgsRasterShader, QgsSingleBandPseudoColorRenderer, QgsUnitTypes)

KEY = 'toolbox_dem_terrain/config'
ROLE = 'toolbox_dem_terrain/role'
RAMPS = {
    '自然地形': ['#2f704c', '#a8c379', '#d7c698', '#a98a6b', '#f7f5ed'],
    'Global Mapper 风格': ['#0006fe', '#00febb', '#00fe00', '#5ffe00', '#bffe00',
                          '#feee00', '#febe00', '#fe8f00', '#fe5f00', '#fe2f00', '#fe0000'],
    '柔和地形': ['#b7cbb8', '#d4dfc5', '#e3d7b9', '#c3aa91', '#f7f5ef'],
    '灰度地形': ['#202020', '#f5f5f5'],
    '棕色地形': ['#f5ebd6', '#a16d45', '#503527'],
}


# GMT color names that Qt does not recognize, using their X11 RGB values.
_GMT_X11 = {'darkorange3': '#cd6600', 'bisque2': '#eed5b7',
            'ivory2': '#eeeee0', 'snow1': '#fffafa'}
_GMT_DIR = Path(__file__).parent / 'resources' / 'gmt_cpt'
GMT_RAMPS = ('GMT_dem1', 'GMT_dem2', 'GMT_dem3', 'GMT_dem4', 'GMT_elevation')


def _gmt_color(value):
    if '/' in value:
        components = value.split('/')
        if len(components) != 3: raise ValueError('无效的 GMT RGB 颜色：' + value)
        color = QColor(*[int(x) for x in components])
    else:
        color = QColor(_GMT_X11.get(value.lower(), value))
    if not color.isValid(): raise ValueError('无法识别的 GMT 颜色：' + value)
    return color


def _read_gmt(name):
    """Read the bundled RGB CPT segments and preserve their relative positions."""
    points = []
    for raw in (_GMT_DIR / (name + '.cpt')).read_text(encoding='utf-8-sig').splitlines():
        text = raw.strip()
        if not text or text.startswith(('#', 'B', 'F', 'N')): continue
        values = text.split()
        if len(values) == 8:
            z0, c0 = float(values[0]), QColor(*[int(x) for x in values[1:4]])
            z1, c1 = float(values[4]), QColor(*[int(x) for x in values[5:8]])
        elif len(values) == 4:
            z0, c0 = float(values[0]), _gmt_color(values[1])
            z1, c1 = float(values[2]), _gmt_color(values[3])
        else: raise ValueError('无效的 GMT 色带行：' + text)
        if not c0.isValid() or not c1.isValid() or z1 <= z0:
            raise ValueError('无效的 GMT 色带区间：' + text)
        if not points or points[-1][0] != z0 or points[-1][1] != c0:
            points.append((z0, c0))
        points.append((z1, c1))
    if len(points) < 2 or points[-1][0] <= points[0][0]:
        raise ValueError('GMT 色带缺少有效区间：' + name)
    lo, hi = points[0][0], points[-1][0]
    return [((value - lo) / (hi - lo), color) for value, color in points]


def ramp_stops(name, reverse=False):
    if name in RAMPS:
        colors = RAMPS[name]
        stops = [(i / (len(colors) - 1), QColor(value)) for i, value in enumerate(colors)]
    elif name in GMT_RAMPS:
        stops = _read_gmt(name)
    else:
        raise ValueError('未知的地形色带：' + name)
    if reverse:
        stops = [(1 - position, color) for position, color in reversed(stops)]
    return stops


def dataset(layer):
    if not layer or not layer.isValid() or layer.providerType() != 'gdal':
        raise ValueError('请选择有效的 GDAL 栅格图层。')
    ds = gdal.OpenEx(layer.source(), gdal.OF_RASTER | gdal.OF_READONLY)
    if ds is None: raise ValueError('无法读取栅格数据源。')
    if not layer.crs().isValid(): raise ValueError('栅格缺少坐标系，请先在 QGIS 中指定坐标系。')
    return ds


def check_band(ds, band):
    if not isinstance(band, int) or not 1 <= band <= ds.RasterCount:
        raise ValueError('请选择有效的高程波段。')
    b = ds.GetRasterBand(band)
    allowed = [gdal.GDT_Int16, gdal.GDT_UInt16, gdal.GDT_Int32, gdal.GDT_UInt32,
               gdal.GDT_Float32, gdal.GDT_Float64]
    for name in ('GDT_Int64', 'GDT_UInt64'):
        if hasattr(gdal, name): allowed.append(getattr(gdal, name))
    if not b or b.DataType not in allowed or b.GetColorTable() is not None:
        raise ValueError('请选择非 Byte、非复数且无调色板的数值高程波段。')
    return b


def output_path(layer):
    path = Path(layer.source().split('|', 1)[0])
    if not path.is_file(): raise ValueError('请使用本地文件形式的 DEM，以便在同目录保存山体阴影。')
    return path.with_name(path.stem + '_hillshade.tif')


def calculation_crs(layer):
    crs = layer.crs()
    if not crs.isGeographic():
        if crs.mapUnits() in (Qgis.DistanceUnit.Unknown, Qgis.DistanceUnit.Degrees):
            raise ValueError('DEM 投影坐标系的水平单位未知。')
        return crs
    transform = QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance())
    bounds = transform.transformBoundingBox(layer.extent())
    lon = (bounds.xMinimum() + bounds.xMaximum()) / 2
    lat = (bounds.yMinimum() + bounds.yMaximum()) / 2
    if not all(math.isfinite(v) for v in (lon, lat, bounds.width(), bounds.height())):
        raise ValueError('无法确定 DEM 的地理范围。')
    if bounds.width() > 30 or bounds.height() > 30 or not -90 <= lat <= 90:
        raise ValueError('DEM 地理范围过大，请先分区或投影。')
    if -80 <= lat <= 84 and bounds.width() <= 6:
        zone = max(1, min(60, int((lon + 180) // 6) + 1))
        crs = QgsCoordinateReferenceSystem(f'EPSG:{(32600 if lat >= 0 else 32700) + zone}')
    else:
        crs = QgsCoordinateReferenceSystem()
        if not crs.createFromProj(f'+proj=aeqd +lat_0={lat:.12f} +lon_0={lon:.12f} +datum=WGS84 +units=m +type=crs'):
            raise ValueError('无法创建适用于 DEM 的阴影投影。')
    if not crs.isValid() or crs.isGeographic(): raise ValueError('无法确定适用的阴影投影。')
    return crs


def prepare(layer, c):
    ds = dataset(layer); check_band(ds, c['band'])
    target = output_path(layer)
    calc = calculation_crs(layer)
    zunit = Qgis.DistanceUnit.Meters if c['unit'] == 'm' else Qgis.DistanceUnit.Feet
    factor = QgsUnitTypes.fromUnitToUnitFactor(zunit, calc.mapUnits()) * float(c['exaggeration'])
    return dict(source=layer.source(), target=str(target), band=c['band'],
        source_wkt=layer.crs().toWkt(Qgis.CrsWktVariant.Wkt2_2019),
        target_wkt=calc.toWkt(Qgis.CrsWktVariant.Wkt2_2019), geographic=layer.crs().isGeographic(),
        zfactor=factor, azimuth=c['azimuth'], altitude=c['altitude'])


def calculate_hillshade(spec, progress):
    """Write a staged file; called on a worker thread without QGIS objects."""
    target = Path(spec['target'])
    temp = target.with_name('.' + target.stem + '-' + uuid4().hex + '.tmp.tif')
    ds = single = projected = result = None
    try:
        ds = gdal.OpenEx(spec['source'], gdal.OF_RASTER | gdal.OF_READONLY)
        if ds is None: raise RuntimeError('无法读取 DEM。')
        band = ds.GetRasterBand(spec['band'])
        unscale = (band.GetScale() not in (None, 1) or band.GetOffset() not in (None, 0))
        single = gdal.Translate('', ds, format='VRT', bandList=[spec['band']],
            outputSRS=spec['source_wkt'], unscale=unscale,
            outputType=gdal.GDT_Float32 if unscale else gdal.GDT_Unknown)
        if single is None: raise RuntimeError('无法准备高程波段。')
        dem = single
        if spec['geographic']:
            projected = gdal.Warp('', single, format='VRT', srcSRS=spec['source_wkt'],
                dstSRS=spec['target_wkt'], resampleAlg='bilinear', outputType=gdal.GDT_Float32,
                dstNodata=-3.4028234663852886e+38, options=['-novshift'])
            if projected is None: raise RuntimeError('无法创建阴影计算投影。')
            dem = projected
        opts = gdal.DEMProcessingOptions(format='GTiff', creationOptions=['TILED=YES', 'COMPRESS=DEFLATE'],
            computeEdges=True, band=1, zFactor=spec['zfactor'], scale=1,
            azimuth=spec['azimuth'], altitude=spec['altitude'], callback=progress)
        result = gdal.DEMProcessing(str(temp), dem, 'hillshade', options=opts)
        if result is None:
            detail = gdal.GetLastErrorMsg()
            raise RuntimeError('山体阴影计算失败或已取消：' + (detail or str(target)))
        result.FlushCache(); result = None; projected = None; single = None; ds = None
        return str(temp)
    except Exception:
        result = None; projected = None; single = None; ds = None
        if temp.exists(): temp.unlink()
        raise


def apply_color(layer, c):
    lo, hi = float(c['min']), float(c['max'])
    if not math.isfinite(lo) or not math.isfinite(hi) or lo >= hi:
        raise ValueError('高程范围必须是有限数值，且最小值小于最大值。')
    stops = ramp_stops(c['ramp'], c['reverse'])
    fn = QgsColorRampShader(lo, hi); fn.setColorRampType(QgsColorRampShader.Type.Interpolated)
    fn.setColorRampItemList([QgsColorRampShader.ColorRampItem(lo + (hi-lo)*position, color)
                             for position, color in stops])
    shader = QgsRasterShader(lo, hi); shader.setRasterShaderFunction(fn)
    layer.setRenderer(QgsSingleBandPseudoColorRenderer(layer.dataProvider(), c['band'], shader))
    layer.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
    layer.setCustomProperty(KEY, json.dumps(c, ensure_ascii=False)); layer.triggerRepaint()
    QgsProject.instance().setDirty(True)


def set_strength(shade, strength):
    shade.brightnessFilter().setBrightness(round(255 * (1 - strength / 100)))
    shade.triggerRepaint()


def matching_layers(path):
    target = os.path.normcase(os.path.abspath(path))
    return [layer for layer in QgsProject.instance().mapLayers().values()
            if isinstance(layer, QgsRasterLayer)
            and os.path.normcase(os.path.abspath(layer.source().split('|', 1)[0])) == target]


def replace_and_load(iface, source, staged, target, c):
    """Close QGIS readers before an atomic replacement; restore them if it fails."""
    project = QgsProject.instance(); root = project.layerTreeRoot(); snapshots = []
    for layer in matching_layers(target):
        nodes = []
        for node in root.findLayers():
            if node.layerId() != layer.id(): continue
            parent = node.parent()
            nodes.append((parent, parent.children().index(node), node.itemVisibilityChecked()))
        style = QgsMapLayerStyle(); style.readFromLayer(layer)
        snapshots.append((layer.id(), layer.name(), nodes, style))
    if hasattr(iface.mapCanvas(), 'stopRendering'): iface.mapCanvas().stopRendering()
    for layer_id, *_ in snapshots: project.removeMapLayer(layer_id)
    # Do not keep a Python reference to a removed layer's GDAL provider.
    layer = None
    try:
        os.replace(staged, target)
    except OSError as e:
        for _, name, nodes, style in snapshots:
            restored = QgsRasterLayer(target, name, 'gdal')
            if restored.isValid():
                style.writeToLayer(restored); project.addMapLayer(restored, False)
                for parent, index, visible in nodes:
                    node = parent.insertLayer(min(index, len(parent.children())), restored)
                    node.setItemVisibilityChecked(visible)
        if isinstance(e, PermissionError):
            raise RuntimeError('无法覆盖山体阴影，文件可能正被其他软件占用或无写入权限：' + target) from e
        raise RuntimeError('无法替换山体阴影文件：' + str(e)) from e
    shade = QgsRasterLayer(target, source.name() + ' — 山体阴影', 'gdal')
    if not shade.isValid(): raise RuntimeError('阴影文件已保存，但 QGIS 无法加载：' + target)
    shade.setCustomProperty(ROLE, 'shade'); set_strength(shade, c['strength'])
    project.addMapLayer(shade, False)
    source_node = root.findLayer(source.id())
    if source_node is None: root.addLayer(shade)
    else:
        parent = source_node.parent()
        parent.insertLayer(parent.children().index(source_node) + 1, shade)
    apply_color(source, c)
    return shade
