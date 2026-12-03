"""Product-specific tile catalogs. Filename rules select, metadata verifies."""
from dataclasses import dataclass
from pathlib import Path
import math
import zipfile
from osgeo import gdal, osr


@dataclass(frozen=True)
class Source:
    key: str
    title: str
    folder: str
    step: int
    path_template: str
    resampling: str = "bilinear"
    categorical: bool = False
    upper_left: bool = False


_DEM_TILE = "Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM"
SOURCES = [
    Source("cop_aux", "Copernicus DEM 2024_1 辅助数据", "Copernicus_DEM/2024_1/OTHER", 1, ""),
    Source("edem", "TanDEM-X 30m EDEM", "TanDEM_EDEM", 1, ""),
    Source("tdm90", "TanDEM-X 90m DEM", "TanDEM-X_90m_DEM", 1, ""),
    Source("srtm", "SRTM 30m", "SRTM30M/data", 1, "{lat}{lon}.SRTMGL1.hgt.zip"),
    *[Source(f"dem_{version}", f"Copernicus DEM {version}", f"Copernicus_DEM/{version}/DEM", 1,
             _DEM_TILE+"/"+_DEM_TILE+".tif") for version in ("2021_2", "2024_1")],
    Source("hand", "Copernicus HAND 2021", "Copernicus_HAND/v1/2021", 1,
           "Copernicus_DSM_COG_10_{lat}_00_{lon}_00_HAND.tif"),
    Source("worldcover", "ESA WorldCover 2020 v100", "ESA_WorldCover_10m_2020/3deg_cogs", 3,
           "ESA_WorldCover_10m_2020_v100_{lat}{lon}_Map.tif", "near", True),
    Source("jrc", "JRC v1.5 occurrence", "JRC/v1_5/occurrence", 10,
           "occurrence_{jrc_lon}_{jrc_lat}_v1_5_2024.tif", "bilinear", False, True),
    Source("wsf", "WSF 2019", "WSF", 2, "WSF2019_v1_{x}_{y}.tif", "near", True),
]


def tile_path(source, folder, x, y):
    """Construct one exact path following ref_repos/external_data/locator.py.

    Cells are expressed by their lower-left corner. JRC names use the upper
    edge instead; southern and western coordinates must never be rounded to zero.
    """
    top=y+source.step if source.upper_left else y
    relative=source.path_template.format(
        lat=f"{'S' if y<0 else 'N'}{abs(y):02d}",
        lon=f"{'W' if x<0 else 'E'}{abs(x):03d}",
        jrc_lat=f"{abs(top)}{'S' if top<0 else 'N'}",
        jrc_lon=f"{abs(x)}{'W' if x<0 else 'E'}",x=x,y=y)
    return Path(folder)/relative


def validate_bounds(bounds):
    west, south, east, north = bounds
    if not all(math.isfinite(v) for v in bounds) or not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("范围必须满足 -180≤西<东≤180，-90≤南<北≤90；跨日期变更线请分两次获取")


def expected_cells(source, bounds):
    validate_bounds(bounds)
    west, south, east, north = bounds
    step = source.step
    return [(x*step, y*step) for y in range(math.floor(south/step), math.ceil(north/step))
            for x in range(math.floor(west/step), math.ceil(east/step))]


def raster_path(path):
    if str(path).lower().endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            files = [name for name in zf.namelist() if name.lower().endswith(".hgt")]
        if len(files) != 1:
            raise ValueError(f"压缩包应包含一个 HGT: {path}")
        return f"/vsizip/{Path(path).as_posix()}/{files[0]}"
    return str(path)


def wgs84_extent(path):
    ds = gdal.Open(str(path))
    if ds is None or not ds.GetProjection():
        raise ValueError(f"无法读取空间参考: {path}")
    src = osr.SpatialReference(); src.ImportFromWkt(ds.GetProjection())
    dst = osr.SpatialReference(); dst.ImportFromEPSG(4326)
    for srs in (src, dst): srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transform = osr.CoordinateTransformation(src, dst)
    gt = ds.GetGeoTransform()
    points = []
    for i in range(33):
        t = i/32
        for x, y in [(t*ds.RasterXSize, 0), (t*ds.RasterXSize, ds.RasterYSize),
                     (0, t*ds.RasterYSize), (ds.RasterXSize, t*ds.RasterYSize)]:
            xx, yy = gdal.ApplyGeoTransform(gt, x, y)
            points.append(transform.TransformPoint(xx, yy)[:2])
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def collect(source, folder, bounds, cancel=lambda: False, progress=lambda n: None):
    """Enumerate required grid cells and stat only their exact candidate files."""
    if not Path(folder).is_dir(): raise ValueError(f"数据目录不存在: {folder}")
    wanted = expected_cells(source, bounds)
    files, missing, details = [], [], []
    for i, (x, y) in enumerate(sorted(wanted)):
        if cancel(): raise InterruptedError("已取消")
        path = tile_path(source,folder,x,y)
        label = f"({x}, {y})"
        if path.is_file():
            path = raster_path(path)
            real = wgs84_extent(path)
            # SRTM grid nodes extend half a pixel beyond nominal tile boundaries.
            ds = gdal.Open(path)
            # Older Copernicus products use pixel-center origins, giving a
            # half-pixel displacement relative to their integer degree names.
            tol = max((real[2]-real[0])/ds.RasterXSize,
                      (real[3]-real[1])/ds.RasterYSize) + 1e-8
            ds = None
            if real[0] > x+tol or real[1] > y+tol or real[2] < x+source.step-tol or real[3] < y+source.step-tol:
                raise ValueError(f"瓦片元数据与命名范围不一致: {path}\n{real}")
            files.append(path); details.append(f"命中 {label}: {path}")
        else:
            missing.append(label); details.append(f"缺失 {label}")
        progress(100*(i+1)/max(1, len(wanted)))
    if not files: raise ValueError("所选范围没有可用瓦片")
    return dict(files=files, missing=missing, details=details)
