"""Toolbox 图像分割 QGIS 插件。

与同仓库的 GAMMA 转换插件完全独立：各自的菜单、工具条、设置文件与打包产物，
两者之间不做任何跨插件 import（由 tests/test_qgis_segmentation_ui_contract.py 强制）。
"""

#: 插件版本。改代码后请用 Plugin Reloader 重载或重启 QGIS ——
#: QGIS 报错时会按**磁盘上的新文件**显示行号，而实际执行的是**已加载的旧模块**，
#: 于是会出现"行号对不上、异常来自别的对象"的迷惑现象（真机踩过）。
#: 初始化成功时的消息栏提示里会带上这个版本号，便于确认加载的是哪一版。
__version__ = "0.15.0"


def classFactory(iface):
    """QGIS 插件入口。"""
    from .plugin import ToolboxSegmentationPlugin

    return ToolboxSegmentationPlugin(iface)
