"""探针：QGIS 如何解析插件搜索路径，是否支持从仓库目录直接加载插件。"""

from __future__ import annotations

import os

import qgis.utils

print("=== qgis.utils 中的插件路径 ===")
for path in qgis.utils.plugin_paths:
    print("  ", path)

print("\n=== 环境变量 ===")
for name in ("QGIS_PLUGINPATH", "QGIS_HOME", "QGIS_PREFIX_PATH"):
    print(f"  {name} = {os.environ.get(name)!r}")

print("\n=== 关键全局量 ===")
print("  HOME_PLUGIN_PATH:", qgis.utils.HOME_PLUGIN_PATH)
print("  已发现插件数:", len(qgis.utils.available_plugins))
print("  已发现插件:", sorted(qgis.utils.available_plugins)[:20])
