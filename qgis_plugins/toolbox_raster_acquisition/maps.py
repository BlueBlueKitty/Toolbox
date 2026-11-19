"""Native QGIS XYZ basemaps and extent conversion."""
from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
                       QgsProject, QgsRasterLayer)

BASEMAPS = {
    "OpenStreetMap": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", "© OpenStreetMap contributors"),
}



def is_basemap(layer):
    """Exclude plugin basemaps and other XYZ tiles from research-area sources."""
    return bool(layer.customProperty("toolbox/basemap")) or (
        layer.providerType() == "wms" and "type=xyz" in layer.source().lower())


def add_basemap(name):
    project = QgsProject.instance()
    # Remove basemaps previously owned by this plugin which are no longer offered.
    for layer in list(project.mapLayers().values()):
        owned=layer.customProperty("toolbox/basemap")
        if owned and owned not in BASEMAPS:project.removeMapLayer(layer.id())
    url, attribution = BASEMAPS[name]
    from urllib.parse import quote, parse_qs
    uri="type=xyz&zmin=0&zmax=19&url="+quote(url,safe=":/")
    for layer in project.mapLayers().values():
        current_url=parse_qs(layer.source()).get('url',[''])[0] if layer.providerType()=='wms' else ''
        if layer.customProperty("toolbox/basemap") == name or current_url == url:
            if current_url != url:layer.setDataSource(uri,name,"wms")
            layer.setCustomProperty("toolbox/basemap",name)
            node=project.layerTreeRoot().findLayer(layer.id())
            if node:node.setItemVisibilityChecked(True)
            return layer
    layer = QgsRasterLayer(uri, name, "wms")
    if not layer.isValid(): raise RuntimeError("无法创建 XYZ 底图")
    layer.setCustomProperty("toolbox/basemap", name)
    metadata = layer.metadata(); metadata.setRights([attribution]); layer.setMetadata(metadata)
    project.addMapLayer(layer, False)
    project.layerTreeRoot().addLayer(layer)
    return layer


def geometry_bounds(geometry, crs):
    if not crs.isValid(): raise ValueError("范围图层缺少坐标系")
    geometry = QgsGeometry(geometry).densifyByCount(32)
    geometry.transform(QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()))
    box = geometry.boundingBox()
    return box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum()
