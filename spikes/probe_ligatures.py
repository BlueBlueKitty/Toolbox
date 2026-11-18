"""判定字体里哪些图标名是**真连字**（用字宽判断）。

连字命中时，整串名字只占一个字形宽度（≈ pixelSize）；
没命中时 Qt 会按字母排版，宽度是各字母之和（明显大于 pixelSize）。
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

from qgis.PyQt.QtGui import QFont, QFontDatabase, QFontMetrics  # noqa: E402

from toolbox_segmentation.icons import ICONS  # noqa: E402

FONT_PATH = ROOT / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
font_id = QFontDatabase.addApplicationFont(str(FONT_PATH))
families = QFontDatabase.applicationFontFamilies(font_id)
font = QFont(families[0])
PIXEL = 24
font.setPixelSize(PIXEL)
metrics = QFontMetrics(font)

EXTRA = [
    "ink_eraser", "cleaning_services", "backspace", "format_color_reset", "layers_clear",
    "auto_fix_off", "remove_circle", "do_not_disturb", "highlight_off", "delete_sweep",
    "brush", "format_paint", "edit", "create", "gesture", "polyline", "pentagon",
    "crop_square", "crop_free", "radio_button_checked", "playlist_add", "merge_type",
    "auto_fix_high", "save", "save_alt", "upload", "download", "image", "dataset",
    "polyline", "restore", "label", "tune", "open_in_new", "compare", "check", "close",
    "layers", "category", "visibility", "delete", "add",
]

names = sorted(set(list(ICONS.values()) + EXTRA))
ok, bad = [], []
for name in names:
    advance = metrics.horizontalAdvance(name)
    (ok if advance <= PIXEL * 1.6 else bad).append((name, advance))

print(f"字体: {families}；pixelSize={PIXEL}（连字判定阈值 {PIXEL * 1.6:.0f}）", flush=True)
print(f"\n=== 真连字（{len(ok)} 个）===", flush=True)
for name, advance in ok:
    print(f"  OK   {name:26s} advance={advance}")
print(f"\n=== 不是连字（{len(bad)} 个）===", flush=True)
for name, advance in bad:
    print(f"  BAD  {name:26s} advance={advance}")

QgsApplication.exitQgis()
