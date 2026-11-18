"""导入探针：确认插件包与 plugin.py 能被导入（改动后必跑一次）。"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "qgis_plugins") not in sys.path:
    sys.path.insert(0, str(ROOT / "qgis_plugins"))

print("=== 导入探针 ===")
try:
    from toolbox_segmentation import __version__, classFactory

    print(" 包版本:", __version__, " classFactory 可调用:", callable(classFactory))
except Exception:
    traceback.print_exc()

try:
    from toolbox_segmentation.plugin import PLUGIN_VERSION, ToolboxSegmentationPlugin

    print(" plugin.PLUGIN_VERSION:", PLUGIN_VERSION)
    print(" 插件类:", ToolboxSegmentationPlugin.__name__)
except Exception:
    traceback.print_exc()

for module_name in (
    "toolbox_segmentation.tools.paint_tool",
    "toolbox_segmentation.tools.magic_wand_tool",
    "toolbox_segmentation.adapters.wand_cv2",
    "toolbox_segmentation.adapters.qt_utils",
):
    try:
        __import__(module_name)
        print(f" {module_name}: OK")
    except Exception as exc:
        print(f" {module_name}: {type(exc).__name__}: {exc}")
print("=== 探针结束 ===")
