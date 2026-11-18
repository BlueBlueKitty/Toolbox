"""探针：headless 渲染时，「分割Mask」调色板图层是否会合成到底图之上。

用于解释 check 28 中"含 Mask 叠加时的取样 == 底图取样"这一现象：
要么 Mask 没被渲染，要么调色板/不透明度没生效。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "qgis_plugins") not in sys.path:
    sys.path.insert(0, str(ROOT / "qgis_plugins"))

from qgis.core import QgsApplication  # noqa: E402

APP = QgsApplication([], True)
QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
QgsApplication.initQgis()

from qgis.core import QgsRasterLayer  # noqa: E402
from qgis.PyQt.QtCore import QSize  # noqa: E402
from qgis.PyQt.QtGui import QColor, QImage  # noqa: E402
from qgis.core import QgsMapRendererSequentialJob, QgsMapSettings, QgsRectangle  # noqa: E402
from osgeo import gdal, osr  # noqa: E402

from toolbox_segmentation.adapters.mask_cache import MaskCache  # noqa: E402
from toolbox_segmentation.core.models import LabelClass  # noqa: E402

WORKDIR = ROOT / "spikes" / "_pytest_tmp"
WORKDIR.mkdir(parents=True, exist_ok=True)

# 底图：左红右蓝
path = WORKDIR / "probe_overlay.tif"
try:
    path.unlink(missing_ok=True)
except OSError:
    pass
image = np.zeros((64, 64, 3), dtype=np.uint8)
image[:, :32] = (200, 20, 20)
image[:, 32:] = (20, 20, 200)
dataset = gdal.GetDriverByName("GTiff").Create(str(path), 64, 64, 3, gdal.GDT_Byte)
dataset.SetGeoTransform([0.0, 1.0, 0.0, 64.0, 0.0, -1.0])
srs = osr.SpatialReference()
srs.ImportFromEPSG(3857)
dataset.SetProjection(srs.ExportToWkt())
for index in range(3):
    dataset.GetRasterBand(index + 1).WriteArray(image[..., index])
dataset.FlushCache()
dataset = None

base = QgsRasterLayer(str(path), "base", "gdal")
print("base valid:", base.isValid(), flush=True)

cache = MaskCache(64, 64, (0.0, 1.0, 0.0, 64.0, 0.0, -1.0), None, mask=None)
cache.set_labels([LabelClass(id=1, name="类别 1", color="#1d4ed8", shortcut="1")])
cache.apply_patch((0, 0, 32, 64), np.full((64, 32), 1, dtype=np.uint16))
cache.flush()
cache.set_opacity(1.0)
print("mask[2,2] =", int(cache.mask[2, 2]), flush=True)
print("mask layer valid:", cache.layer.isValid(), "opacity:", cache.layer.opacity(), flush=True)
renderer = cache.layer.renderer()
print("renderer:", renderer.type() if renderer else None, flush=True)
try:
    classes = renderer.classes()
    print("classes:", [(c.value, c.color.name(), c.label) for c in classes], flush=True)
except Exception as exc:  # pragma: no cover
    print("classes 读取失败:", exc, flush=True)


def sample(layers, label):
    settings = QgsMapSettings()
    settings.setLayers(list(layers))
    settings.setDestinationCrs(cache.layer.crs())
    settings.setExtent(QgsRectangle(2.0, 62.0, 6.0, 58.0))
    settings.setOutputSize(QSize(4, 4))
    settings.setBackgroundColor(QColor(0, 0, 0, 255))
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    result = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    buffer = np.frombuffer(
        result.constBits().asarray(result.width() * result.height() * 4), dtype=np.uint8
    ).reshape(result.height(), result.width(), 4)
    print(f"{label}: pixel(0,0)={tuple(int(v) for v in buffer[0, 0])}", flush=True)


sample([base], "只有底图      ")
sample([cache.layer], "只有 Mask     ")
sample([base, cache.layer], "底图 + Mask   ")
QgsApplication.exitQgis()
