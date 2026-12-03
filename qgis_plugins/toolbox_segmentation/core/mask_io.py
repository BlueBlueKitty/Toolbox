"""分类 Mask 的校验、最近邻对齐与调色板输出。"""
from pathlib import Path
import numpy as np
from osgeo import gdal


def read_aligned_mask(path, width, height, geotransform, crs_wkt):
    source = gdal.Open(str(path))
    if source is None or source.RasterCount != 1:
        raise ValueError("请选择单波段分类 Mask")
    band = source.GetRasterBand(1)
    array = band.ReadAsArray()
    nodata = band.GetNoDataValue()
    valid = np.ones(array.shape, bool) if nodata is None else ~np.isclose(array, nodata, rtol=0, atol=0, equal_nan=True)
    values = array[valid]
    if not np.all(np.isfinite(values)) or np.any(values != np.rint(values)) or np.any(values < 0) or np.any(values > 65535):
        raise ValueError("Mask 类别必须是 0–65535 的整数")
    clean = gdal.GetDriverByName("MEM").Create("", source.RasterXSize, source.RasterYSize, 1, gdal.GDT_UInt16)
    source_gt = source.GetGeoTransform(can_return_null=True)
    projection = source.GetProjection()
    if source_gt:
        clean.SetGeoTransform(source_gt)
    if projection:
        clean.SetProjection(projection)
    clean.GetRasterBand(1).WriteArray(np.where(valid, array, 0).astype(np.uint16))
    clean.GetRasterBand(1).SetNoDataValue(0)
    if source_gt and projection and crs_wkt:
        target = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_UInt16)
        target.SetGeoTransform(geotransform)
        target.SetProjection(crs_wkt)
        target.GetRasterBand(1).Fill(0)
        if gdal.ReprojectImage(clean, target, projection, crs_wkt, gdal.GRA_NearestNeighbour) != 0:
            raise ValueError("Mask 最近邻对齐失败")
        return target.ReadAsArray()
    if array.shape != (height, width):
        raise ValueError("无完整空间参考的 Mask 必须与底图同尺寸")
    return clean.ReadAsArray()


def label_rgba(color: str) -> tuple[int, int, int, int]:
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4)) + (255,)


def write_palette_mask(path, mask, labels):
    """PNG/BMP 使用稳定类别索引，另写映射，避免丢失原类别值。"""
    import json
    values = sorted(int(v) for v in np.unique(mask) if v)
    if len(values) > 255:
        raise ValueError("PNG/BMP 调色板最多支持 255 个前景类别，请使用 GeoTIFF")
    palette = gdal.ColorTable()
    palette.SetColorEntry(0, (0, 0, 0, 0))
    indexed = np.zeros(mask.shape, np.uint8)
    lookup = {label.id: label for label in labels}
    mapping = {}
    for index, value in enumerate(values, 1):
        indexed[mask == value] = index
        label = lookup.get(value)
        palette.SetColorEntry(index, label_rgba(label.color if label else "#94a3b8"))
        mapping[index] = {"value": value, "name": label.name if label else str(value)}
    image = gdal.GetDriverByName("MEM").Create("", mask.shape[1], mask.shape[0], 1, gdal.GDT_Byte)
    image.GetRasterBand(1).WriteArray(indexed)
    image.GetRasterBand(1).SetRasterColorTable(palette)
    output = gdal.GetDriverByName("PNG" if Path(path).suffix.lower() == ".png" else "BMP").CreateCopy(str(path), image)
    if output is None:
        raise RuntimeError("Mask 输出失败")
    output = None
    Path(str(path) + ".labels.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
