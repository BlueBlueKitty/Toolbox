"""Read-only checks of all seven local product variants, with tiny crop outputs.

Run with Toolbox's GDAL Python. Source catalogs are never changed.
"""
from pathlib import Path
import argparse
import json
import sys
import tempfile
import numpy as np
from osgeo import gdal

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'qgis_plugins'))
from toolbox_raster_acquisition.core.sources import SOURCES,collect
from toolbox_raster_acquisition.core.processing import acquire


def run(root, output):
    output.mkdir(parents=True,exist_ok=True)
    rows=[]
    # Degree boundaries near Wuhan exercise 4-way seams for most products.
    bounds=(113.9995,29.9995,114.0005,30.0005)
    for source in SOURCES:
        result=collect(source,str(root/source.folder),bounds)
        assert not result['missing'],result
        with tempfile.TemporaryDirectory(prefix=source.key+'_',dir=output) as folder:
            path=Path(folder)/'crop.tif'
            acquire(result['files'],path,bounds,resampling=source.resampling)
            ds=gdal.Open(str(path));band=ds.GetRasterBand(1)
            assert ds.RasterCount==1,'coverage must not add a data band'
            data=band.ReadAsArray();mask=band.GetMaskBand().ReadAsArray()
            assert np.any(mask!=0),'real crop should include valid coverage'
            if source.key=='worldcover': assert set(np.unique(data[mask!=0])) <= {0,10,20,30,40,50,60,70,80,90,95,100}
            if source.key=='wsf': assert set(np.unique(data[mask!=0])) <= {0,255}
            row=dict(source=source.key,tiles=len(result['files']),shape=[ds.RasterYSize,ds.RasterXSize],
                     bands=ds.RasterCount,nodata=band.GetNoDataValue(),dtype=gdal.GetDataTypeName(band.DataType),
                     values=np.unique(data).tolist(),valid_pixels=int(np.count_nonzero(mask)))
            band=None;ds=None
        rows.append(row); print(json.dumps(row,ensure_ascii=False),flush=True)
    (output/'validation.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    return rows


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('D:/Global_Data'))
    parser.add_argument('--output',type=Path,default=ROOT/'.scratch/raster-tools/real')
    args=parser.parse_args();gdal.UseExceptions();run(args.root,args.output)
