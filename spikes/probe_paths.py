"""Phase 0 路径探针：插件安装目录、配置目录、打包与部署相关事实。"""

from __future__ import annotations

import os
import sys

from qgis.core import QgsApplication


def main() -> int:
    QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
    app = QgsApplication.instance() or QgsApplication([], False)
    QgsApplication.initQgis()

    print("=== 运行期路径 ===")
    print("qgisSettingsDirPath :", QgsApplication.qgisSettingsDirPath())
    print("prefixPath          :", QgsApplication.prefixPath())
    print("pluginPath          :", QgsApplication.pluginPath())
    print("libraryPath         :", QgsApplication.libraryPath())
    print("pkgDataPath         :", QgsApplication.pkgDataPath())

    settings_dir = QgsApplication.qgisSettingsDirPath()
    candidates = [
        os.path.join(settings_dir, "python", "plugins"),
        os.path.join(settings_dir, "python"),
    ]
    print("\n=== 用户插件目录候选 ===")
    for path in candidates:
        print(f"  {'EXISTS ' if os.path.isdir(path) else 'missing'} {path}")

    print("\n=== 已安装插件（用户目录） ===")
    user_plugins = os.path.join(settings_dir, "python", "plugins")
    if os.path.isdir(user_plugins):
        for name in sorted(os.listdir(user_plugins)):
            print("  ", name)
    else:
        print("   (目录不存在)")

    print("\n=== 解释器相关 ===")
    print("sys.executable :", sys.executable)
    print("sys.prefix     :", sys.prefix)
    for entry in sys.path[:8]:
        print("   sys.path:", entry)

    QgsApplication.exitQgis()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
