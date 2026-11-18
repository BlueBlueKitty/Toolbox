"""探针：Material Icons 字体到底支持"按名字画"还是"按码位画"。

渲染一张对照图：左列用名字（连字），右列用已知码位。
输出 spikes/_pytest_tmp/icon_sheet.png，人眼确认哪个是图标、哪个是字母。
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

from qgis.PyQt.QtCore import QRect, Qt  # noqa: E402
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter  # noqa: E402

FONT_PATH = ROOT / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
OUT = ROOT / "spikes" / "_pytest_tmp" / "icon_sheet.png"
OUT.parent.mkdir(parents=True, exist_ok=True)

NAMES = [
    "folder_open", "restore", "save_alt", "check", "close", "playlist_add",
    "merge_type", "radio_button_checked", "crop_free", "highlight_alt",
    "layers_clear", "storage", "dataset", "image_search", "fullscreen",
    "open_in_new", "select_all", "insert_photo", "palette", "gesture",
    "category", "change_history", "filter_center_focus", "rule",
]
CODEPOINTS = ["\ue3b1", "\ue3c9", "\ue3c6", "\ue161", "\ue2c3"]

font_id = QFontDatabase.addApplicationFont(str(FONT_PATH))
families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
print(f"字体加载: id={font_id} families={families}", flush=True)

CELL = 40
rows = max(len(NAMES), len(CODEPOINTS))
image = QImage(CELL * 3, CELL * len(NAMES), QImage.Format.Format_RGB32)
image.fill(QColor("white"))
painter = QPainter(image)
painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
font = QFont(families[0] if families else "Material Icons")
font.setPixelSize(28)
painter.setFont(font)
painter.setPen(QColor("#111111"))
for index, name in enumerate(NAMES):
    painter.drawText(QRect(0, index * CELL, CELL, CELL), Qt.AlignmentFlag.AlignCenter, name)
painter.setPen(QColor("#c0392b"))
for index, code in enumerate(CODEPOINTS):
    painter.drawText(QRect(CELL, index * CELL, CELL, CELL), Qt.AlignmentFlag.AlignCenter, code)
# 第三列：已知码位猜名字（用户反馈不好看的几个功能）
GUESS = ["\ue8e4", "\ue3ae", "\ue3c6", "\ueb3a", "\ue2c4"]
painter.setPen(QColor("#1d4ed8"))
for index, code in enumerate(GUESS):
    painter.drawText(QRect(CELL * 2, index * CELL, CELL, CELL), Qt.AlignmentFlag.AlignCenter, code)
painter.end()
image.save(str(OUT))
print(f"已写出: {OUT}", flush=True)
QgsApplication.exitQgis()
