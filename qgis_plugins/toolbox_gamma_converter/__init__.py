"""QGIS 4.2 GAMMA file converter plugin entry point."""


def classFactory(iface):
    """Create the plugin instance required by QGIS."""
    from .plugin import ToolboxGammaConverterPlugin

    return ToolboxGammaConverterPlugin(iface)
