"""逐步诊断：QMainWindow + 标签 Dock + 快捷键 在 offscreen 下是否会挂起。

用法：python-qgis.bat spikes/probe_dock.py
每步都 flush 打印，卡在哪一步一眼可见。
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


step("1 创建 QMainWindow")
from qgis.PyQt.QtCore import Qt  # noqa: E402
from qgis.PyQt.QtGui import QKeySequence, QShortcut  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow  # noqa: E402

window = QMainWindow()
step("2 QMainWindow 就绪")

from toolbox_segmentation.core.models import LabelClass  # noqa: E402
from toolbox_segmentation.ui.label_panel import LabelPanel  # noqa: E402

step("3 创建 LabelPanel")
panel = LabelPanel(window)
step("4 LabelPanel 就绪")

step("5 addDockWidget")
window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, panel)
step("6 addDockWidget 完成")

step("7 set_labels")
panel.set_labels([LabelClass(id=1, name="类别 1", color="#1d4ed8", shortcut="1")], 1)
step("8 set_labels 完成")

step("9 labels() 读回")
print(f"   读回 {[(label.id, label.name) for label in panel.labels()]}", flush=True)

step("10 setVisible(True/False)")
panel.setVisible(True)
panel.setVisible(False)
step("11 可见性切换完成")

step("12 QShortcut")
shortcut = QShortcut(QKeySequence("1"), window)
shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
step("13 QShortcut 完成")

step("14 保存设置（重定向到工作区）")
import toolbox_segmentation.settings as settings_module  # noqa: E402

settings_module.settings_path = lambda: ROOT / "spikes" / "_pytest_tmp" / "probe_settings.ini"
settings_module.save_label_panel_visible(True)
step("15 设置已写入")

step("完成：全部步骤均未挂起")
QgsApplication.exitQgis()
