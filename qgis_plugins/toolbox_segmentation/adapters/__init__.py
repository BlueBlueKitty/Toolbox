"""QGIS 适配层：把核心层的像素语义接到 QGIS 的图层/画布/撤销栈上。

本层允许 import ``qgis``，但**不允许** import ``cv2``/``shapely``/``PIL``/``PySide6``
（由 tests/test_qgis_segmentation_ui_contract.py 强制）。
"""

from .annotation_layer import AnnotationLayer
from .burn import BurnController
from .mask_cache import MaskCache
from .undo import MaskPatchCommand, push_patches

__all__ = [
    "AnnotationLayer",
    "BurnController",
    "MaskCache",
    "MaskPatchCommand",
    "push_patches",
]
