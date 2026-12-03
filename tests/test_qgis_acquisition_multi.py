from pathlib import Path
import sys
import zipfile
import pytest
import numpy as np
from osgeo import gdal, osr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qgis_plugins'))
from toolbox_raster_acquisition.core.multisource import cells, collect_multi
from toolbox_raster_acquisition.core.processing import acquire, publish_outputs


@pytest.mark.parametrize('bounds,expected', [
    ((4.2, 60, 4.3, 61), [(4, 60, 2)]),
    ((-26.8, -60, -26.2, -59), [(-27, -60, 1)]),
    ((.1, -80, .2, -79), [(0, -80, 2)]),
    ((12.1, 80, 12.2, 81), [(12, 80, 4)]),
    ((-1.5, -81, -.5, -80), [(-4, -81, 4)]),
])
def test_tandem_cells_at_latitude_boundaries(bounds, expected):
    assert list(cells('edem', bounds)) == expected


def test_multi_publication_rolls_back_all_outputs(tmp_path, monkeypatch):
    import os
    staged = {}; outputs = {}
    for key in ('a', 'b'):
        staged[key] = tmp_path / ('new_' + key); staged[key].write_bytes(b'new')
        outputs[key] = tmp_path / key; outputs[key].write_bytes(b'old')
    replace = os.replace
    def fail(source, target):
        if Path(source) == staged['b']: raise PermissionError('simulated failure')
        return replace(source, target)
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(PermissionError): publish_outputs(staged, outputs, overwrite=True)
    assert all(path.read_bytes() == b'old' for path in outputs.values())


def test_edem_zip_and_two_band_lcm(tmp_path):
    for folder in ('EDEM', 'EDM', 'LCM'): (tmp_path / folder).mkdir()
    base = 'TDM1_EDEM_10_N00E006'
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326)
    def create(path, bands):
        ds = gdal.GetDriverByName('GTiff').Create(str(path), 4, 4, bands, gdal.GDT_Byte)
        ds.SetGeoTransform((6, .25, 0, 1, 0, -.25)); ds.SetProjection(srs.ExportToWkt())
        for i in range(1, bands+1): ds.GetRasterBand(i).WriteArray(np.full((4, 4), i, dtype=np.uint8))
        ds = None
    edem = tmp_path / (base + '_EDEM_EGM.tif'); create(edem, 1)
    with zipfile.ZipFile(tmp_path / 'EDEM' / (base + '_V01_C.zip'), 'w') as archive:
        archive.write(edem, 'product/EDEM/' + edem.name)
    create(tmp_path / 'EDM' / (base + '_EDM.tif'), 1)
    create(tmp_path / 'LCM' / (base + '_LCM.tif'), 2)
    result = collect_multi('edem', str(tmp_path), (6.1, .1, 6.9, .9))
    assert not result['missing'] and result['files']['EDEM'][0].startswith('/vsizip/')
    out = tmp_path / 'out.tif'
    acquire(result['files']['LCM'], out, (6.1, .1, 6.9, .9), resampling='near')
    ds = gdal.Open(str(out))
    assert ds.RasterCount == 2 and set(np.unique(ds.ReadAsArray())) == {1, 2}
