"""Locate the individual rasters belonging to multi-layer global products."""
import math
import zipfile
from pathlib import Path

from .sources import validate_bounds, wgs84_extent
from osgeo import gdal

LAYERS = {
    'cop_aux': ('EDM', 'FLM', 'HEM', 'WBM'),
    'edem': ('EDEM', 'EDM', 'LCM'),
    'tdm90': ('DEM', 'AM2', 'AMP', 'COM', 'COV', 'HEM', 'LSM', 'WAM'),
}
CATEGORICAL = {'EDM', 'FLM', 'WBM', 'LCM', 'COM', 'COV', 'LSM', 'WAM'}


def cells(key, bounds):
    validate_bounds(bounds)
    west, south, east, north = bounds
    for y in range(math.floor(south), math.ceil(north)):
        # TanDEM latitude bands are defined by the edge nearest the equator.
        latitude = y if y >= 0 else -y - 1
        width = 1 if key == 'cop_aux' or latitude < 60 else 2 if latitude < 80 else 4
        for x in range(math.floor(west / width) * width, math.ceil(east / width) * width, width):
            yield x, y, width


def label(x, y):
    return f"{'S' if y < 0 else 'N'}{abs(y):02d}{'W' if x < 0 else 'E'}{abs(x):03d}"


def one(paths, description):
    paths = list(paths)
    if len(paths) > 1:
        raise ValueError(f"找到多个匹配文件：{description}\n" + '\n'.join(map(str, paths)))
    return paths[0] if paths else None


def zip_members(path, names):
    with zipfile.ZipFile(path) as archive:
        members = archive.namelist()
    result = {}
    for layer, suffix in names.items():
        member = one((n for n in members if n.endswith('/' + suffix)), f'{path}: {layer}')
        if member:
            result[layer] = '/vsizip/' + path.as_posix() + '/' + member
    return result


def collect_multi(key, folder, bounds, datum='EGM', cancel=lambda: False, progress=lambda n: None):
    root = Path(folder)
    if not root.is_dir():
        raise ValueError(f'数据目录不存在: {root}')
    wanted = list(cells(key, bounds))
    files = {layer: [] for layer in LAYERS[key]}
    missing, details = [], []
    for index, (x, y, width) in enumerate(wanted):
        if cancel(): raise InterruptedError('已取消')
        cell = label(x, y)
        found = {}
        if key == 'cop_aux':
            base = f'Copernicus_DSM_10_{cell[:3]}_00_{cell[3:]}_00'
            tile = root / (cell[:3] + '_' + cell[3:])
            for layer in files:
                p = one(tile.glob(f'*/{base}/AUXFILES/{base}_{layer}.tif'), f'{cell} {layer}')
                if p: found[layer] = str(p)
        elif key == 'edem':
            base = 'TDM1_EDEM_10_' + cell
            archive = one((root / 'EDEM').glob(base + '_V*_C.zip'), cell)
            if archive:
                found.update(zip_members(archive, {'EDEM': base + '_EDEM_' + datum + '.tif'}))
            for layer in ('EDM', 'LCM'):
                p = root / layer / (base + '_' + layer + '.tif')
                if p.is_file(): found[layer] = str(p)
        else:
            base = 'TDM1_DEM__30_' + cell
            archive = root / (base + '.zip')
            if archive.is_file():
                found = zip_members(archive, {layer: base + '_' + layer + '.tif' for layer in files})
        for layer in files:
            path = found.get(layer)
            if not path:
                missing.append(f'{cell} {layer}'); details.append(f'缺失 {cell} {layer}')
                continue
            extent = wgs84_extent(path)
            ds = gdal.Open(path)
            tol = max((extent[2]-extent[0])/ds.RasterXSize, (extent[3]-extent[1])/ds.RasterYSize) + 1e-8
            if extent[0] > x+tol or extent[1] > y+tol or extent[2] < x+width-tol or extent[3] < y+1-tol:
                raise ValueError(f'瓦片元数据与命名范围不一致: {path}\n{extent}')
            files[layer].append(path); details.append(f'命中 {cell} {layer}: {path}')
        progress(100*(index+1)/len(wanted))
    if not any(files.values()): raise ValueError('所选范围没有可用瓦片')
    return dict(files=files, missing=missing, details=details)
