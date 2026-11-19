"""Independent QGIS plugin entry point."""
def classFactory(iface):
    from .plugin import Plugin
    return Plugin(iface)
