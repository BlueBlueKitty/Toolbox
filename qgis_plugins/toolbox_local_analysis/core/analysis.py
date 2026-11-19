"""GDAL pixel sampling and NumPy statistics; independent of Qt and QGIS."""
import math
import tempfile
import numpy as np
from osgeo import gdal, ogr


class Cancelled(Exception):
    """Raised when the caller cancels an analysis."""


def check_cancel(cancel):
    if cancel():
        raise Cancelled("已取消")


def component(values, mode):
    """Real products are already converted and must not be transformed again."""
    if not np.iscomplexobj(values):
        return values.astype(np.float64)
    operations = {"amplitude": np.abs, "intensity": lambda z: np.abs(z)**2,
                  "phase": np.angle, "real": np.real, "imaginary": np.imag}
    return operations[mode](values).astype(np.float64)


def valid_values(raw, mask, nodata, mode):
    valid = np.isfinite(raw) & (mask != 0)
    if nodata is not None:
        valid &= raw != nodata
    values = component(raw, mode)
    valid &= np.isfinite(values)
    return values, valid


def statistics(values, cancel=lambda: False):
    if not values.size:
        return {"count": 0}
    count, mean, moment = 0, 0., 0.
    low, high = float('inf'), -float('inf')
    for start in range(0, values.size, 262144):
        check_cancel(cancel)
        block = values[start:start+262144]
        n, block_mean = block.size, float(block.mean())
        delta = block_mean-mean
        moment += float(block.var())*n + delta*delta*count*n/(count+n)
        mean += delta*n/(count+n); count += n
        low, high = min(low, float(block.min())), max(high, float(block.max()))
    # The caller's disk-backed work array may be partitioned in place.
    median = float(np.median(values, overwrite_input=True))
    check_cancel(cancel)
    return dict(count=int(count), min=low, max=high, mean=mean, median=median, std=math.sqrt(moment/count))


def histogram(values):
    """Use the desktop tool's 128 bins and 1–99 percentile display range."""
    if not values.size:
        return np.array([]), np.array([]), np.array([])
    lo, hi = np.percentile(values, [1, 99], overwrite_input=True)
    if lo == hi:
        lo, hi = lo - max(abs(lo)*1e-6, .5), hi + max(abs(hi)*1e-6, .5)
    counts, edges = np.histogram(values, bins=128, range=(lo, hi))
    density = counts / max(1, counts.sum()) / np.diff(edges)
    centers = (edges[:-1] + edges[1:])/2
    kernel = np.exp(-np.arange(-3, 4, dtype=float)**2/2)
    smooth = np.convolve(density, kernel/kernel.sum(), mode="same")
    return centers, density, smooth


def open_raster(path):
    ds = gdal.Open(path)
    if ds is None:
        raise ValueError(f"无法读取栅格: {path}")
    return ds


def pixel_coordinates(ds, points):
    gt = raster_transform(ds)
    inv = gdal.InvGeoTransform(gt)
    if inv is None:
        raise ValueError("栅格仿射变换不可逆")
    return [gdal.ApplyGeoTransform(inv, x, y) for x, y in points]


def raster_transform(ds):
    """Match QGIS GDAL provider's upward map-Y convention for raw VRTs."""
    return ds.GetGeoTransform(can_return_null=True) or (0., 1., 0., 0., 0., -1.)


def region(path, bands, polygon, mode="amplitude", cancel=lambda: False, progress=lambda n: None):
    """Read native pixel blocks and test pixel centers against a source-CRS polygon."""
    ds = open_raster(path)
    poly = ogr.CreateGeometryFromWkt(polygon)
    ring = poly.GetGeometryRef(0)
    pixels = pixel_coordinates(ds, [(ring.GetX(i), ring.GetY(i)) for i in range(ring.GetPointCount())])
    xs, ys = zip(*pixels)
    x0, y0 = max(0, math.floor(min(xs))), max(0, math.floor(min(ys)))
    x1, y1 = min(ds.RasterXSize, math.ceil(max(xs))), min(ds.RasterYSize, math.ceil(max(ys)))
    if x1 <= x0 or y1 <= y0:
        raise ValueError("选区与栅格没有交集")
    # Rasterize one row block at a time, never the whole ROI mask.
    gt = raster_transform(ds)
    mem = ogr.GetDriverByName("Memory").CreateDataSource("")
    from osgeo import osr
    srs = osr.SpatialReference()
    if ds.GetProjection():
        srs.ImportFromWkt(ds.GetProjection())
    layer = mem.CreateLayer("roi", srs=srs if ds.GetProjection() else None, geom_type=ogr.wkbPolygon)
    feature = ogr.Feature(layer.GetLayerDefn()); feature.SetGeometry(poly); layer.CreateFeature(feature)
    results = []
    total = len(bands) * math.ceil((y1-y0)/256)
    done = 0
    for number in bands:
        band = ds.GetRasterBand(number)
        # Exact median/percentiles require all observations. A temporary memmap
        # keeps them on disk without silently sampling or holding two ROI copies.
        with tempfile.TemporaryDirectory(prefix="toolbox_analysis_") as folder:
            from pathlib import Path
            storage = np.memmap(Path(folder)/"values.bin", mode="w+", dtype="float64", shape=((x1-x0)*(y1-y0),))
            try:
                count = 0
                for y in range(y0, y1, 256):
                    check_cancel(cancel)
                    height = min(256, y1-y)
                    raw = band.ReadAsArray(x0, y, x1-x0, height)
                    mask = band.GetMaskBand().ReadAsArray(x0, y, x1-x0, height)
                    values, valid = valid_values(raw, mask, band.GetNoDataValue(), mode)
                    mask_ds = gdal.GetDriverByName("MEM").Create("", x1-x0, height, 1, gdal.GDT_Byte)
                    origin = gdal.ApplyGeoTransform(gt, x0, y)
                    mask_ds.SetGeoTransform((origin[0], gt[1], gt[2], origin[1], gt[4], gt[5]))
                    if ds.GetProjection(): mask_ds.SetProjection(ds.GetProjection())
                    gdal.RasterizeLayer(mask_ds, [1], layer, burn_values=[1])
                    valid &= mask_ds.ReadAsArray() != 0
                    selected = values[valid]
                    storage[count:count+selected.size] = selected; count += selected.size
                    done += 1; progress(100*done/total)
                check_cancel(cancel)
                values = storage[:count]
                stats = statistics(values, cancel)
                spec = histogram(values)
                check_cancel(cancel)
                results.append(dict(band=number, stats=stats, histogram=spec))
                del values
            finally:
                storage._mmap.close()
    return results


def profile(path, bands, points, mode="amplitude", cancel=lambda: False, progress=lambda n: None):
    """Sample at <= half-pixel intervals, visiting each pixel once consecutively."""
    ds = open_raster(path)
    points = pixel_coordinates(ds, points)
    cells, distances = [], []
    offset = 0.
    for a, b in zip(points, points[1:]):
        length = math.hypot(b[0]-a[0], b[1]-a[1])
        for i in range(max(1, math.ceil(length*2))+1):
            check_cancel(cancel)
            t = i / max(1, math.ceil(length*2))
            cell = (math.floor(a[0]+t*(b[0]-a[0])), math.floor(a[1]+t*(b[1]-a[1])))
            if not cells or cell != cells[-1]:
                cells.append(cell); distances.append(offset+t*length)
        offset += length
    if not cells:
        raise ValueError("折线至少需要两个点")
    output = []
    for number in bands:
        band = ds.GetRasterBand(number)
        values = np.full(len(cells), np.nan)
        # Reuse native GDAL blocks rather than issuing a read per pixel.
        bx, by = band.GetBlockSize()
        cache_key, cached = None, None
        for i, (x, y) in enumerate(cells):
            check_cancel(cancel)
            if 0 <= x < ds.RasterXSize and 0 <= y < ds.RasterYSize:
                key = (x//bx, y//by)
                if key != cache_key:
                    xx, yy = key[0]*bx, key[1]*by
                    w, h = min(bx, ds.RasterXSize-xx), min(by, ds.RasterYSize-yy)
                    cached = valid_values(band.ReadAsArray(xx, yy, w, h),
                                          band.GetMaskBand().ReadAsArray(xx, yy, w, h),
                                          band.GetNoDataValue(), mode)
                    cache_key = key
                data, valid = cached
                if valid[y % by, x % bx]:
                    values[i] = data[y % by, x % bx]
            if i % 256 == 0:
                progress(100*(len(output)+i/len(cells))/len(bands))
        output.append(dict(band=number, values=values))
    coordinates = [gdal.ApplyGeoTransform(raster_transform(ds), x+.5, y+.5) for x, y in cells]
    return dict(distance=np.asarray(distances), coordinates=coordinates, bands=output)
