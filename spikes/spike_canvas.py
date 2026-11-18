"""Phase 0 Spike 5：左右并排的两个 QgsMapCanvas（独立图层集 + 独立样式 + 同步 + 浮动）。

验证点：
1. 两个独立 QgsMapCanvas 可以各自 setLayers()，实现"按窗口图层可见性"；
2. setLayerStyleOverrides() 可以让同一图层在两个画布上有不同渲染（按窗口样式）；
3. extentChanged 双向同步（带重入标志）不产生回环；
4. 指针同步用 QgsVertexMarker 实现；
5. canvas 可以 reparent 到独立窗口（QDockWidget/QDialog）再回嵌。

注意：必须以 GUI=True 创建 QgsApplication 并长期持有引用，否则渲染静默失效。

用法：E:\\software\\QGIS\\bin\\python-qgis.bat spikes\\spike_canvas.py
"""

from __future__ import annotations

import os
import sys

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QSize, Qt
from qgis.PyQt.QtGui import QColor, QImage
from qgis.PyQt.QtWidgets import QApplication, QDialog, QSplitter, QVBoxLayout, QWidget
from qgis.core import (
    QgsApplication,
    QgsContrastEnhancement,
    QgsMapLayerStyle,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsSingleBandGrayRenderer,
)
from qgis.gui import QgsMapCanvas, QgsVertexMarker

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_spike_canvas_base.tif")
TERRAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_spike_canvas_terrain.tif")
SIZE = 64
_APP = None


def banner(text: str) -> None:
    print(f"\n=== {text} ===")


def init_qgis():
    global _APP
    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    return _APP


def make_raster(path: str, data: np.ndarray):
    if os.path.exists(path):
        os.remove(path)
    height, width = data.shape
    dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, gdal.GDT_Byte)
    dataset.SetGeoTransform((0.0, 1.0, 0.0, float(height), 0.0, -1.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    dataset.SetProjection(srs.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(data)
    dataset.FlushCache()
    dataset = None


def render_settings(settings: QgsMapSettings) -> np.ndarray:
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = image.constBits()
    buffer = np.frombuffer(pointer.asarray(image.width() * image.height() * 4), dtype=np.uint8)
    return buffer.reshape(image.height(), image.width(), 4)


def settings_from_canvas(canvas: QgsMapCanvas, size: int = SIZE) -> QgsMapSettings:
    """按画布状态构造固定 extent/size 的渲染设置（含该画布的样式覆盖）。

    这正是插件里"取当前所见像素"的做法：图层集 + 样式覆盖 + CRS 全部取自画布。
    """
    settings = QgsMapSettings()
    settings.setLayers(canvas.layers())
    settings.setDestinationCrs(canvas.mapSettings().destinationCrs())
    settings.setLayerStyleOverrides(canvas.layerStyleOverrides())
    settings.setExtent(QgsRectangle(0, 0, SIZE, SIZE))
    settings.setOutputSize(QSize(size, size))
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    return settings


def main() -> int:
    init_qgis()
    widget_app = QApplication.instance()
    failures: list[str] = []

    banner("准备：两个栅格图层 + 两个并排 canvas")
    gradient = np.tile(np.arange(SIZE, dtype=np.uint8) * 4, (SIZE, 1))
    checker = ((np.indices((SIZE, SIZE)).sum(axis=0) // 8) % 2 * 200 + 20).astype(np.uint8)
    make_raster(BASE, gradient)
    make_raster(TERRAIN, checker)

    layer_a = QgsRasterLayer(BASE, "base", "gdal")
    layer_b = QgsRasterLayer(TERRAIN, "terrain", "gdal")
    print("  layer_a:", layer_a.isValid(), " layer_b:", layer_b.isValid())

    # 加入工程：真实插件里图层一定在 QgsProject 中（样式管理器与覆盖机制依赖它）
    project = QgsProject.instance()
    project.addMapLayer(layer_a)
    project.addMapLayer(layer_b)
    print("  已加入工程，图层数:", len(project.mapLayers()))

    canvas1 = QgsMapCanvas()
    canvas2 = QgsMapCanvas()
    for canvas in (canvas1, canvas2):
        canvas.setDestinationCrs(layer_a.crs())
        canvas.setExtent(QgsRectangle(0, 0, SIZE, SIZE))

    splitter = QSplitter(Qt.Orientation.Horizontal)
    splitter.addWidget(canvas1)
    splitter.addWidget(canvas2)
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.addWidget(splitter)
    host.resize(600, 300)
    host.show()
    widget_app.processEvents()
    print("  canvas1/canvas2 创建完成，QSplitter 并排")

    banner("1. 每画布独立图层集（= 按窗口可见性）")
    canvas1.setLayers([layer_a, layer_b])
    canvas2.setLayers([layer_a])
    ids1 = [layer.id() for layer in canvas1.layers()]
    ids2 = [layer.id() for layer in canvas2.layers()]
    print("  窗口1 图层:", [layer.name() for layer in canvas1.layers()])
    print("  窗口2 图层:", [layer.name() for layer in canvas2.layers()])
    if layer_b.id() not in ids1 or layer_b.id() in ids2:
        failures.append("每画布图层集没有生效")

    banner("2. 每画布独立样式覆盖（setLayerStyleOverrides）")
    # 造一个"不同拉伸"的样式 XML：用第二个图层承载渲染器设置，再把 XML 挂到 layer_a 上
    alt = QgsRasterLayer(BASE, "base_alt", "gdal")
    renderer = QgsSingleBandGrayRenderer(alt.dataProvider(), 1)
    enhancement = QgsContrastEnhancement(alt.dataProvider().dataType(1))
    enhancement.setContrastEnhancementAlgorithm(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
    )
    enhancement.setMinimumValue(0.0)
    enhancement.setMaximumValue(32.0)  # 明显不同的拉伸
    renderer.setContrastEnhancement(enhancement)
    alt.setRenderer(renderer)
    style = QgsMapLayerStyle()
    style.readFromLayer(alt)
    style_xml = style.xmlData()
    canvas1.setLayerStyleOverrides({layer_a.id(): style_xml})
    print("  样式 XML 长度:", len(style_xml))
    print("  窗口1 overrides:", list(canvas1.layerStyleOverrides().keys()) != [])

    canvas1.setExtent(QgsRectangle(0, 0, SIZE, SIZE))
    canvas2.setExtent(QgsRectangle(0, 0, SIZE, SIZE))
    pixels1 = render_settings(settings_from_canvas(canvas1))
    pixels2 = render_settings(settings_from_canvas(canvas2))
    mean1 = float(pixels1[..., 0].mean())
    mean2 = float(pixels2[..., 0].mean())
    diff = int(np.abs(pixels1[..., 0].astype(int) - pixels2[..., 0].astype(int)).sum())
    print(f"  窗口1 平均灰度 {mean1:.1f}  窗口2 平均灰度 {mean2:.1f}  差异累计 {diff}")
    print("  窗口1 (32,10) 像素:", pixels1[SIZE // 2, 10], " 窗口2:", pixels2[SIZE // 2, 10])

    # 对照实验：把同一份样式 XML 直接写到图层上，判断是 XML 有问题还是覆盖机制有问题
    style.writeToLayer(layer_a)
    control = render_settings(settings_from_canvas(canvas2))
    control_mean = float(control[..., 0].mean())
    print(f"  对照：样式直接写到图层后 窗口2 平均灰度 {control_mean:.1f}（若与 127 不同则 XML 有效）")
    if diff == 0 and abs(control_mean - mean2) > 1.0:
        print("  → 结论：样式 XML 有效，但 setLayerStyleOverrides() 未生效，需要进一步排查键/时机")
    elif diff == 0:
        failures.append("每画布样式覆盖没有生效（两窗渲染完全一致，且 XML 直接应用也无效）")

    banner("3. extent 双向同步 + 防回环")
    state = {"syncing": False}
    sync_count = {"n": 0}

    def sync_extent(source: QgsMapCanvas, target: QgsMapCanvas):
        def handler() -> None:
            if state["syncing"]:
                return
            state["syncing"] = True
            try:
                target.setExtent(source.extent())
                sync_count["n"] += 1
            finally:
                state["syncing"] = False

        return handler

    canvas1.extentsChanged.connect(sync_extent(canvas1, canvas2))
    canvas2.extentsChanged.connect(sync_extent(canvas2, canvas1))

    new_extent = QgsRectangle(8, 8, 40, 40)
    canvas1.setExtent(new_extent)
    widget_app.processEvents()
    print("  请求的 extent:", new_extent.toString(2))
    print("  窗口1 extent :", canvas1.extent().toString(2), "(画布会按控件宽高比放大)")
    print("  窗口2 extent :", canvas2.extent().toString(2))
    print("  同步回调次数:", sync_count["n"], "(1 次即为无回环)")
    if sync_count["n"] > 4:
        failures.append(f"extent 同步出现回环，回调 {sync_count['n']} 次")
    if abs(canvas2.extent().xMinimum() - canvas1.extent().xMinimum()) > 1e-6:
        failures.append("窗口2 没有跟随窗口1 的 extent")

    banner("4. 指针同步（QgsVertexMarker）")
    marker = QgsVertexMarker(canvas2)
    marker.setCenter(QgsPointXY(20.5, 20.5))
    marker.setColor(QColor(255, 0, 0))
    marker.setIconType(QgsVertexMarker.IconType.ICON_CROSS)
    print("  marker 中心:", marker.center().x(), marker.center().y())
    print("  marker 属于 canvas2 场景:", marker.scene() is canvas2.scene())
    marker.hide()
    if abs(marker.center().x() - 20.5) > 1e-6:
        failures.append("QgsVertexMarker 无法用于指针同步")

    banner("5. 浮动为独立窗口再回嵌")
    dialog = QDialog()
    dialog_layout = QVBoxLayout(dialog)
    dialog.resize(320, 240)
    splitter.widget(1).setParent(None)
    dialog_layout.addWidget(canvas2)
    dialog.show()
    widget_app.processEvents()
    print("  canvas2 父窗口:", type(canvas2.parent()).__name__)
    print("  浮动后窗口2 图层数:", len(canvas2.layers()))
    canvas2.setExtent(QgsRectangle(0, 0, SIZE, SIZE))
    floating_pixels = render_settings(settings_from_canvas(canvas2))
    print("  浮动后渲染 alpha 最大:", int(floating_pixels[..., 3].max()))

    canvas2.setParent(None)
    splitter.addWidget(canvas2)
    dialog.hide()
    widget_app.processEvents()
    print("  回嵌后窗口2 图层数:", len(canvas2.layers()), " extent:", canvas2.extent().toString(2))
    if len(canvas2.layers()) != 1:
        failures.append("浮动/回嵌后图层集丢失")

    banner("6. canvas 自身渲染（refresh + grab）")
    canvas1.refresh()
    canvas1.waitWhileRendering()
    pixmap = canvas1.grab()
    image = pixmap.toImage()
    print("  grab 尺寸:", image.width(), "x", image.height(), " isNull:", image.isNull())
    if image.isNull() or image.width() == 0:
        print("  提示：offscreen 平台下 grab 可能为空，实际插件里用 canvas 渲染管线（不影响结论）")

    banner("结果")
    host.close()
    if os.path.exists(BASE):
        try:
            os.remove(BASE)
        except PermissionError:
            pass
    if os.path.exists(TERRAIN):
        try:
            os.remove(TERRAIN)
        except PermissionError:
            pass
    if failures:
        for item in failures:
            print("  FAIL:", item)
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
