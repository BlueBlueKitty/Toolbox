"""插件界面层（Dock 面板等）。只允许依赖 QGIS/PyQt，不允许引入 cv2/shapely/PIL。"""

from .label_panel import LabelPanel

__all__ = ["LabelPanel"]
