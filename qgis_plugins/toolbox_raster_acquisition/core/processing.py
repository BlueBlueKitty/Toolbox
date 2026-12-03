"""Staged raster mosaics, clipping and exact reference-grid alignment."""
from pathlib import Path
import tempfile
from osgeo import gdal
from .sources import validate_bounds


OUTPUT_SUFFIXES=("", ".aux.xml", ".msk", ".ovr")


def publish_outputs(staged, outputs, overwrite=False):
    """Publish a complete set of rasters and roll back the entire set on error."""
    import os
    pairs = [(Path(staged[key]), Path(outputs[key])) for key in outputs]
    if any(not source.is_file() for source, _ in pairs):
        raise FileNotFoundError('处理结果不完整')
    if not overwrite and any(output_exists(target) for _, target in pairs):
        raise FileExistsError('输出已存在，需要确认替换')
    moved, backups = [], []
    with tempfile.TemporaryDirectory(prefix='toolbox_replace_', dir=pairs[0][1].parent) as folder:
        try:
            for _, target in pairs:
                for suffix in OUTPUT_SUFFIXES:
                    old = Path(str(target)+suffix)
                    if old.exists():
                        backup = Path(folder)/old.name
                        os.replace(old, backup); backups.append((backup, old))
            for source, target in pairs:
                for suffix in OUTPUT_SUFFIXES:
                    item = Path(str(source)+suffix)
                    if item.exists():
                        destination = Path(str(target)+suffix)
                        os.replace(item, destination); moved.append(destination)
        except Exception:
            for item in reversed(moved): item.unlink(missing_ok=True)
            for backup, target in reversed(backups): os.replace(backup, target)
            raise


def output_exists(output):
    return any(Path(str(output)+suffix).exists() for suffix in OUTPUT_SUFFIXES)


def publish_output(staged, output, overwrite=False):
    """Commit a complete output and its sidecars, rolling back failed replacements."""
    import os
    staged,output=Path(staged),Path(output)
    if output_exists(output) and not overwrite:raise FileExistsError("输出已存在，需要确认替换")
    if not staged.is_file():raise FileNotFoundError("处理结果不存在")
    moved,backups=[],[]
    with tempfile.TemporaryDirectory(prefix="toolbox_replace_",dir=output.parent) as folder:
        try:
            for suffix in OUTPUT_SUFFIXES:
                target=Path(str(output)+suffix)
                if target.exists():
                    backup=Path(folder)/(output.name+suffix)
                    os.replace(target,backup);backups.append((backup,target))
            for suffix in OUTPUT_SUFFIXES:
                source=Path(str(staged)+suffix)
                if source.exists():
                    target=Path(str(output)+suffix)
                    os.replace(source,target);moved.append(target)
        except Exception:
            for target in reversed(moved):target.unlink(missing_ok=True)
            for backup,target in reversed(backups):os.replace(backup,target)
            raise
    return str(output)


def acquire(files, output, bounds, clip=True, reference=None, resampling="near",
            cancel=lambda: False, progress=lambda n: None):
    validate_bounds(bounds)
    output = Path(output)
    if any(Path(str(output)+suffix).exists() for suffix in ("", ".aux.xml", ".msk", ".ovr")):
        raise FileExistsError("输出或附属文件已存在，请选择新的文件名")
    if not files: raise ValueError("没有可用输入栅格")
    files = [str(path) if str(path).startswith('/vsi') else str(Path(path).resolve()) for path in files]
    output.parent.mkdir(parents=True, exist_ok=True)
    def callback(fraction, message, data):
        progress(fraction*100)
        return 0 if cancel() else 1
    if cancel(): raise InterruptedError("已取消")
    with tempfile.TemporaryDirectory(prefix="toolbox_acquisition_", dir=output.parent) as folder:
        first = gdal.Open(files[0]); band = first.GetRasterBand(1)
        first.GetMetadata()  # Load GTiff's lazy PAM metadata before copying categories.
        # Without a nodata sentinel, keep zero as a valid observation and use
        # an explicit alpha coverage band for missing/outside pixels instead.
        alpha = band.GetNoDataValue() is None
        vrt = gdal.BuildVRT("", files,
                            options=gdal.BuildVRTOptions(resampleAlg=resampling, addAlpha=alpha, callback=callback))
        if vrt is None: raise RuntimeError("无法拼接栅格；请检查各瓦片的波段和坐标系")
        from xml.etree import ElementTree
        tree = ElementTree.fromstring(vrt.GetMetadata('xml:VRT')[0])
        if alpha:
            # BuildVRT's generated alpha covers whole source rectangles by
            # default. Honor each source's internal mask as well as its bounds.
            alpha_band = tree.findall('VRTRasterBand')[-1]
            for source in alpha_band.findall('ComplexSource'):
                ElementTree.SubElement(source, 'UseMaskBand').text = 'true'
            vrt = gdal.Open(ElementTree.tostring(tree, encoding='unicode'))
        if len(files) > 1:
            # BuildVRT reports skipped incompatible inputs as warnings: reject them.
            included = {node.text for node in tree.iter('SourceFilename')}
            if len(included) != len(set(files)):
                raise ValueError("存在无法参与拼接的瓦片")
        temp = str(Path(folder)/"result.tif")
        options = dict(format="GTiff", resampleAlg=resampling, callback=callback,
                       creationOptions=["COMPRESS=LZW", "BIGTIFF=IF_SAFER"])
        if reference:
            ref = gdal.Open(reference)
            if ref is None or not ref.GetProjection(): raise ValueError("参考栅格无效或缺少坐标系")
            # Warp into a pre-created grid, preserving even a rotated affine transform.
            dst = gdal.GetDriverByName("GTiff").Create(temp, ref.RasterXSize, ref.RasterYSize,
                vrt.RasterCount, band.DataType, options=options['creationOptions'])
            dst.SetGeoTransform(ref.GetGeoTransform()); dst.SetProjection(ref.GetProjection())
            for i in range(1, vrt.RasterCount+1):
                source_band = vrt.GetRasterBand(i); target = dst.GetRasterBand(i)
                nodata = source_band.GetNoDataValue()
                if nodata is not None: target.SetNoDataValue(nodata); target.Fill(nodata)
                if source_band.GetColorTable(): target.SetColorTable(source_band.GetColorTable())
                target.SetDescription(source_band.GetDescription())
                target.SetMetadata(source_band.GetMetadata())
                target.SetColorInterpretation(source_band.GetColorInterpretation())
            result = gdal.Warp(dst, vrt, options=gdal.WarpOptions(resampleAlg=resampling, callback=callback))
            if not result: raise RuntimeError("参考网格对齐失败")
            dst.FlushCache(); dst = None
        else:
            if clip: options.update(outputBounds=bounds, outputBoundsSRS="EPSG:4326")
            result = gdal.Warp(temp, vrt, options=gdal.WarpOptions(**options))
            if result is None: raise RuntimeError("栅格输出失败")
            result.FlushCache(); result = None
        # Keep category names, units and palette from the source, not DEM defaults.
        dst = gdal.Open(temp, gdal.GA_Update)
        for i in range(1, first.RasterCount+1):
            src_band, target = first.GetRasterBand(i), dst.GetRasterBand(i)
            target.SetDescription(src_band.GetDescription()); target.SetMetadata(src_band.GetMetadata())
            target.SetUnitType(src_band.GetUnitType())
            if src_band.GetCategoryNames(): target.SetCategoryNames(src_band.GetCategoryNames())
            if src_band.GetColorTable(): target.SetColorTable(src_band.GetColorTable())
        dst.FlushCache(); dst = None; vrt = None; first = None
        if alpha:
            # Store coverage as an internal mask, preserving the original band
            # count and leaving genuine zero-valued data distinguishable.
            cleaned = str(Path(folder)/"masked.tif")
            previous = gdal.GetThreadLocalConfigOption("GDAL_TIFF_INTERNAL_MASK")
            gdal.SetThreadLocalConfigOption("GDAL_TIFF_INTERNAL_MASK", "YES")
            try:
                staged = gdal.Open(temp)
                result = gdal.Translate(cleaned, staged, options=gdal.TranslateOptions(
                    format="GTiff", bandList=list(range(1, staged.RasterCount)),
                    maskBand=staged.RasterCount, callback=callback,
                    creationOptions=["COMPRESS=LZW", "BIGTIFF=IF_SAFER"]))
                if result is None: raise RuntimeError("覆盖掩膜写入失败")
                result.FlushCache(); result = None; staged = None
            finally:
                gdal.SetThreadLocalConfigOption("GDAL_TIFF_INTERNAL_MASK", previous)
            temp = cleaned
        if cancel(): raise InterruptedError("已取消")
        Path(temp).rename(output)
        # Category names may be stored in PAM rather than the TIFF directory.
        for suffix in (".aux.xml", ".msk"):
            sidecar = Path(temp+suffix)
            if sidecar.exists(): sidecar.rename(Path(str(output)+suffix))
    return str(output)
