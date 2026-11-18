"""图像分割插件核心层（纯 Python + numpy / osgeo，零 Qt、零 qgis）。

设计约束（由 `tests/test_qgis_segmentation_ui_contract.py` 强制）：

* 本包内**不允许**出现 `qgis`、`PyQt`、`PySide6`、`cv2`、`shapely`、`PIL` 的 import；
* 因此核心层既能在项目 `.venv`（numpy 1.26 + cv2 + osgeo + PySide6）里单测，
  也能在 QGIS 4.x（numpy 2.x + osgeo，无 cv2）里运行；
* 坐标系约定：**像素坐标**（x = 列、y = 行，y 向下），Mask 是 ``uint16[H, W]`` 标签栅格，
  0 表示背景。
"""

from .commands import (
    BatchCommand,
    CommandStack,
    DeleteAnnotationCommand,
    AddAnnotationCommand,
    MaskPatchCommand,
    UpdateGeometryCommand,
    UpdateLabelAssignmentCommand,
)
from .geometry import (
    affected_bbox_from_records,
    bbox_intersects,
    colorize_mask,
    ensure_closed,
    merge_mask_bbox,
    rectangle_to_polygon,
    refresh_record_metadata,
)
from .label_store import DEFAULT_LABELS, LabelStore
from .mask_ops import (
    component_mask_at,
    connected_components,
    ensure_mask_shape,
    fill_all_holes,
    fill_small_holes,
)
from .models import (
    AnnotationRecord,
    LabelClass,
    MagicWandParams,
    MaskPatch,
)

__all__ = [
    "AddAnnotationCommand",
    "AnnotationRecord",
    "BatchCommand",
    "CommandStack",
    "DEFAULT_LABELS",
    "DeleteAnnotationCommand",
    "LabelClass",
    "LabelStore",
    "MagicWandParams",
    "MaskPatch",
    "MaskPatchCommand",
    "UpdateGeometryCommand",
    "UpdateLabelAssignmentCommand",
    "affected_bbox_from_records",
    "bbox_intersects",
    "colorize_mask",
    "component_mask_at",
    "connected_components",
    "ensure_closed",
    "ensure_mask_shape",
    "fill_all_holes",
    "fill_small_holes",
    "merge_mask_bbox",
    "rectangle_to_polygon",
    "refresh_record_metadata",
]
