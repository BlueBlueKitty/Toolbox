"""Numerical and file-contract tests for the three independent raster plugins."""
from pathlib import Path
import sys
import zipfile
import numpy as np
import pytest
from osgeo import gdal, ogr, osr

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"qgis_plugins"))
from toolbox_local_analysis.core.analysis import region, profile, component, Cancelled
from toolbox_tiff_boundary.core.boundary import footprint, export_boundary
from toolbox_raster_acquisition.core.sources import SOURCES, collect, expected_cells, tile_path
from toolbox_raster_acquisition.core.processing import acquire,publish_output
from toolbox_raster_acquisition.core.online import download

gdal.UseExceptions()
ogr.UseExceptions()


@pytest.mark.parametrize('key,x,y,name',[
    ('srtm',-123,-3,'S03W123.SRTMGL1.hgt.zip'),
    ('dem_2021_2',112,27,'Copernicus_DSM_COG_10_N27_00_E112_00_DEM/Copernicus_DSM_COG_10_N27_00_E112_00_DEM.tif'),
    ('dem_2024_1',-6,-1,'Copernicus_DSM_COG_10_S01_00_W006_00_DEM/Copernicus_DSM_COG_10_S01_00_W006_00_DEM.tif'),
    ('hand',0,0,'Copernicus_DSM_COG_10_N00_00_E000_00_HAND.tif'),
    ('worldcover',-123,-3,'ESA_WorldCover_10m_2020_v100_S03W123_Map.tif'),
    ('jrc',-10,-30,'occurrence_10W_20S_v1_5_2024.tif'),
    ('jrc',0,-10,'occurrence_0E_0N_v1_5_2024.tif'),
    ('wsf',-2,-42,'WSF2019_v1_-2_-42.tif'),
])
def test_direct_tile_paths_match_reference_locator(key,x,y,name):
    source=next(s for s in SOURCES if s.key==key)
    assert tile_path(source,Path('catalog'),x,y)==Path('catalog')/name


def test_collect_never_enumerates_directories(tmp_path):
    from unittest.mock import patch
    source=next(s for s in SOURCES if s.key=='wsf')
    raster(tmp_path/'WSF2019_v1_0_0.tif',np.ones((4,4)),gt=(0,.5,0,2,0,-.5))
    with patch('os.walk',side_effect=AssertionError('no directory walks')),patch('os.scandir',side_effect=AssertionError('no scans')),patch.object(Path,'glob',side_effect=AssertionError('no glob')),patch.object(Path,'rglob',side_effect=AssertionError('no recursive glob')):
        result=collect(source,str(tmp_path),(0,0,2,2))
    assert len(result['files'])==1 and not result['missing']
    assert expected_cells(source,(0,0,2,2))==[(0,0)]


def test_output_replacement_commits_data_and_sidecars(tmp_path):
    staged=tmp_path/'new.tif';output=tmp_path/'out.tif'
    staged.write_bytes(b'new');output.write_bytes(b'old')
    Path(str(output)+'.aux.xml').write_text('old metadata')
    Path(str(output)+'.ovr').write_bytes(b'old overviews')
    Path(str(staged)+'.msk').write_bytes(b'new mask')
    with pytest.raises(FileExistsError):publish_output(staged,output)
    assert output.read_bytes()==b'old'
    publish_output(staged,output,overwrite=True)
    assert output.read_bytes()==b'new'
    assert Path(str(output)+'.msk').read_bytes()==b'new mask'
    assert not Path(str(output)+'.aux.xml').exists()
    assert not Path(str(output)+'.ovr').exists()


def test_failed_output_replacement_rolls_back(tmp_path,monkeypatch):
    import os
    staged=tmp_path/'new.tif';output=tmp_path/'out.tif'
    staged.write_bytes(b'new');output.write_bytes(b'old')
    Path(str(output)+'.aux.xml').write_text('old metadata')
    mask=Path(str(staged)+'.msk');mask.write_bytes(b'new mask')
    replace=os.replace
    def fail_mask(source,target):
        if Path(source)==mask:raise PermissionError('simulated publication failure')
        return replace(source,target)
    monkeypatch.setattr(os,'replace',fail_mask)
    with pytest.raises(PermissionError):publish_output(staged,output,overwrite=True)
    assert output.read_bytes()==b'old'
    assert Path(str(output)+'.aux.xml').read_text()=='old metadata'
    assert not Path(str(output)+'.msk').exists()
    assert not list(tmp_path.glob('toolbox_replace_*'))


def raster(path, values=None, gt=(0, 1, 0, 4, 0, -1), nodata=-9999, dtype=gdal.GDT_Float32):
    if values is None: values = np.arange(16, dtype=float).reshape(4, 4)
    if values.ndim == 2: values = values[None, ...]
    ds = gdal.GetDriverByName("GTiff").Create(str(path), values.shape[2], values.shape[1], values.shape[0], dtype)
    ds.SetGeoTransform(gt)
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326); ds.SetProjection(srs.ExportToWkt())
    for i, array in enumerate(values, 1):
        band = ds.GetRasterBand(i); band.WriteArray(array)
        if nodata is not None: band.SetNoDataValue(nodata)
    ds = None
    return str(path)


def test_region_native_pixels_masks_bands_and_outside(tmp_path):
    data = np.arange(16, dtype=float).reshape(4, 4); data[0, 0] = -9999; data[0, 1] = np.nan
    path = raster(tmp_path/'test.tif', np.stack([data, np.ones((4, 4))*5]))
    result = region(path, [1, 2], 'POLYGON ((0 4, 4 4, 4 0, 0 0, 0 4))')
    assert result[0]['stats']['count'] == 14
    assert result[0]['stats']['mean'] == pytest.approx(np.arange(2,16).mean())
    assert result[1]['stats']['std'] == 0
    assert np.isfinite(result[1]['histogram'][1]).all()
    with pytest.raises(ValueError): region(path, [1], 'POLYGON ((10 4, 12 4, 12 0, 10 0, 10 4))')
    with pytest.raises(Cancelled): region(path, [1], 'POLYGON ((0 4, 4 4, 4 0, 0 0, 0 4))', cancel=lambda: True)


@pytest.mark.parametrize('mode,expected', [('amplitude',5), ('intensity',25), ('real',3), ('imaginary',4), ('phase',np.angle(3+4j))])
def test_complex_and_real_products(mode, expected, tmp_path):
    assert component(np.array([3+4j]), mode)[0] == pytest.approx(expected)
    assert component(np.array([-12.]), mode)[0] == -12
    path = raster(tmp_path/'complex.tif', np.full((4,4),3+4j), dtype=gdal.GDT_CFloat32, nodata=None)
    result = region(path, [1], 'POLYGON ((0 4,4 4,4 0,0 0,0 4))', mode)
    assert result[0]['stats']['mean'] == pytest.approx(expected)


def test_rotated_pixel_center_and_profile(tmp_path):
    path = raster(tmp_path/'rotated.tif', gt=(10, 1, .2, 20, .1, -1))
    points, _ = footprint(path)
    ring = ','.join(f'{x} {y}' for x,y in points)
    assert region(path,[1],f'POLYGON (({ring}))')[0]['stats']['count'] == 16
    result = profile(path,[1],[(10.6,19.55),(13.6,19.85)])
    assert np.array_equal(result['bands'][0]['values'],[0,1,2,3])
    assert np.all(np.diff(result['distance']) > 0)


def test_subpixel_region_uses_center(tmp_path):
    path = raster(tmp_path/'test.tif')
    assert region(path,[1],'POLYGON ((0 4,.4 4,.4 3.6,0 3.6,0 4))')[0]['stats']['count'] == 0


@pytest.mark.parametrize('suffix',['.gpkg','.shp','.kml','.kmz'])
def test_boundary_formats_and_existing(tmp_path,suffix):
    path = raster(tmp_path/'rotated.tif',gt=(10,1,.2,20,.1,-1))
    points,_=footprint(path)
    assert points[1] == pytest.approx((14,20.4))
    assert points[2] == pytest.approx((14.8,16.4))
    output=tmp_path/('out'+suffix)
    export_boundary(path,output)
    if suffix=='.kmz':
        with zipfile.ZipFile(output) as zf: zf.extract('doc.kml',tmp_path)
        vector=ogr.Open(str(tmp_path/'doc.kml'))
    else: vector=ogr.Open(str(output))
    assert vector.GetLayer(0).GetFeatureCount()==1
    with pytest.raises(FileExistsError): export_boundary(path,output)


def test_boundary_rejects_missing_crs(tmp_path):
    path=tmp_path/'raw.tif'; ds=gdal.GetDriverByName('GTiff').Create(str(path),2,2,1); ds=None
    with pytest.raises(ValueError): footprint(path)


def test_catalog_and_negative_tiles(tmp_path):
    source=next(s for s in SOURCES if s.key=='wsf')
    assert expected_cells(source,(-2,-2,0,0))==[(-2,-2)]
    raster(tmp_path/'WSF2019_v1_-2_-2.tif',np.ones((4,4)),gt=(-2,.5,0,0,0,-.5))
    result=collect(source,str(tmp_path),(-1.5,-1.5,-.5,-.5))
    assert len(result['files'])==1 and not result['missing']
    result=collect(source,str(tmp_path),(-2,-2,2,0))
    assert len(result['missing'])==1


def test_jrc_upper_left_and_worldcover_duplicates(tmp_path):
    source=next(s for s in SOURCES if s.key=='jrc')
    raster(tmp_path/'occurrence_10W_0N_v1_5_2024.tif',np.ones((4,4)),gt=(-10,2.5,0,0,0,-2.5))
    result=collect(source,str(tmp_path),(-9,-9,-8,-8))
    assert not result['missing']


def test_mosaic_clip_categories_nodata_and_reference(tmp_path):
    a=raster(tmp_path/'a.tif', np.full((4,4),10),gt=(0,.25,0,1,0,-.25),nodata=255,dtype=gdal.GDT_Byte)
    b=raster(tmp_path/'b.tif', np.full((4,4),20),gt=(1,.25,0,1,0,-.25),nodata=255,dtype=gdal.GDT_Byte)
    out=tmp_path/'out.tif'; acquire([a,b],out,(.5,0,1.5,1),resampling='near')
    ds=gdal.Open(str(out)); assert set(np.unique(ds.ReadAsArray()))=={10,20}; assert ds.GetRasterBand(1).GetNoDataValue()==255
    assert ds.GetRasterBand(1).DataType==gdal.GDT_Byte
    ds=None
    ref=raster(tmp_path/'ref.tif',gt=(.1,.2,.03,.9,.01,-.2))
    aligned=tmp_path/'aligned.tif'; acquire([a,b],aligned,(0,0,2,1),reference=ref,resampling='near')
    ds=gdal.Open(str(aligned)); reference=gdal.Open(ref)
    assert ds.GetGeoTransform()==reference.GetGeoTransform()
    assert ds.GetProjection()==reference.GetProjection()
    assert ds.RasterXSize==reference.RasterXSize and ds.RasterYSize==reference.RasterYSize


def test_cancel_leaves_no_output(tmp_path):
    path=raster(tmp_path/'a.tif'); out=tmp_path/'out.tif'
    with pytest.raises(InterruptedError): acquire([path],out,(0,0,4,4),cancel=lambda:True)
    assert not out.exists()


@pytest.mark.parametrize('aligned',[False,True])
def test_missing_coverage_uses_mask_without_inventing_nodata(tmp_path,aligned):
    source=raster(tmp_path/'zero.tif', np.zeros((4,4)),gt=(0,.25,0,1,0,-.25),nodata=None,dtype=gdal.GDT_Byte)
    out=tmp_path/'masked.tif'
    reference=raster(tmp_path/'reference.tif',np.zeros((4,8)),gt=(0,.25,0,1,0,-.25)) if aligned else None
    acquire([source],out,(0,0,2,1),reference=reference)
    ds=gdal.Open(str(out)); band=ds.GetRasterBand(1)
    assert ds.RasterCount==1 and band.GetNoDataValue() is None
    assert np.all(band.ReadAsArray()==0)
    mask=band.GetMaskBand().ReadAsArray()
    assert np.all(mask[:,:4]==255) and np.all(mask[:,4:]==0)
    assert not Path(str(out)+'.msk').exists()


def test_category_names_and_palette_survive(tmp_path):
    source=raster(tmp_path/'classes.tif',np.full((4,4),10),nodata=255,dtype=gdal.GDT_Byte)
    ds=gdal.Open(source,gdal.GA_Update); ds.GetMetadata(); band=ds.GetRasterBand(1)
    names=['']*11; names[10]='Trees'; band.SetCategoryNames(names)
    palette=gdal.ColorTable(); palette.SetColorEntry(10,(0,128,0,255)); band.SetColorTable(palette)
    ds=None
    out=tmp_path/'out.tif'; acquire([source],out,(0,0,4,4))
    ds=gdal.Open(str(out)); ds.GetMetadata(); band=ds.GetRasterBand(1)
    assert band.GetCategoryNames()[10]=='Trees'
    assert band.GetColorTable().GetColorEntry(10)==(0,128,0,255)


@pytest.mark.parametrize('nodata',[None,255])
def test_source_mask_survives_without_nodata(tmp_path,nodata):
    source=raster(tmp_path/'masked_source.tif',np.full((4,4),7),nodata=nodata,dtype=gdal.GDT_Byte)
    ds=gdal.Open(source,gdal.GA_Update);band=ds.GetRasterBand(1)
    band.CreateMaskBand(gdal.GMF_PER_DATASET)
    mask=np.full((4,4),255,dtype=np.uint8);mask[1,1]=0
    band.GetMaskBand().WriteArray(mask);ds=None
    out=tmp_path/'out.tif';acquire([source],out,(0,0,4,4))
    ds=gdal.Open(str(out));assert ds.GetRasterBand(1).GetMaskBand().ReadAsArray()[1,1]==0


def test_mid_operation_cancel_cleans_staging(tmp_path):
    path=raster(tmp_path/'large.tif',np.ones((1024,1024)),gt=(0,1/1024,0,1,0,-1/1024))
    calls=[]
    def cancel(): calls.append(1);return len(calls)>8
    out=tmp_path/'cancelled.tif'
    with pytest.raises(Exception): acquire([path],out,(0,0,1,1),cancel=cancel)
    assert not out.exists()
    assert not list(tmp_path.glob('toolbox_acquisition_*'))


def test_genuine_gamma_vrt_sampling(tmp_path):
    import struct
    from toolbox_gamma_converter.core import GammaRasterSpec,write_gamma_vrt
    binary=tmp_path/'sample.int'; binary.write_bytes(struct.pack('>8f',3,4,0,2,1,0,0,0))
    vrt=write_gamma_vrt(GammaRasterSpec(binary,width=2,height=2,data_format='cpxfloat32'))
    result=region(str(vrt),[1],'POLYGON ((0 0,2 0,2 -2,0 -2,0 0))')
    assert result[0]['stats']['count']==4
    assert result[0]['stats']['mean']==2
    line=profile(str(vrt),[1],[(.5,-.5),(1.5,-.5)])
    assert np.array_equal(line['bands'][0]['values'],[5,2])


def test_reused_gamma_geolocation_matches_converter():
    from toolbox_gamma_converter.core import compute_slc_footprint as original
    from toolbox_raster_acquisition.core.gamma import compute_slc_footprint
    sample=Path(__file__).resolve().parents[1]/'test/gamma/时序复数文件/20170712-20170805.int.flt.par'
    if not sample.is_file(): pytest.skip('real GAMMA fixture is absent')
    assert compute_slc_footprint(sample).corners==original(sample).corners


class Response:
    def __init__(self,code,data=b''): self.status_code=code; self.data=data; self.headers={}
    def __enter__(self): return self
    def __exit__(self,*_): pass
    def iter_content(self,*_): yield self.data


class Session:
    def __init__(self,response): self.response=response
    def get(self,*args,**kwargs): return self.response


@pytest.mark.parametrize('code',[401,403,429,500])
def test_online_error_cleanup(tmp_path,code):
    out=tmp_path/'download.tif'
    with pytest.raises(RuntimeError): download('COP30','secret',(0,0,1,1),out,session=Session(Response(code)))
    assert not out.exists()


def test_online_success_and_invalid_response(tmp_path):
    source=raster(tmp_path/'source.tif'); out=tmp_path/'download.tif'
    download('COP30','secret',(0,0,1,1),out,session=Session(Response(200,Path(source).read_bytes())))
    assert out.exists()
    out.unlink()
    with pytest.raises(Exception): download('COP30','secret',(0,0,1,1),out,session=Session(Response(200,b'not a raster')))
    assert not out.exists()


@pytest.mark.parametrize('known_length',[False,True])
def test_online_reports_transfer_without_requiring_content_length(tmp_path,known_length):
    source=raster(tmp_path/'source.tif');data=Path(source).read_bytes()
    response=Response(200,data)
    if known_length:response.headers['content-length']=str(len(data))
    response.iter_content=lambda *_: iter((data[:100],b'',data[100:]))
    updates=[]
    download('COP30','secret',(0,0,1,1),tmp_path/'download.tif',
             session=Session(response),transfer=lambda received,total:updates.append((received,total)))
    assert updates==[(100,len(data) if known_length else 0),(len(data),len(data) if known_length else 0)]
