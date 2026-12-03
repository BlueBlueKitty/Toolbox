"""Contracts for clipping local vector products."""
from pathlib import Path
import sys
from osgeo import ogr, osr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qgis_plugins'))
from toolbox_raster_acquisition.core.vector import VECTOR_SOURCES, clip_vector


def test_grit_clips_lines_preserving_direction_and_fields(tmp_path):
    path = str(tmp_path / 'source.gpkg')
    ds = ogr.GetDriverByName('GPKG').CreateDataSource(path)
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326)
    layer = ds.CreateLayer('lines', srs, ogr.wkbLineString)
    layer.CreateField(ogr.FieldDefn('global_id', ogr.OFTInteger))
    f = ogr.Feature(layer.GetLayerDefn()); f.SetField('global_id', 42)
    f.SetGeometry(ogr.CreateGeometryFromWkt('LINESTRING (-1 0.5, 2 0.5)')); layer.CreateFeature(f)
    ds.CreateLayer('nodes', srs, ogr.wkbPoint)
    f = layer = ds = None
    output = str(tmp_path / 'result.gpkg')
    clip_vector(VECTOR_SOURCES[0], path, output, (0, 0, 1, 1))
    ds = ogr.Open(output); assert ds.GetLayerCount() == 1
    layer = ds.GetLayer(0); f = layer.GetNextFeature()
    assert f.GetField('global_id') == 42
    assert f.GetGeometryRef().GetPoints() == [(0.0, 0.5), (1.0, 0.5)]
    f = layer = ds = None


def test_projected_polygon_clipped_in_wgs84(tmp_path):
    path = str(tmp_path / 'source.gpkg')
    ds = ogr.GetDriverByName('GPKG').CreateDataSource(path)
    srs = osr.SpatialReference(); srs.ImportFromEPSG(3395)
    layer = ds.CreateLayer('coast', srs, ogr.wkbPolygon)
    f = ogr.Feature(layer.GetLayerDefn())
    f.SetGeometry(ogr.CreateGeometryFromWkt('POLYGON ((-200000 -200000,200000 -200000,200000 200000,-200000 200000,-200000 -200000))'))
    layer.CreateFeature(f); f = layer = ds = None
    output = str(tmp_path / 'coast.gpkg')
    clip_vector(VECTOR_SOURCES[2], path, output, (0, 0, 1, 1))
    ds = ogr.Open(output); layer = ds.GetLayer(0); f = layer.GetNextFeature()
    assert layer.GetSpatialRef().GetAuthorityCode(None) == '4326'
    assert ogr.GT_Flatten(layer.GetGeomType()) == ogr.wkbMultiPolygon
    assert all(abs(a-b) < 1e-7 for a, b in zip(f.GetGeometryRef().GetEnvelope(), (0, 1, 0, 1)))
    f = layer = ds = None


def test_shapefile_spatial_index_created_and_reused(tmp_path):
    path = str(tmp_path / 'coast.shp')
    ds = ogr.GetDriverByName('ESRI Shapefile').CreateDataSource(path)
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326)
    layer = ds.CreateLayer('coast', srs, ogr.wkbPolygon)
    f = ogr.Feature(layer.GetLayerDefn())
    f.SetGeometry(ogr.CreateGeometryFromWkt('POLYGON ((-1 -1,2 -1,2 2,-1 2,-1 -1))'))
    layer.CreateFeature(f); f = layer = ds = None
    for index in range(2):
        clip_vector(VECTOR_SOURCES[1], path, str(tmp_path / f'result{index}.gpkg'), (0, 0, 1, 1))
        assert (tmp_path / 'coast.qix').is_file()
    ds = ogr.Open(path); layer = ds.GetLayer(0)
    assert layer.TestCapability(ogr.OLCFastSpatialFilter)
    layer = ds = None
