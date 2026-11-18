"""探针：Ctrl+滚轮事件能否到达 QgsMapTool.wheelEvent。

分别验证：
① 直接调用 tool.wheelEvent(ev) —— 处理器逻辑是否正确；
② QApplication.sendEvent(canvas, ev) —— Qt/QGIS 是否把滚轮转给地图工具（对比 keyPressEvent）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "qgis_plugins") not in sys.path:
    sys.path.insert(0, str(ROOT / "qgis_plugins"))

from qgis.core import QgsApplication  # noqa: E402

APP = QgsApplication([], True)
QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
QgsApplication.initQgis()


def step(message: str) -> None:
    print(f"[step] {message}", flush=True)


from qgis.PyQt.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from qgis.PyQt.QtGui import QKeyEvent, QWheelEvent  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication  # noqa: E402
from qgis.gui import QgsMapCanvas  # noqa: E402


class StubCache:
    geotransform = (0.0, 1.0, 0.0, 64.0, 0.0, -1.0)
    width = 64
    height = 64
    mask = None


class StubContext:
    mask_cache = StubCache()
    annotation_layer = None
    brush_radius_px = 10
    brush_rectangle = False

    def active_label_id(self):
        return 1

    def active_label_color(self):
        from qgis.PyQt.QtGui import QColor

        return QColor("#ff0000")

    def set_brush_radius(self, radius):
        print(f"    (context.set_brush_radius({radius}))", flush=True)

    def set_brush_footprint(self, rectangle):
        pass

    def notify(self, message, level=0):
        print(f"    (notify: {message})", flush=True)


canvas = QgsMapCanvas()
canvas.resize(200, 200)

from toolbox_segmentation.tools.paint_tool import PaintTool  # noqa: E402

tool = PaintTool(canvas, StubContext())
canvas.setMapTool(tool)
step(f"mapTool 是 PaintTool: {canvas.mapTool() is tool}")


def make_wheel(delta_y: int, modifiers) -> QWheelEvent:
    return QWheelEvent(
        QPointF(10.0, 10.0),
        QPointF(10.0, 10.0),
        QPoint(0, 0),
        QPoint(0, delta_y),
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )


control = Qt.KeyboardModifier.ControlModifier

step("① 直接调用 tool.wheelEvent")
event = make_wheel(120, control)
step(f"   构造后 modifiers_is_ctrl={bool(event.modifiers() & control)} angleDelta={event.angleDelta().y()} accepted={event.isAccepted()}")
tool.radius_px = 10
tool.wheelEvent(event)
step(f"   直接调用后 radius={tool.radius_px} accepted={event.isAccepted()}（期望 11 / True）")

step("② QApplication.sendEvent(canvas, ...)")
tool.radius_px = 10
event = make_wheel(120, control)
QApplication.sendEvent(canvas, event)
QApplication.processEvents()
step(f"   sendEvent(canvas) 后 radius={tool.radius_px}（期望 11）")

step("②b QApplication.sendEvent(canvas.viewport(), ...)")
tool.radius_px = 10
event = make_wheel(120, control)
viewport = canvas.viewport()
step(f"   viewport = {viewport!r}")
QApplication.sendEvent(viewport, event)
QApplication.processEvents()
step(f"   sendEvent(viewport) 后 radius={tool.radius_px}（期望 11）")

step("③ 对照：keyPressEvent 走 sendEvent 是否有效")
tool.radius_px = 10
key_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_BracketRight, Qt.KeyboardModifier.NoModifier)
QApplication.sendEvent(canvas, key_event)
QApplication.processEvents()
step(f"   ] 键 sendEvent 后 radius={tool.radius_px}（期望 11）")

step("④ 画布自身的缩放是否受影响")
before = canvas.extent().width()
plain = make_wheel(120, Qt.KeyboardModifier.NoModifier)
QApplication.sendEvent(canvas, plain)
QApplication.processEvents()
step(f"   裸滚轮：extent {before:.3f} → {canvas.extent().width():.3f}；radius={tool.radius_px}（期望半径不变、范围变化）")

step("完成")
QgsApplication.exitQgis()
