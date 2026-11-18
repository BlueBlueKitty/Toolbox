"""Phase 0 Spike 1：QGIS 原生撤销栈能否承载插件自定义命令。

验证点：
1. QgsMapLayer.undoStack() 在 Python 里可访问，且与矢量编辑命令是同一条栈；
2. 自定义 QUndoCommand 可以 push 进去，并且能与原生编辑命令按 LIFO 顺序交错撤销；
3. **commitChanges() 之后栈是否被清空**（决定"像素命令挂在图层栈上"是否可持续）；
4. 插件自建撤销按钮所需的 canUndo/canRedo 信号是否可用。

用法：E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\spike_undo.py
"""

from __future__ import annotations

import sys

from qgis.core import (
    QgsApplication,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsVectorLayer,
)
from qgis.PyQt.QtGui import QUndoCommand  # Qt6 起 QUndoCommand 从 QtWidgets 移到 QtGui


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


_APP = None


def init_qgis():
    """创建并长期持有 QgsApplication（必须保留引用，否则会被 GC 回收）。"""
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def square(x0: float, y0: float, size: float) -> QgsGeometry:
    return QgsGeometry.fromPolygonXY(
        [
            [
                QgsPointXY(x0, y0),
                QgsPointXY(x0 + size, y0),
                QgsPointXY(x0 + size, y0 + size),
                QgsPointXY(x0, y0 + size),
                QgsPointXY(x0, y0),
            ]
        ]
    )


class MaskPatchCommand(QUndoCommand):
    """代表"一次 Mask 像素补丁"的插件命令（这里用日志代替真实像素写入）。"""

    def __init__(self, log: list[str], tag: str):
        super().__init__(f"Mask 补丁 {tag}")
        self.log = log
        self.tag = tag

    def undo(self) -> None:
        self.log.append(f"undo:{self.tag}")

    def redo(self) -> None:
        self.log.append(f"redo:{self.tag}")


def main() -> int:
    init_qgis()
    failures: list[str] = []

    banner("1. 图层与撤销栈")
    layer = QgsVectorLayer(
        "Polygon?crs=EPSG:3857&field=label_id:integer", "anno", "memory"
    )
    print("  layer.isValid():", layer.isValid())
    stack = layer.undoStack()
    print("  undoStack() 可用 :", stack is not None)
    print("  undoStack 稳定   :", stack is layer.undoStack())
    if stack is None:
        print("  FAIL: 拿不到 undoStack()")
        return 1

    banner("2. 原生编辑命令入栈")
    layer.startEditing()
    layer.beginEditCommand("画一个面")
    feature = QgsFeature(layer.fields())
    feature.setGeometry(square(0.0, 0.0, 10.0))
    feature["label_id"] = 3
    ok = layer.addFeature(feature)
    layer.endEditCommand()
    print("  addFeature:", ok, " featureCount:", layer.featureCount())
    print("  栈深度    :", stack.count(), " canUndo:", stack.canUndo())
    if stack.count() < 1:
        failures.append("原生编辑命令没有进入 undoStack")

    banner("3. 自定义 QUndoCommand 与原生命令共用一条栈")
    log: list[str] = []
    push_signals: list[str] = []
    stack.canUndoChanged.connect(lambda value: push_signals.append(f"canUndo={value}"))
    stack.indexChanged.connect(lambda value: push_signals.append(f"index={value}"))

    stack.push(MaskPatchCommand(log, "A"))
    print("  push() 后 log      :", log, "(Qt 语义：push 会调用 redo)")
    print("  栈深度             :", stack.count())
    stack.push(MaskPatchCommand(log, "B"))
    print("  再 push 一个后深度 :", stack.count())
    print("  信号记录           :", push_signals[:6])

    print("  --- 依次 undo ---")
    stack.undo()
    print("  undo#1 后 log      :", log)
    print("  undo#1 后 featureCount:", layer.featureCount())
    stack.undo()
    print("  undo#2 后 log      :", log)
    print("  undo#2 后 featureCount:", layer.featureCount())
    stack.undo()
    print("  undo#3 后 log      :", log)
    print("  undo#3 后 featureCount:", layer.featureCount(), "(原生新增的要素应被回退)")
    if layer.featureCount() != 0:
        failures.append("undo 没有回退原生新增的要素")
    if log != ["redo:A", "redo:B", "undo:B", "undo:A"]:
        failures.append(f"自定义命令与原生命令的 LIFO 顺序不符: {log}")

    print("  --- 再 redo 三次 ---")
    stack.redo()
    stack.redo()
    stack.redo()
    print("  redo 后 featureCount:", layer.featureCount(), " log:", log)
    if layer.featureCount() != 1:
        failures.append("redo 没有恢复原生要素")

    banner("4. commitChanges() 是否清空撤销栈（关键）")
    before = stack.count()
    committed = layer.commitChanges()
    after = stack.count()
    print("  commitChanges():", committed)
    print("  提交前栈深度   :", before)
    print("  提交后栈深度   :", after, " canUndo:", stack.canUndo())
    if after == 0:
        print("  → 结论：提交会清空撤销历史")
    else:
        print("  → 结论：提交保留撤销历史")

    banner("5. 提交后能否继续 push 自定义命令并撤销")
    stack.push(MaskPatchCommand(log, "C"))
    print("  push 后深度      :", stack.count(), " canUndo:", stack.canUndo())
    stack.undo()
    print("  undo 后 log      :", log[-1] if log else None)
    if not log or log[-1] != "undo:C":
        failures.append("提交后自定义命令无法撤销")

    banner("6. 只读/非编辑状态下的栈行为")
    layer2 = QgsVectorLayer(
        "Polygon?crs=EPSG:3857&field=label_id:integer", "anno2", "memory"
    )
    print("  layer2.isEditable():", layer2.isEditable())
    stack2 = layer2.undoStack()
    stack2.push(MaskPatchCommand(log, "D"))
    print("  非编辑状态下 push 后深度:", stack2.count(), " canUndo:", stack2.canUndo())
    stack2.undo()
    print("  非编辑状态下 undo 结果  :", log[-1] if log else None)

    banner("结果")
    if failures:
        for item in failures:
            print("  FAIL:", item)
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
