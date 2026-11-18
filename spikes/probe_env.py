"""Phase 0 环境探针：在 QGIS 自带的 Python 里运行，报告插件可用的运行环境事实。

用法（OSGeo4W 版 QGIS）：
    E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\probe_env.py
"""

from __future__ import annotations

import importlib
import platform
import sys


def line(title: str) -> None:
    print(f"\n=== {title} ===")


line("解释器")
print("executable :", sys.executable)
print("version    :", sys.version.replace("\n", " "))
print("platform   :", platform.platform())
print("machine    :", platform.machine())

line("QGIS / Qt")
try:
    from qgis.core import Qgis

    print("qgis version :", Qgis.QGIS_VERSION, "(int", Qgis.QGIS_VERSION_INT, ")")
    print("qgis release :", Qgis.QGIS_RELEASE_NAME)
except Exception as exc:  # pragma: no cover - 探针脚本
    print("qgis.core 导入失败:", exc)

try:
    from qgis.PyQt.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

    print("Qt version   :", QT_VERSION_STR)
    print("PyQt version :", PYQT_VERSION_STR, "(绑定 = qgis.PyQt)")
except Exception as exc:  # pragma: no cover
    print("qgis.PyQt 导入失败:", exc)

line("三方库可用性（分割插件关心的）")
modules = [
    ("numpy", "numpy"),
    ("osgeo.gdal", "gdal"),
    ("osgeo.ogr", "ogr"),
    ("osgeo.osr", "osr"),
    ("cv2", "opencv-python"),
    ("shapely", "shapely"),
    ("PIL", "Pillow"),
    ("scipy", "scipy"),
    ("matplotlib", "matplotlib"),
    ("h5py", "h5py"),
    ("pyqtgraph", "pyqtgraph"),
]
for module_name, display in modules:
    try:
        module = importlib.import_module(module_name)
        version = getattr(module, "__version__", None)
        if version is None:
            version = getattr(module, "Version", None) or getattr(module, "version", None) or "?"
        print(f"  OK      {display:<16} import {module_name}  version={version}")
    except Exception as exc:
        print(f"  MISSING {display:<16} ({type(exc).__name__}: {exc})")

line("GDAL 驱动抽查（Mask 侧车/导出相关）")
try:
    from osgeo import gdal

    for driver_name in ("GTiff", "MEM", "PNG", "BMP", "GPKG", "VRT"):
        driver = gdal.GetDriverByName(driver_name)
        print(f"  {driver_name:<6} {'OK' if driver else 'MISSING'}")
    print("  vsimem 写测试:", end=" ")
    dataset = gdal.GetDriverByName("GTiff").Create(
        "/vsimem/toolbox_probe.tif", 4, 4, 1, gdal.GDT_UInt16
    )
    dataset.GetRasterBand(1).WriteRaster(0, 0, 1, 1, b"\x01\x00")
    dataset.FlushCache()
    del dataset
    print("OK" if gdal.VSIStatL("/vsimem/toolbox_probe.tif") else "FAILED")
    gdal.Unlink("/vsimem/toolbox_probe.tif")
except Exception as exc:  # pragma: no cover
    print("  /vsimem 测试失败:", exc)

line("QgsRasterDataProvider 可编辑栅格能力（Phase 0 关键项）")
try:
    import numpy as np
    from osgeo import gdal
    from qgis.core import (
        QgsApplication,
        QgsRasterBlock,
        QgsRasterLayer,
    )

    app = QgsApplication.instance() or QgsApplication([], False)
    QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
    if not QgsApplication.instance():
        QgsApplication.initQgis()

    # 造一个内存 GeoTIFF，作为 Mask 图层的后端
    driver = gdal.GetDriverByName("GTiff")
    dataset = driver.Create("/vsimem/toolbox_mask.tif", 64, 64, 1, gdal.GDT_UInt16)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, 64.0, 0.0, -1.0))
    dataset.GetRasterBand(1).Fill(0)
    dataset.FlushCache()
    del dataset

    layer = QgsRasterLayer("/vsimem/toolbox_mask.tif", "probe_mask", "gdal")
    print("  QgsRasterLayer 有效 :", layer.isValid())
    provider = layer.dataProvider()
    print("  provider           :", provider.name() if provider else None)
    print("  isEditable()       :", provider.isEditable() if provider else None)
    print("  setEditable(True)  :", provider.setEditable(True) if provider else None)
    print("  writeBlock 可用    :", bool(provider) and provider.isEditable())

    if provider and provider.isEditable():
        block = QgsRasterBlock(provider.dataType(1), 8, 8)
        values = np.full((8, 8), 7, dtype=np.uint16)
        block.setData(values.tobytes())
        wrote = provider.writeBlock(block, 1, 10, 10)
        print("  writeBlock(8x8@10,10):", wrote)
        provider.setEditable(False)
        print("  setEditable(False) :", provider.isEditable())

    # 读回校验
    read = provider.block(1, layer.extent(), 64, 64)
    if read is not None:
        array = np.frombuffer(read.data(), dtype=np.uint16).reshape(64, 64)
        print("  读回 7 的像素数    :", int((array == 7).sum()))
    else:
        print("  读回失败")

    del layer
    gdal.Unlink("/vsimem/toolbox_mask.tif")
except Exception as exc:  # pragma: no cover
    import traceback

    print("  可编辑栅格探针失败:", type(exc).__name__, exc)
    traceback.print_exc()


line("探针结束")
