"""最小复现：QgsRasterDataProvider.writeBlock 到 /vsimem GTiff 到底有没有生效。

逐步打印 setData/writeBlock 的返回值与读回结果，并对比不同创建选项
（默认 vs TILED=YES）与"是否保持 GDAL 句柄打开"。
"""

from __future__ import annotations

import os
import sys

import numpy as np
from osgeo import gdal, osr

_APP = None
SIZE = 64


def init_qgis():
    global _APP
    from qgis.core import QgsApplication

    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def make_dataset(path: str, *, tiled: bool, keep_handle: bool):
    gdal.Unlink(path)
    options = ["TILED=YES", "COMPRESS=NONE", "BIGTIFF=IF_SAFER"] if tiled else []
    dataset = gdal.GetDriverByName("GTiff").Create(
        path, SIZE, SIZE, 1, gdal.GDT_UInt16, options=options
    )
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(SIZE), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    band.SetNoDataValue(0)
    band.Fill(0)
    band.FlushCache()
    dataset.FlushCache()
    return dataset if keep_handle else None


def try_write(label: str, path: str, *, tiled: bool, keep_handle: bool) -> None:
    from qgis.core import QgsRasterBlock, QgsRasterLayer

    handle = make_dataset(path, tiled=tiled, keep_handle=keep_handle)
    layer = QgsRasterLayer(path, label, "gdal")
    provider = layer.dataProvider()
    print(f"\n[{label}] tiled={tiled} keep_handle={keep_handle} valid={layer.isValid()}")

    editable = provider.setEditable(True)
    block = QgsRasterBlock(provider.dataType(1), 8, 8)
    payload = np.full((8, 8), 7, dtype=np.uint16)
    set_result = block.setData(payload.tobytes())
    print("  setEditable(True):", editable, " block.setData:", set_result)
    print("  block.value(0,0):", block.value(0, 0), " block.width:", block.width())
    written = provider.writeBlock(block, 1, 10, 10)
    print("  writeBlock:", written)

    during = provider.block(1, layer.extent(), SIZE, SIZE)
    if during is not None:
        values = np.frombuffer(during.data(), dtype=np.uint16).reshape(SIZE, SIZE)
        print("  可编辑期间读回非零:", int((values != 0).sum()))
    provider.setEditable(False)
    after = provider.block(1, layer.extent(), SIZE, SIZE)
    if after is not None:
        values = np.frombuffer(after.data(), dtype=np.uint16).reshape(SIZE, SIZE)
        print("  setEditable(False) 后读回非零:", int((values != 0).sum()))

    # 直接用 GDAL 打开同一个 /vsimem 文件，看磁盘/内存里的真实内容
    probe = gdal.Open(path, gdal.GA_ReadOnly)
    if probe is not None:
        array = probe.GetRasterBand(1).ReadAsArray()
        print("  GDAL 独立打开读回非零:", int((array != 0).sum()))
        probe = None
    if handle is not None:
        array = handle.GetRasterBand(1).ReadAsArray()
        print("  原句柄读回非零（可能仍是旧缓存）:", int((array != 0).sum()))
    layer = None


def main() -> int:
    init_qgis()
    try_write("A-默认+TILED+保持句柄", "/vsimem/wb_a.tif", tiled=True, keep_handle=True)
    try_write("B-默认选项+不保持句柄", "/vsimem/wb_b.tif", tiled=False, keep_handle=False)
    try_write("C-TILED+不保持句柄", "/vsimem/wb_c.tif", tiled=True, keep_handle=False)
    for name in ("/vsimem/wb_a.tif", "/vsimem/wb_b.tif", "/vsimem/wb_c.tif"):
        gdal.Unlink(name)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.exit(main())
