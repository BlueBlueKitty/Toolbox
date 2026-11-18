"""定点调试：Mask 写入是否落地 + 烧录命令是否进入图层撤销栈。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "qgis_plugins") not in sys.path:
    sys.path.insert(0, str(ROOT / "qgis_plugins"))

_APP = None


def init_qgis():
    global _APP
    from qgis.core import QgsApplication

    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def dump_stack(layer, tag: str) -> None:
    stack = layer.undoStack()
    texts = [stack.text(index) for index in range(stack.count())]
    print(f"  [{tag}] 栈深={stack.count()} 命令={texts} index={stack.index()}")


def main() -> int:
    init_qgis()
    from qgis.core import QgsFeature, QgsGeometry, QgsProject

    from toolbox_segmentation.adapters.annotation_layer import AnnotationLayer
    from toolbox_segmentation.adapters.burn import BurnController
    from toolbox_segmentation.adapters.mask_cache import MaskCache
    from toolbox_segmentation.core.label_store import LabelStore
    from toolbox_segmentation.core.project_io import pixel_geotransform

    project = QgsProject.instance()
    project.clear()
    height = width = 64
    geotransform = pixel_geotransform(height)
    labels = LabelStore().labels()

    cache = MaskCache(width, height, geotransform, None, name="分割Mask")
    annotation = AnnotationLayer()
    project.addMapLayer(cache.layer, False)
    project.addMapLayer(annotation.layer, False)
    cache.set_labels(labels)
    annotation.set_labels(labels)
    annotation.set_active_label(labels[0].id, labels)
    controller = BurnController(annotation, cache)
    print("图层就绪")

    print("\n--- A. Mask 写入是否落地 ---")
    cache.apply_patch((10, 10, 8, 8), np.full((8, 8), labels[0].id, dtype=np.uint16))
    print("  内存 mask 非零像素:", int((cache.mask != 0).sum()))
    rectangles = cache.flush()
    print("  flush 写入矩形数:", rectangles)
    provider = cache.layer.dataProvider()
    block = provider.block(1, cache.layer.extent(), width, height)
    values = np.frombuffer(block.data(), dtype=np.uint16).reshape(height, width)
    print("  provider 读回非零像素:", int((values != 0).sum()), " 唯一值:", np.unique(values)[:6])
    print("  band nodata:", provider.sourceNoDataValue(1))

    print("\n--- B. 新增要素是否烧录 + 入栈 ---")
    cache.apply_patch((0, 0, width, height), None)
    cache.flush()
    wkt = f"POLYGON((10 54, 30 54, 30 34, 10 34, 10 54))"
    annotation.layer.startEditing()
    annotation.layer.beginEditCommand("画一个面")
    feature = QgsFeature(annotation.layer.fields())
    feature.setGeometry(QgsGeometry.fromWkt(wkt))
    feature.setAttribute(annotation.layer.fields().indexOf("label_id"), labels[0].id)
    annotation.layer.addFeature(feature)
    annotation.layer.endEditCommand()
    feature_id = max((item.id() for item in annotation.layer.getFeatures()), default=-1)
    print("  fid:", feature_id, " 要素数:", annotation.layer.featureCount())
    print("  内存 mask 非零像素:", int((cache.mask != 0).sum()))
    dump_stack(annotation.layer, "烧录后")

    print("\n--- C. 撤销一步 ---")
    annotation.layer.undoStack().undo()
    print("  内存 mask 非零像素:", int((cache.mask != 0).sum()), " 要素数:", annotation.layer.featureCount())
    dump_stack(annotation.layer, "undo#1")
    annotation.layer.undoStack().undo()
    print("  内存 mask 非零像素:", int((cache.mask != 0).sum()), " 要素数:", annotation.layer.featureCount())
    dump_stack(annotation.layer, "undo#2")

    print("\n--- D. 关闭 GDAL 句柄后再写一次（对照） ---")
    cache2 = MaskCache(width, height, geotransform, None, name="对照Mask")
    cache2._dataset = None  # 关闭句柄
    cache2.apply_patch((5, 5, 6, 6), np.full((6, 6), 3, dtype=np.uint16))
    cache2.flush()
    block = cache2.provider.block(1, cache2.layer.extent(), width, height)
    values = np.frombuffer(block.data(), dtype=np.uint16).reshape(height, width)
    print("  对照图层 provider 读回非零像素:", int((values != 0).sum()))

    project.clear()
    return 0


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.exit(main())
