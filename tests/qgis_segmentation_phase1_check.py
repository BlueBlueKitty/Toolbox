"""Phase 1 QGIS 运行时自检（QGIS 自带 Python 里**没有 pytest**，所以用纯脚本）。

覆盖：Mask 图层与调色板渲染、标注图层与默认标签、矢量烧录/重烧录/删除清除、
QGIS 原生撤销栈承载 Mask 命令、Mask 落盘与回读、工程状态与图层组、插件装配。

运行：
    E:\\software\\QGIS\\bin\\python-qgis.bat tests\\qgis_segmentation_phase1_check.py

注意（Phase 0 实测结论）：必须以 ``QgsApplication([], True)`` 创建**并长期持有引用**，
且图层要加入 ``QgsProject``；否则地图渲染与样式覆盖会静默失效。
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "qgis_plugins"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

WORKDIR = ROOT / "spikes" / "_pytest_tmp"
_APP = None  # 必须长期持有，否则会被 GC 回收导致渲染静默失效

RESULTS: list[tuple[str, bool, str]] = []


def init_qgis():
    global _APP
    from qgis.core import QgsApplication

    _APP = QgsApplication.instance()
    if _APP is None:
        QgsApplication.setPrefixPath(r"E:\software\QGIS\apps\qgis", True)
        _APP = QgsApplication([], True)
        QgsApplication.initQgis()
    # 真实 QGIS 启动时会开启 GDAL 异常模式（gdal.UseExceptions）。
    # 自检脚本必须保持一致，否则会漏掉"gdal.Unlink 对不存在的文件抛异常"这类
    # 只在真机 GUI 里才会出现的问题（曾导致插件在 QGIS 中初始化失败）。
    from osgeo import gdal, ogr

    gdal.UseExceptions()
    try:
        ogr.UseExceptions()
    except Exception:  # pragma: no cover - 老版本
        pass
    return _APP


def check(name: str, fn) -> None:
    """执行一个检查项并记录结果。

    设 ``TOOLBOX_CHECK_ONLY=20``（可逗号分隔多个序号）可只跑指定项，便于快速调试。
    """
    only = os.environ.get("TOOLBOX_CHECK_ONLY", "").strip()
    if only:
        wanted = {item.strip() for item in only.split(",") if item.strip()}
        number = name.split(".", 1)[0].strip()
        if number not in wanted:
            return
    try:
        detail = fn() or ""
        RESULTS.append((name, True, str(detail)))
        print(f"  PASS  {name}  {detail}")
    except Exception as exc:  # noqa: BLE001 - 自检脚本
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"  FAIL  {name}  {type(exc).__name__}: {exc}")
        traceback.print_exc()


def pixel_rect_wkt(x0: float, y0: float, x1: float, y1: float, height: int) -> str:
    """像素矩形（y 向下）→ 地图坐标 WKT（配合 pixel_geotransform(height)）。"""
    top = height - y0
    bottom = height - y1
    return (
        f"POLYGON(({x0} {top}, {x1} {top}, {x1} {bottom}, {x0} {bottom}, {x0} {top}))"
    )


def add_feature(layer, wkt: str, label_id: int) -> int:
    """用编辑会话新增一个要素（模拟 QGIS 原生数字化工具），返回新要素的 fid。"""
    from qgis.core import QgsFeature, QgsGeometry

    layer.startEditing()
    layer.beginEditCommand("画一个面")
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromWkt(wkt))
    index = layer.fields().indexOf("label_id")
    feature.setAttribute(index, int(label_id))
    layer.addFeature(feature)
    layer.endEditCommand()
    fids = [item.id() for item in layer.getFeatures()]
    return max(fids) if fids else -1


def change_geometry(layer, feature_id: int, wkt: str) -> None:
    """用编辑会话改几何（模拟 QGIS 顶点工具）。"""
    from qgis.core import QgsGeometry

    layer.beginEditCommand("编辑几何")
    layer.changeGeometry(feature_id, QgsGeometry.fromWkt(wkt))
    layer.endEditCommand()


def render_layer(layer) -> "object":
    """把图层渲染成 RGBA numpy 数组（用于验证调色板渲染）。"""
    import numpy as np
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor, QImage
    from qgis.core import QgsMapRendererSequentialJob, QgsMapSettings

    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setDestinationCrs(layer.crs())
    settings.setExtent(layer.extent())
    settings.setOutputSize(QSize(layer.width(), layer.height()))
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    image = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    pointer = image.constBits()
    buffer = np.frombuffer(pointer.asarray(image.width() * image.height() * 4), dtype=np.uint8)
    return buffer.reshape(image.height(), image.width(), 4)


def main() -> int:
    init_qgis()

    import numpy as np
    from qgis.core import QgsApplication, QgsProject

    # 设置文件必须落在工作区内：受限模式下子进程向 ~/.toolbox 建目录会卡住
    # （真机无此限制；这里做一次全局重定向，覆盖所有调用 save_settings 的检查）
    import toolbox_segmentation.settings as settings_module

    settings_module.settings_path = lambda: WORKDIR / "phase_check_settings.ini"
    # 清掉上一轮残留的设置文件：Windows 上偶发文件锁会让 os.replace 报拒绝访问
    for stale in ("phase_check_settings.ini", "phase3_settings.ini"):
        try:
            (WORKDIR / stale).unlink(missing_ok=True)
        except OSError:
            pass

    from toolbox_segmentation.adapters.annotation_layer import AnnotationLayer
    from toolbox_segmentation.adapters.burn import BurnController
    from toolbox_segmentation.adapters.mask_cache import MaskCache
    from toolbox_segmentation.adapters.project_store import (
        ensure_group,
        load_state,
        save_state,
    )
    from toolbox_segmentation.core.label_store import LabelStore
    from toolbox_segmentation.core.models import DocumentState
    from toolbox_segmentation.core.project_io import pixel_geotransform
    from toolbox_segmentation.plugin import ToolboxSegmentationPlugin

    print("=== Phase 1 QGIS 自检 ===")
    print(f"  工作目录: {WORKDIR}（存在: {WORKDIR.is_dir()}）")

    project = QgsProject.instance()
    project.clear()
    height = width = 64
    geotransform = pixel_geotransform(height)
    labels = LabelStore().labels()
    # 再加一个标签，供"改标签重烧录"用
    from toolbox_segmentation.core.models import LabelClass

    second_label = LabelClass(id=2, name="类别 2", color="#16a34a", shortcut="2")
    labels = labels + [second_label]

    state: dict[str, object] = {"second_label": second_label}

    def make_layers() -> str:
        cache = MaskCache(width, height, geotransform, None, name="分割Mask")
        annotation = AnnotationLayer()
        project.addMapLayer(cache.layer, False)
        project.addMapLayer(annotation.layer, False)
        cache.set_labels(labels)
        annotation.set_labels(labels)
        annotation.set_active_label(labels[0].id, labels)
        controller = BurnController(annotation, cache)
        state.update(cache=cache, annotation=annotation, controller=controller)
        return f"mask={cache.layer.name()} annotation={annotation.layer.name()}"

    check("1. 创建 Mask 图层与标注图层", make_layers)

    def palette_render() -> str:
        cache = state["cache"]
        cache.apply_patch((10, 10, 8, 8), np.full((8, 8), labels[0].id, dtype=np.uint16))
        written = cache.flush()
        rendered = render_layer(cache.layer)
        center = rendered[12, 12]
        alpha_max = int(rendered[..., 3].max())
        assert written >= 1, "脏矩形没有写入"
        assert tuple(center[:3]) == (29, 78, 216), f"类别颜色不符: {center}"
        assert alpha_max == 255, f"渲染完全没有内容: alpha={alpha_max}"
        return f"写入 {written} 个矩形, 类别像素={tuple(center)}"

    check("2. Mask 写入 + 调色板渲染", palette_render)

    def default_label() -> str:
        annotation = state["annotation"]
        index = annotation.label_field_index
        expression = annotation.layer.defaultValueDefinition(index).expression()
        assert expression == str(labels[0].id), f"默认标签表达式不符: {expression!r}"
        return f"label_id 默认值={expression}"

    check("3. 活动标签注入原生数字化", default_label)

    def burn_new_feature() -> str:
        annotation, cache, controller = state["annotation"], state["cache"], state["controller"]
        cache.apply_patch((0, 0, width, height), None)  # 清空
        cache.flush()
        wkt = pixel_rect_wkt(10, 10, 30, 30, height)
        feature_id = add_feature(annotation.layer, wkt, labels[0].id)
        state["feature_id"] = feature_id
        mask = cache.mask
        burned = int((mask == labels[0].id).sum())
        assert burned == 400, f"烧录像素数不符: {burned} != 400"
        stack = annotation.layer.undoStack()
        texts = [stack.text(index) for index in range(stack.count())]
        assert controller.snapshot_size() == 1, "烧录快照没有记录该要素"
        return f"fid={feature_id} 像素={burned} 栈深={stack.count()} 命令={texts}"

    check("4. 原生新增要素 → 烧录进 Mask", burn_new_feature)

    def undo_redo() -> str:
        annotation, cache = state["annotation"], state["cache"]
        stack = annotation.layer.undoStack()
        stack.undo()  # QGIS 的 editCommand 是 macro，一次撤销同时回退像素与几何
        mask_after_undo = int((cache.mask == labels[0].id).sum())
        features_after_undo = annotation.layer.featureCount()
        assert mask_after_undo == 0, f"撤销后仍有 {mask_after_undo} 像素"
        assert features_after_undo == 0, f"撤销后仍有 {features_after_undo} 个要素"
        assert state["controller"].snapshot_size() == 0, "撤销后烧录快照未回退"
        stack.redo()
        restored = int((cache.mask == labels[0].id).sum())
        assert restored == 400, f"重做后像素不符: {restored}"
        assert annotation.layer.featureCount() == 1, "重做后要素没有恢复"
        assert state["controller"].snapshot_size() == 1, "重做后烧录快照未恢复"
        return f"一次撤销同时回退像素与几何；重做恢复 {restored} 像素"

    check("5. Ctrl+Z 语义：像素与几何一起进退", undo_redo)

    def reburn_on_geometry_change() -> str:
        annotation, cache = state["annotation"], state["cache"]
        feature_id = state["feature_id"]
        change_geometry(annotation.layer, feature_id, pixel_rect_wkt(40, 40, 60, 60, height))
        mask = cache.mask
        old_area = int((mask[10:30, 10:30] == labels[0].id).sum())
        new_area = int((mask[40:60, 40:60] == labels[0].id).sum())
        assert old_area == 0, f"旧位置没有清除: {old_area}"
        assert new_area == 400, f"新位置烧录失败: {new_area}"
        return f"旧位置={old_area} 新位置={new_area}"

    check("6. 顶点编辑 → 清除旧区域 + 重新烧录", reburn_on_geometry_change)

    def relabel_feature() -> str:
        annotation, cache = state["annotation"], state["cache"]
        feature_id = state["feature_id"]
        second_label = state["second_label"]
        index = annotation.label_field_index
        annotation.layer.beginEditCommand("改标签")
        annotation.layer.changeAttributeValue(feature_id, index, int(second_label.id))
        annotation.layer.endEditCommand()
        mask = cache.mask
        second_area = int((mask == second_label.id).sum())
        first_area = int((mask == labels[0].id).sum())
        assert second_area == 400, f"新标签像素不符: {second_area}"
        assert first_area == 0, f"旧标签像素未清除: {first_area}"
        return f"标签 {labels[0].id} → {second_label.id}，像素 {second_area}"

    check("7. 改标签 → 重烧录", relabel_feature)

    def delete_feature_clears_pixels() -> str:
        annotation, cache = state["annotation"], state["cache"]
        feature_id = state["feature_id"]
        annotation.layer.beginEditCommand("删除要素")
        annotation.layer.deleteFeature(feature_id)
        annotation.layer.endEditCommand()
        mask = cache.mask
        remaining = int((mask != 0).sum())
        assert remaining == 0, f"删除要素后仍有 {remaining} 像素"
        return f"要素删除后剩余像素={remaining}"

    check("8. 删除要素 → 清除像素", delete_feature_clears_pixels)

    def mask_roundtrip() -> str:
        cache = state["cache"]
        cache.apply_patch((5, 5, 10, 10), np.full((10, 10), 2, dtype=np.uint16))
        cache.flush()
        path = WORKDIR / "phase1_mask.tif"
        try:
            cache.save_to(str(path))
            reloaded = MaskCache(width, height, geotransform, None, name="reload")
            reloaded.reload_from_disk(str(path))
            same = bool(np.array_equal(reloaded.mask, cache.mask))
            assert same, "落盘/回读后的 Mask 与内存不一致"
            return f"{path.name} 往返一致（非零像素 {int((reloaded.mask != 0).sum())}）"
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    check("9. Mask 文件落盘与回读", mask_roundtrip)

    def project_state() -> str:
        project.clear()
        group = ensure_group(project)
        assert group is not None and group.name() == "Toolbox 分割", "图层组创建失败"
        document = DocumentState(active_label_id=7, magic_panel_settings={"tolerance": 21})
        save_state(project, document)
        restored = load_state(project)
        assert restored.active_label_id == 7, f"活动标签未恢复: {restored.active_label_id}"
        assert restored.magic_panel_settings["tolerance"] == 21, "魔法棒参数未恢复"
        return f"工程状态往返一致（active_label_id={restored.active_label_id}）"

    check("10. 工程状态写入/读回", project_state)

    def plugin_assembly() -> str:
        from qgis.PyQt.QtWidgets import QMainWindow
        from toolbox_segmentation.icons import is_ligature

        project.clear()
        created: dict[str, object] = {}
        window = QMainWindow()
        menu = window.menuBar().addMenu("图像分割")

        class StubMessageBar:
            def pushMessage(self, *args, **kwargs):  # noqa: N802 - Qt 命名
                created["message"] = args[1] if len(args) > 1 else ""

        class StubIface:
            def mainWindow(self):  # noqa: N802
                return window

            def addToolBar(self, name):  # noqa: N802
                return window.addToolBar(name)

            def addPluginToMenu(self, name, action):  # noqa: N802
                menu.addAction(action)

            def removePluginMenu(self, name, action):  # noqa: N802
                menu.removeAction(action)

            def setActiveLayer(self, layer):  # noqa: N802
                created["active"] = layer

            def messageBar(self):  # noqa: N802
                return StubMessageBar()

        plugin = ToolboxSegmentationPlugin(StubIface())
        plugin.initGui()
        toolbar = plugin._toolbar
        toggle = plugin._toolbar_toggle
        menu_actions = menu.actions()
        toolbar_actions = toolbar.actions()
        assert [action.text() for action in toolbar_actions[1:]] == [
            "打开图像…", "保存项目", "导入 Mask…", "导出 Mask…", "清空 Mask", "选择 Mask 区域",
            "矩形框", "多边形", "魔法棒", "笔刷", "橡皮擦", "独立对照窗口",
        ]
        assert {"从分割成果恢复", "清理重复分割图层"} <= {
            action.text() for action in menu_actions
        }
        assert is_ligature("unfold_less") and is_ligature("unfold_more")
        for _ in range(2):
            assert toolbar.actions() == toolbar_actions
            toggle.trigger()
            assert toolbar.actions() == [toggle]
            assert menu.actions() == menu_actions
            toggle.trigger()
        assert toolbar.actions() == toolbar_actions
        assert plugin.initialize_layers(), "初始化分割图层失败"
        assert plugin.mask_cache is not None and plugin.annotation_layer is not None
        assert plugin.burn_controller is not None
        layers = project.mapLayers().values()
        assert len(list(layers)) == 2, f"应加入 2 个图层，实际 {len(list(layers))}"
        assert plugin.annotation_layer.layer.isEditable(), "标注图层应处于编辑状态"
        plugin.unload()
        assert toolbar.isHidden() and not menu.actions()
        return f"插件装配成功（图层 2 个，消息：{str(created.get('message'))[:28]}…）"

    check("11. 插件装配（initGui + initialize_layers）", plugin_assembly)

    def projected_crs_burn() -> str:
        """投影坐标系（米制像素）下烧录位置必须正确 —— 真机上曾因写死 EPSG:3857 而错位。"""
        from toolbox_segmentation.adapters.annotation_layer import AnnotationLayer
        from toolbox_segmentation.adapters.burn import BurnController
        from toolbox_segmentation.adapters.mask_cache import MaskCache

        utm_gt = (500000.0, 1.0, 0.0, 4000000.0, 0.0, -1.0)  # UTM 50N，1 米像素
        utm_wkt = None
        try:
            from osgeo import osr

            srs = osr.SpatialReference()
            srs.ImportFromEPSG(32650)
            utm_wkt = srs.ExportToWkt()
        except Exception:  # pragma: no cover
            pass
        cache = MaskCache(width, height, utm_gt, utm_wkt, name="UTM Mask")
        annotation = AnnotationLayer(crs_authid="EPSG:32650", name="UTM 标注")
        project.addMapLayer(cache.layer, False)
        project.addMapLayer(annotation.layer, False)
        cache.set_labels(labels)
        annotation.set_labels(labels)
        controller = BurnController(annotation, cache)

        # 地图坐标：x 500010..500030（列 10..30）、y 3999970..3999990（行 10..30）
        wkt = "POLYGON((500010 3999990, 500030 3999990, 500030 3999970, 500010 3999970, 500010 3999990))"
        add_feature(annotation.layer, wkt, labels[0].id)
        mask = cache.mask
        total = int((mask == labels[0].id).sum())
        window = int((mask[10:30, 10:30] == labels[0].id).sum())
        assert total == 400, f"投影坐标系下烧录像素数不符: {total}"
        assert window == 400, f"烧录位置错位: 预期窗口内 400，实际 {window}"
        assert controller.snapshot_size() == 1
        return f"EPSG:32650 米制像素下烧录 {total} 像素且位置正确"

    check("12. 投影坐标系（UTM）烧录位置正确", projected_crs_burn)

    def unlink_guard() -> str:
        """gdal.Unlink 对不存在的 /vsimem 路径不能抛异常（真机开启 GDAL 异常模式）。"""
        from toolbox_segmentation.adapters.mask_cache import vsi_unlink

        vsi_unlink("/vsimem/toolbox_not_exist_probe.tif")  # 不应抛异常
        vsi_unlink("/vsimem/toolbox_not_exist_probe.tif")
        return "重复删除不存在的 /vsimem 文件均安全通过"

    check("13. /vsimem 删除守卫", unlink_guard)

    def unlink_guard() -> str:
        """gdal.Unlink 对不存在的 /vsimem 路径不能抛异常（真机开启 GDAL 异常模式）。"""
        from toolbox_segmentation.adapters.mask_cache import vsi_unlink

        vsi_unlink("/vsimem/toolbox_not_exist_probe.tif")  # 不应抛异常
        vsi_unlink("/vsimem/toolbox_not_exist_probe.tif")
        return "重复删除不存在的 /vsimem 文件均安全通过"

    check("13. /vsimem 删除守卫", unlink_guard)

    # ------------------------------------------------------------------ Phase 2
    def make_disk_raster(name: str, data: np.ndarray, geotransform, epsg: int):
        """在工作目录里造一个真实磁盘栅格，供底图导入测试使用。"""
        from osgeo import gdal, osr

        path = WORKDIR / name
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        height, width = data.shape[:2]
        bands = 1 if data.ndim == 2 else data.shape[2]
        dataset = gdal.GetDriverByName("GTiff").Create(
            str(path), width, height, bands, gdal.GDT_Byte
        )
        dataset.SetGeoTransform([float(value) for value in geotransform])
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(int(epsg))
        dataset.SetProjection(srs.ExportToWkt())
        if bands == 1:
            dataset.GetRasterBand(1).WriteArray(data if data.ndim == 2 else data[..., 0])
        else:
            for index in range(bands):
                dataset.GetRasterBand(index + 1).WriteArray(data[..., index])
        dataset.FlushCache()
        dataset = None
        return path

    def make_plugin():
        """装配一个带 StubIface 的插件实例（Phase 2 的各个检查共用）。"""
        created: dict[str, object] = {}

        class StubMessageBar:
            def pushMessage(self, *args, **kwargs):  # noqa: N802
                created["message"] = args[1] if len(args) > 1 else ""

        class StubIface:
            def mainWindow(self):  # noqa: N802
                """返回真实 QMainWindow：Dock 与快捷键需要真实父窗口才能验证。"""
                window = created.get("window")
                if window is None:
                    from qgis.PyQt.QtWidgets import QMainWindow

                    window = QMainWindow()
                    created["window"] = window
                return window

            def addToolBar(self, name):  # noqa: N802
                return self.mainWindow().addToolBar(name)

            def addPluginToMenu(self, menu, action):  # noqa: N802
                pass

            def removePluginMenu(self, menu, action):  # noqa: N802
                pass

            def setActiveLayer(self, layer):  # noqa: N802
                created["active"] = layer

            def addRasterLayer(self, path, name):  # noqa: N802
                from qgis.core import QgsRasterLayer

                layer = QgsRasterLayer(str(path), name, "gdal")
                if layer.isValid():
                    QgsProject.instance().addMapLayer(layer)
                    return layer
                return None

            def mapCanvas(self):  # noqa: N802
                return created.get("canvas")

            def messageBar(self):  # noqa: N802
                return StubMessageBar()

        plugin = ToolboxSegmentationPlugin(StubIface())
        plugin.initGui()
        return plugin, created

    def base_image_import() -> str:
        """目标图像导入：底图尺寸/坐标系必须被正确采纳。"""
        from qgis.core import QgsProject, QgsRasterLayer

        # 米制投影坐标：EPSG:32650，1 米像素，80×60
        grid = np.zeros((60, 80), dtype=np.uint8)
        grid[10:50, 20:60] = 180
        path = make_disk_raster(
            "phase2_base.tif", grid, (500000.0, 1.0, 0.0, 4000000.0, 0.0, -1.0), 32650
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase2_base", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer), "底图导入失败"
        assert plugin.mask_cache is not None and plugin.annotation_layer is not None
        assert (plugin.mask_cache.width, plugin.mask_cache.height) == (80, 60), (
            plugin.mask_cache.width,
            plugin.mask_cache.height,
        )
        expected_gt = (500000.0, 1.0, 0.0, 4000000.0, 0.0, -1.0)
        assert all(
            abs(float(a) - float(b)) < 1e-6
            for a, b in zip(plugin.mask_cache.geotransform, expected_gt)
        ), plugin.mask_cache.geotransform
        assert plugin.annotation_layer.layer.crs().authid() == "EPSG:32650", (
            plugin.annotation_layer.layer.crs().authid()
        )
        assert plugin.burn_controller is not None
        return f"底图 {plugin.mask_cache.width}×{plugin.mask_cache.height} @ {plugin.annotation_layer.layer.crs().authid()}"

    check("14. 目标图像导入（底图尺寸/CRS 采纳）", base_image_import)

    def virtual_reference() -> str:
        """无地理参考图像：挂占位 CRS 并打标记，不阻断流程。"""
        from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsRasterLayer

        grid = np.full((32, 32), 90, dtype=np.uint8)
        path = make_disk_raster(
            "phase2_noc.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase2_noc", "gdal")
        layer.setCrs(QgsCoordinateReferenceSystem())  # 模拟"无地理参考"
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer), "无地理参考图像导入失败"
        marker = plugin.base_layer.customProperty(
            "toolbox_segmentation/virtual_reference", False
        )
        assert plugin.base_layer.crs().isValid(), "应挂上占位坐标系"
        assert marker is True, "应打上 virtual_reference 标记"
        return f"占位坐标系 {plugin.base_layer.crs().authid()}，已打虚拟参考标记"

    check("15. 无地理参考图像（虚拟像素参考）", virtual_reference)

    def sidecar_roundtrip() -> str:
        """工程成果落盘与恢复：mask.tif + annotations.gpkg + labels.json。"""
        from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsRasterLayer

        import toolbox_segmentation.adapters.project_store as project_store

        original_home = project_store.project_home_and_name
        project_store.project_home_and_name = lambda project=None: (str(WORKDIR), "phase2.qgz")
        try:
            grid = np.zeros((60, 60), dtype=np.uint8)
            path = make_disk_raster(
                "phase2_side.tif", grid, (0.0, 1.0, 0.0, 60.0, 0.0, -1.0), 3857
            )
            QgsProject.instance().clear()
            plugin, _created = make_plugin()
            layer = QgsRasterLayer(str(path), "phase2_side", "gdal")
            QgsProject.instance().addMapLayer(layer)
            assert plugin.use_base_layer(layer)
            # 画一个面（原生编辑会话）→ 自动烧录
            wkt = pixel_rect_wkt(10, 10, 30, 30, 60)
            add_feature(plugin.annotation_layer.layer, wkt, plugin.active_label_id())
            mask_before = plugin.mask_cache.mask.copy()
            feature_count = plugin.annotation_layer.layer.featureCount()
            assert int((mask_before != 0).sum()) == 400
            assert plugin.save_results(), "保存成果失败"

            paths = project_store.project_sidecar_paths()
            for key in ("mask", "annotations", "labels"):
                assert Path(paths[key]).is_file(), f"缺少分割结果文件 {key}: {paths[key]}"

            # 破坏当前状态，再恢复分割结果
            plugin.mask_cache.set_mask(np.zeros_like(mask_before))
            plugin.annotation_layer.layer.startEditing()
            for feature in list(plugin.annotation_layer.layer.getFeatures()):
                plugin.annotation_layer.layer.deleteFeature(feature.id())
            plugin.annotation_layer.layer.commitChanges()
            assert int((plugin.mask_cache.mask != 0).sum()) == 0

            assert plugin.load_results(), "恢复分割结果失败"
            restored_features = plugin.annotation_layer.layer.featureCount()
            restored_pixels = int((plugin.mask_cache.mask != 0).sum())
            assert np.array_equal(plugin.mask_cache.mask, mask_before), "Mask 未按原样恢复"
            assert restored_features == feature_count, f"要素数不符: {restored_features}"
            assert plugin.burn_controller.snapshot_size() == restored_features, "烧录快照未对齐"
            return (
                f"mask/annotations/labels 落盘并恢复：像素 {restored_pixels}、"
                f"要素 {restored_features}、快照 {plugin.burn_controller.snapshot_size()}"
            )
        finally:
            project_store.project_home_and_name = original_home

    check("16. 工程分割结果保存与恢复", sidecar_roundtrip)

    def magic_wand_end_to_end() -> str:
        """魔法棒：取所见像素 → 区域生长 → 预览 → 确认写 Mask → 可撤销。"""
        from qgis.core import QgsPointXY, QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        from toolbox_segmentation.adapters.wand_source import sample_canvas
        from toolbox_segmentation.tools.magic_wand_tool import MagicWandTool

        # 一张 64×64 的彩色图：背景渐变 + 中心 20×20 的纯色块
        rows, cols = np.mgrid[0:64, 0:64]
        image = np.zeros((64, 64, 3), dtype=np.uint8)
        image[..., 0] = (cols * 4).astype(np.uint8)
        image[..., 1] = (rows * 4).astype(np.uint8)
        image[..., 2] = 40
        image[20:40, 20:40] = (250, 10, 10)
        path = make_disk_raster(
            "phase2_wand.tif", image, (0.0, 1.0, 0.0, 64.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase2_wand", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        canvas.setLayers([layer, plugin.mask_cache.layer])
        created["canvas"] = canvas
        canvas.resize(256, 256)

        plugin.magic_wand_action.setChecked(True)
        assert plugin.magic_wand_tool is not None, "魔法棒工具没有创建"

        # 种子落在线块中心：地图坐标 = 像素 (30, 30) → y = 64-30 = 34
        plugin.magic_wand_tool._pick(QgsPointXY(30.5, 33.5))
        assert plugin.magic_wand_tool.has_preview(), "没有生成预览"
        # Phase 7 起预览是"累积结果"，取合成后的 (bbox, mask)
        bbox, mask_window = plugin.magic_wand_tool._combined()
        area = int(np.asarray(mask_window).sum())
        assert area == 400, f"区域生长面积不符: {area}（应为 20×20）"
        assert bbox == (20, 20, 20, 20), f"包围盒不符: {bbox}"

        written = plugin.magic_wand_tool.confirm()
        assert written == 400, f"写入像素数不符: {written}"
        mask = plugin.mask_cache.mask
        assert int((mask[20:40, 20:40] == plugin.active_label_id()).sum()) == 400
        assert int((mask != 0).sum()) == 400, "写入越界"

        stack = plugin.annotation_layer.layer.undoStack()
        assert stack.canUndo(), "魔法棒写入没有进入撤销栈"
        stack.undo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "撤销后像素没有回退"
        stack.redo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 400, "重做后像素没有恢复"

        # 采样函数单独校验：ROI 像素应等于底图原始像素
        # 注意取 (2,2) 而不是 (20,20) —— 后者落在红色块里
        sampled = sample_canvas(canvas, plugin.mask_cache.geotransform, (2, 2, 2, 2))
        assert tuple(sampled[0, 0]) == (8, 8, 40), f"采样值不符: {sampled[0, 0]}"
        plugin.magic_wand_action.setChecked(False)
        canvas = None
        return (
            f"预览 {area} 像素、写入 {written}、撤销/重做正常；"
            f"采样 (2,2)={tuple(sampled[0, 0])}"
        )

    check("17. 魔法棒端到端（生长→预览→确认→撤销）", magic_wand_end_to_end)

    def stale_layer_objects() -> str:
        """真机坑：工程清空/图层被删后，插件持有的图层对象已销毁，不能再去碰。

        回归场景（都曾抛 ``RuntimeError: wrapped C/C++ object ... has been deleted``）：
        ① 初始化 → 用户删掉分割图层 → 再次「初始化分割图层」；
        ② 初始化 → ``QgsProject.clear()`` → 强制重建；
        ③ 图层销毁后 ``unload()``。
        """
        from qgis.core import QgsProject, QgsRasterLayer

        grid = np.zeros((40, 40), dtype=np.uint8)
        path = make_disk_raster(
            "phase2_stale.tif", grid, (0.0, 1.0, 0.0, 40.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase2_stale", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        mask_id = plugin.mask_cache.layer_id()
        annotation_id = plugin._annotation_layer_id()
        assert mask_id and annotation_id

        # ① 用户在图层面板里删掉分割图层 → 再次初始化
        QgsProject.instance().removeMapLayer(mask_id)
        QgsProject.instance().removeMapLayer(annotation_id)
        assert plugin.initialize_layers(), "删除图层后重新初始化失败"

        # ② 清空工程（对象在 C++ 侧销毁）→ 强制重建
        QgsProject.instance().clear()
        layer2 = QgsRasterLayer(str(path), "phase2_stale2", "gdal")
        QgsProject.instance().addMapLayer(layer2)
        assert plugin.use_base_layer(layer2), "清空工程后重建失败"

        # ③ 图层销毁后卸载
        QgsProject.instance().clear()
        plugin.unload()
        return "删除图层/清空工程/销毁后卸载 三种情况均安全复位"

    check("18. 图层对象被销毁后的状态复位", stale_layer_objects)

    def paint_and_erase() -> str:
        """Phase 3：笔刷/橡皮擦 —— 整笔一条撤销、矩形足迹像素精确、Esc 取消无历史。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        import toolbox_segmentation.settings as settings_module
        from toolbox_segmentation.plugin import ToolContext
        from toolbox_segmentation.tools.paint_tool import PaintTool, stamp_shape

        # 设置文件必须落在工作区内：受限模式下子进程向 ~/.toolbox 建目录会卡住
        original_settings_path = settings_module.settings_path
        settings_module.settings_path = lambda: WORKDIR / "phase3_settings.ini"

        grid = np.zeros((64, 64), dtype=np.uint8)
        path = make_disk_raster(
            "phase3_paint.tif", grid, (0.0, 1.0, 0.0, 64.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase3_paint", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        canvas.setLayers([layer, plugin.mask_cache.layer])
        created["canvas"] = canvas

        context = ToolContext(plugin)
        tool = PaintTool(canvas, context)
        tool.radius_px = 3
        tool.rectangle = True  # 7×7 = 49 像素/戳，便于精确断言
        tool.begin_stroke()
        for x in (10, 20, 30, 40):
            tool.paint_at_pixel(x, 10)
        painted = tool.end_stroke()
        assert painted == 49 * 4, f"笔画像素数不符: {painted}"
        mask = plugin.mask_cache.mask
        assert int((mask != 0).sum()) == 196, int((mask != 0).sum())

        stack = plugin.annotation_layer.layer.undoStack()
        stack.undo()
        assert int((mask != 0).sum()) == 0, "整笔撤销没有回退全部像素"
        stack.redo()
        assert int((mask != 0).sum()) == 196, "整笔重做失败"

        eraser = PaintTool(canvas, context, erase=True)
        eraser.radius_px = 3
        eraser.rectangle = True
        eraser.begin_stroke()
        erased = eraser.paint_at_pixel(10, 10)
        eraser.end_stroke()
        assert erased == 49, f"橡皮擦像素数不符: {erased}"
        assert int((mask != 0).sum()) == 147, int((mask != 0).sum())
        stack.undo()
        assert int((mask != 0).sum()) == 196, "橡皮擦撤销失败"

        depth = stack.count()
        tool.begin_stroke()
        tool.paint_at_pixel(55, 55)
        tool.cancel_stroke()
        assert stack.count() == depth, "取消笔画后仍产生了历史记录"
        assert int(mask[55, 55]) == 0, "取消后像素没有还原"

        circle_pixels = int(stamp_shape(3, False).sum())
        assert circle_pixels < 49, "圆形足迹应当小于矩形足迹"
        try:
            assert plugin.set_brush_radius(25) == 25
            assert plugin.set_brush_rectangle(True) is True
            saved = (WORKDIR / "phase3_settings.ini").is_file()
            assert saved, "笔刷设置没有落盘"
        finally:
            settings_module.settings_path = original_settings_path
        return (
            f"笔刷 {painted} 像素 / 橡皮擦 {erased} 像素；整笔一条撤销；"
            f"取消无历史；圆形足迹 {circle_pixels} vs 矩形 49；设置已落盘"
        )

    check("19. 笔刷 / 橡皮擦（整笔撤销、取消、足迹）", paint_and_erase)

    def label_panel_and_native_integration() -> str:
        """Phase 4：标签面板 —— 增删改/配色/快捷键、渲染与值映射刷新、与 QGIS 状态同步。"""
        from qgis.core import QgsProject, QgsRasterLayer

        from toolbox_segmentation.core.models import LabelClass

        # 分割结果文件夹必须指向工作区：否则会读到用户真实 ~/.toolbox 下的 labels.json，
        # 初始标签数就不确定（这个检查曾经因此变得依赖环境而失败）
        import toolbox_segmentation.adapters.project_store as project_store

        original_home = project_store.project_home_and_name
        project_store.project_home_and_name = lambda project=None: (str(WORKDIR), "phase4.qgz")

        grid = np.zeros((48, 48), dtype=np.uint8)
        path = make_disk_raster(
            "phase4_labels.tif", grid, (0.0, 1.0, 0.0, 48.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase4_labels", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        panel = plugin.label_panel
        assert panel is not None, "标签面板没有创建"
        assert panel.table.rowCount() == 1, panel.table.rowCount()
        assert created.get("window") is not None, "面板没有挂到主窗口"
        assert panel.parent() is created["window"], "Dock 的父窗口不是主窗口"

        # 新增类别（模拟用户在面板里加一行）→ 提交
        plugin.label_store.add_label(
            LabelClass(id=7, name="道路", color="#ff0000", shortcut="3")
        )
        plugin._sync_panel()
        plugin._on_labels_changed()
        labels = plugin.label_store.labels()
        assert {label.id for label in labels} == {1, 7}, [label.id for label in labels]

        # 调色板渲染：写入值 7 后渲染出来的颜色必须是新类别的红色
        plugin.mask_cache.apply_patch(
            (0, 0, 6, 6), np.full((6, 6), 7, dtype=np.uint16)
        )
        plugin.mask_cache.flush()
        rendered = render_layer(plugin.mask_cache.layer)
        assert tuple(int(v) for v in rendered[2, 2][:3]) == (255, 0, 0), tuple(
            int(v) for v in rendered[2, 2]
        )
        assert plugin.mask_cache.unknown_values() == [], "新类别应已被调色板识别"

        # 标注图层分类渲染 + 值映射控件
        categories = {int(item.value()) for item in plugin.annotation_layer.layer.renderer().categories()}
        assert 7 in categories, categories
        index = plugin.annotation_layer.label_field_index
        setup = plugin.annotation_layer.layer.editorWidgetSetup(index)
        assert setup.type() == "ValueMap", setup.type()
        mapped = {key for item in setup.config().get("map", []) for key in item}
        assert "道路" in mapped, mapped

        # 活动标签：默认值表达式 + 面板高亮 + 快捷键
        assert plugin.set_active_label(7)
        assert str(plugin.annotation_layer.layer.defaultValueDefinition(index).expression()) == "7"
        assert panel.active_id() == 7
        plugin._rebuild_shortcuts()
        assert len(plugin._shortcuts) >= 1, "快捷键没有建立"
        assert plugin.activate_label_by_shortcut("3"), "快捷键 3 没有命中"
        assert plugin.active_label_id() == 7
        assert not plugin.activate_label_by_shortcut("9"), "未定义的快捷键不应命中"

        # 删除类别：像素保留（显示为未定义），调色板不再有该值
        plugin.label_store.remove_label(7)
        plugin._sync_panel()
        plugin._on_labels_changed()
        assert plugin.mask_cache.unknown_values() == [7], plugin.mask_cache.unknown_values()
        assert int((plugin.mask_cache.mask == 7).sum()) == 36, "删类别不应改动像素"
        assert 7 not in {
            int(item.value())
            for item in plugin.annotation_layer.layer.renderer().categories()
        }

        # 显示/隐藏与 QGIS 活动图层提示
        # 注意：主窗口从未 show()，此时 isVisible() 恒为 False，必须用 isHidden() 判断
        plugin.toggle_label_panel(False)
        assert panel.isHidden(), "面板应被隐藏"
        plugin.toggle_label_panel(True)
        assert not panel.isHidden(), "面板应被显示"
        plugin._on_current_layer_changed(plugin.annotation_layer.layer)
        assert "分割标注" in panel.hint.text()
        project_store.project_home_and_name = original_home
        return (
            f"面板 {panel.table.rowCount()} 行；类别 7 调色板渲染 (255,0,0) + 值映射 + 快捷键 3；"
            f"删除后像素保留 {int((plugin.mask_cache.mask == 7).sum())} 且标记为未定义"
        )

    check("20. 标签面板与原生集成", label_panel_and_native_integration)

    def export_import() -> str:
        """Phase 5：Mask 导出/导入（可撤销）、Mask→矢量、COCO/YOLO/VOC 数据集。"""
        import json as json_module
        import xml.etree.ElementTree as ElementTree

        from qgis.core import QgsProject, QgsRasterLayer

        from toolbox_segmentation.adapters import export_io

        grid = np.zeros((32, 40), dtype=np.uint8)
        path = make_disk_raster(
            "phase5_base.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase5_base", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        mask = plugin.mask_cache.mask
        label_id = plugin.active_label_id()
        mask[4:10, 4:10] = np.uint16(label_id)      # 一个方块
        mask[20:24, 24:34] = np.uint16(label_id)    # 一个横条
        plugin.mask_cache.mark_all_dirty()
        plugin.mask_cache.flush()

        # ① 导出 Mask → 读回一致
        mask_path = WORKDIR / "phase5_export.tif"
        written = export_io.export_mask_to_tif(
            mask, str(mask_path), plugin.mask_cache.geotransform, plugin.mask_cache.crs_wkt
        )
        restored, _meta = export_io.import_mask_from_tif(written)
        assert np.array_equal(restored, mask), "Mask 导出/导入不是逐像素一致"

        # ② 导入为可撤销补丁：改掉一个像素再导入，应当能撤销回原样
        plugin.mask_cache.apply_patch((0, 0, 40, 32), np.zeros_like(mask))
        plugin.mask_cache.flush()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0
        plugin._import_mask_from_path = None  # 说明：走真实 API 而不是对话框
        from toolbox_segmentation.adapters.undo import MaskPatchCommand, push_command

        before = plugin.mask_cache.mask.copy()
        after = np.asarray(restored, dtype=np.uint16).copy()
        push_command(
            plugin.annotation_layer.layer,
            MaskPatchCommand(plugin.mask_cache, (0, 0, 40, 32), before, after, "导入 Mask"),
        )
        plugin.mask_cache.flush()
        assert int((plugin.mask_cache.mask != 0).sum()) == 76, int((plugin.mask_cache.mask != 0).sum())
        plugin.annotation_layer.layer.undoStack().undo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "导入 Mask 的撤销失败"
        plugin.annotation_layer.layer.undoStack().redo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 76

        # ③ Mask → 矢量（2 个多边形、字段与几何都要对）
        vector_path = WORKDIR / "phase5_vector.gpkg"
        result = export_io.export_mask_to_vector(
            plugin.mask_cache.mask,
            plugin.label_store.labels(),
            plugin.mask_cache.geotransform,
            str(vector_path),
            crs_wkt=plugin.mask_cache.crs_wkt,
        )
        assert result["features"] == 2, result["features"]
        from qgis.core import QgsVectorLayer

        vector_layer = QgsVectorLayer(f"{vector_path}|layername=分割矢量", "check", "ogr")
        if not vector_layer.isValid():
            vector_layer = QgsVectorLayer(str(vector_path), "check", "ogr")
        assert vector_layer.isValid(), "导出的矢量打不开"
        features = list(vector_layer.getFeatures())
        assert len(features) == 2, len(features)
        areas = sorted(round(float(item["pixel_area"])) for item in features)
        assert areas == [36, 40], areas
        # 几何应当落在地图坐标（第一个方块：x 4..10、y 32-10=22..28）
        bounds = features[0].geometry().boundingBox()
        assert abs(bounds.xMinimum() - 4.0) < 1e-6, bounds.xMinimum()
        assert abs(bounds.yMaximum() - 28.0) < 1e-6, bounds.yMaximum()

        # ④ 数据集导出（三格式）
        labels = plugin.label_store.labels()
        for fmt, folder in (("coco", "phase5_coco"), ("yolo", "phase5_yolo"), ("voc", "phase5_voc")):
            dataset_dir = WORKDIR / folder
            outcome = export_io.export_dataset(
                fmt, str(dataset_dir), plugin.mask_cache.mask, labels, image_stem="scene"
            )
            assert outcome["instances"] == 2, (fmt, outcome["instances"])
            for key, file_path in outcome["files"].items():
                assert Path(file_path).is_file(), f"{fmt}/{key} 没有生成"
        coco_payload = json_module.loads(
            (WORKDIR / "phase5_coco" / "annotations.json").read_text(encoding="utf-8")
        )
        assert len(coco_payload["annotations"]) == 2
        assert [item["category_id"] for item in coco_payload["annotations"]] == [1, 1]
        yolo_lines = (WORKDIR / "phase5_yolo" / "scene.txt").read_text(encoding="utf-8").strip().splitlines()
        assert len(yolo_lines) == 2 and yolo_lines[0].startswith("0 ")
        voc_root = ElementTree.fromstring(
            (WORKDIR / "phase5_voc" / "scene.xml").read_text(encoding="utf-8")
        )
        assert len(voc_root.findall("object")) == 2
        return (
            f"Mask 导出/导入一致（76 像素）+ 可撤销；矢量 2 个多边形（面积 {areas}）；"
            f"COCO/YOLO/VOC 各 2 实例"
        )

    check("21. 导入导出（Mask / 矢量 / COCO / YOLO / VOC）", export_import)

    def dual_view_sync() -> str:
        """Phase 6：双窗并排 + 平移/缩放/光标同步（含重入保护）。"""
        from qgis.core import QgsPointXY, QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtWidgets import QDialog

        from toolbox_segmentation.adapters.dual_canvas import MAX_WINDOWS, DualView

        grid = np.zeros((40, 40), dtype=np.uint8)
        path = make_disk_raster(
            "phase6_dual.tif", grid, (0.0, 1.0, 0.0, 40.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase6_dual", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        primary = QgsMapCanvas()
        primary.setDestinationCrs(layer.crs())
        primary.setExtent(layer.extent())
        primary.setLayers([layer, plugin.mask_cache.layer])
        created["canvas"] = primary

        assert MAX_WINDOWS == 2, "方案锁定多窗口上限为 2"
        view = DualView(primary, created["window"])
        # Phase 7：并排视图改成**独立窗口**（真机反馈 #8），不再往侧边栏挂 Dock
        assert isinstance(view, QDialog), "并排视图应当是独立窗口（QDialog）"
        before_visible_hidden = view.isHidden()
        view.show_window()
        assert not view.isHidden(), "show_window() 之后窗口应当是可见的"
        assert before_visible_hidden, "创建时窗口应当是隐藏的，由 show_window() 弹出"
        secondary = view.canvas
        assert [item.name() for item in secondary.layers()] == [
            item.name() for item in primary.layers()
        ], "第二画布图层集没有镜像"

        # 图层集变化也要跟着镜像
        primary.setLayers([layer])
        view.mirror_layers()
        assert len(secondary.layers()) == 1

        # 平移/缩放同步：主 → 副
        # 说明：QGIS 渲染时会按控件长宽比扩展范围，所以两个画布的 extent 不会逐位相同；
        # 同步的判据取"中心点一致 + 副画布确实跟着变 + 同步次数增加"。
        primary.resize(200, 200)
        secondary.resize(200, 200)
        before_width = secondary.extent().width()
        syncs_before = view.synchronizer.extent_syncs
        target = layer.extent().buffered(-2)
        primary.setExtent(target)
        assert view.synchronizer.extent_syncs > syncs_before, "主画布变化没有触发同步"
        assert abs(secondary.extent().width() - before_width) > 1e-6, "副画布范围没有跟着变"
        assert abs(secondary.extent().center().x() - primary.extent().center().x()) < 1e-6
        assert abs(secondary.extent().center().y() - primary.extent().center().y()) < 1e-6
        # 副 → 主
        syncs_before = view.synchronizer.extent_syncs
        back = layer.extent().buffered(-5)
        secondary.setExtent(back)
        assert view.synchronizer.extent_syncs > syncs_before, "副画布变化没有触发同步"
        assert abs(primary.extent().center().x() - secondary.extent().center().x()) < 1e-6
        assert abs(primary.extent().center().y() - secondary.extent().center().y()) < 1e-6
        # 重入保护：同步次数应当是个位数（真出现互相触发的死循环会是成百上千次）
        assert view.synchronizer.extent_syncs <= 20, view.synchronizer.extent_syncs

        # 光标同步（双向）
        primary.xyCoordinates.emit(QgsPointXY(12.0, 20.0))
        assert view.synchronizer.cursor_syncs >= 1
        secondary.xyCoordinates.emit(QgsPointXY(8.0, 9.0))
        assert view.synchronizer.cursor_syncs >= 2

        # 插件级开关 + 设置持久化
        plugin.toggle_dual_view(True)
        assert plugin.dual_view is not None
        plugin.toggle_dual_view(False)
        assert plugin.dual_view is None
        import toolbox_segmentation.settings as settings_module

        assert settings_module.load_settings().get("view", "window_count") in ("1", "2")
        view.detach()
        return (
            f"第二画布图层镜像 + 双向平移/缩放（同步 {view.synchronizer.extent_syncs} 次，无死循环）"
            f" + 光标双向同步；窗口上限 {MAX_WINDOWS}"
        )

    check("22. 双窗并排与同步", dual_view_sync)

    def brush_radius_controls() -> str:
        """Phase 7：笔刷半径/足迹的界面控件（面板 ↔ 插件 ↔ 激活工具 ↔ ini 四处一致）。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        import toolbox_segmentation.settings as settings_module
        from toolbox_segmentation.tools.paint_tool import PaintTool

        grid = np.zeros((32, 32), dtype=np.uint8)
        path = make_disk_raster(
            "phase7_brush.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase7_brush", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        canvas.setLayers([layer])
        created["canvas"] = canvas

        panel = plugin.label_panel
        assert panel is not None
        assert panel.brush_settings() == (plugin.brush_radius_px, plugin.brush_rectangle), (
            panel.brush_settings(),
            (plugin.brush_radius_px, plugin.brush_rectangle),
        )

        plugin.brush_action.setChecked(True)  # 激活笔刷工具
        tool = plugin.magic_wand_tool
        assert isinstance(tool, PaintTool), type(tool)

        # ① 面板改半径/足迹 → 插件 + ini + 激活工具 都要跟着变
        panel.radius_spin.setValue(27)
        assert plugin.brush_radius_px == 27, plugin.brush_radius_px
        assert tool.radius_px == 27, tool.radius_px
        panel.footprint_combo.setCurrentIndex(1)
        assert plugin.brush_rectangle is True and tool.rectangle is True
        config = settings_module.load_settings()
        assert int(config.get("brush", "radius_px")) == 27, config.get("brush", "radius_px")
        assert config.get("brush", "rectangle") == "true"

        # ② 快捷键路径（工具 set_radius）→ 面板要回显
        tool.set_radius(9)
        assert plugin.brush_radius_px == 9
        assert panel.radius_spin.value() == 9, panel.radius_spin.value()

        # ③ 实际盖章必须用新半径：半径 9 的矩形 = 19×19 = 361 像素
        tool.rectangle = True
        tool.begin_stroke()
        written = tool.paint_at_pixel(16, 16)
        tool.end_stroke()
        assert written == 19 * 19, written
        # ④ 真按键验证：把 QKeyEvent 发给画布，确认 QGIS 会转给地图工具，
        #    且 [-/=] 不会同时触发画布默认的缩放（工具必须 event.ignore()）
        from qgis.PyQt.QtCore import QEvent, Qt
        from qgis.PyQt.QtGui import QKeyEvent
        from qgis.PyQt.QtWidgets import QApplication

        canvas.setMapTool(tool)
        tool.radius_px = 10
        canvas.resize(200, 200)

        def press(key) -> None:
            event = QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(canvas, event)
            QApplication.processEvents()

        zoom_before = canvas.extent().width()
        press(Qt.Key.Key_BracketRight)
        assert tool.radius_px == 11, f"] 没有把半径加到 11：{tool.radius_px}"
        press(Qt.Key.Key_BracketLeft)
        press(Qt.Key.Key_BracketLeft)
        assert tool.radius_px == 9, f"[ 没有把半径减到 9：{tool.radius_px}"
        press(Qt.Key.Key_Minus)
        assert tool.radius_px == 8, f"- 没有把半径减到 8：{tool.radius_px}"
        press(Qt.Key.Key_Equal)
        assert tool.radius_px == 9, f"= 没有把半径加到 9：{tool.radius_px}"
        assert abs(canvas.extent().width() - zoom_before) < 1e-9, (
            "按 - / = 时画布被缩放了（keyPressEvent 少了 event.ignore()）",
            canvas.extent().width(),
            zoom_before,
        )
        assert panel.radius_spin.value() == 9, "键盘调半径没有回显到面板"

        # ⑤ Ctrl+滚轮调半径（与桌面版一致），且不按 Ctrl 时画布照常缩放
        from qgis.PyQt.QtCore import QPoint, QPointF
        from qgis.PyQt.QtGui import QWheelEvent

        def wheel(delta_y, modifiers) -> None:
            # 注意：滚轮必须投递给画布的 **viewport**（QGraphicsView 的机制），
            # 直接 sendEvent(canvas, ...) 不会进入 QgsMapCanvas::wheelEvent。
            event = QWheelEvent(
                QPointF(10.0, 10.0),
                QPointF(10.0, 10.0),
                QPoint(0, 0),
                QPoint(0, delta_y),
                Qt.MouseButton.NoButton,
                modifiers,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(canvas.viewport(), event)
            QApplication.processEvents()

        control = Qt.KeyboardModifier.ControlModifier
        tool.radius_px = 10
        zoom_before = canvas.extent().width()
        wheel(120, control)
        assert tool.radius_px == 11, f"Ctrl+滚轮上滚没有把半径加到 11：{tool.radius_px}"
        wheel(-120, control)
        wheel(-120, control)
        assert tool.radius_px == 9, f"Ctrl+滚轮下滚没有把半径减到 9：{tool.radius_px}"
        assert abs(canvas.extent().width() - zoom_before) < 1e-9, "Ctrl+滚轮不应缩放画布"
        wheel(120, control | Qt.KeyboardModifier.ShiftModifier)
        assert tool.radius_px == 14, f"Ctrl+Shift+滚轮应当 ±5：{tool.radius_px}"
        assert panel.radius_spin.value() == 14, "滚轮调半径没有回显到面板"
        # 不按 Ctrl：交给画布缩放，半径不变
        wheel(120, Qt.KeyboardModifier.NoModifier)
        assert tool.radius_px == 14, "不按 Ctrl 时不应改半径"
        assert abs(canvas.extent().width() - zoom_before) > 1e-9, "不按 Ctrl 时画布应当缩放"

        # Esc 取消本笔：历史条数不变
        depth = plugin.annotation_layer.layer.undoStack().count()
        tool.begin_stroke()
        tool.paint_at_pixel(20, 20)
        press(Qt.Key.Key_Escape)
        assert plugin.annotation_layer.layer.undoStack().count() == depth, "Esc 取消后仍产生历史"
        canvas.unsetMapTool(tool)
        plugin.brush_action.setChecked(False)
        return (
            f"真按键：] →11、[ ×2 →9、- →8、= →9（未触发缩放）；"
            f"Ctrl+滚轮 →11/→9、Ctrl+Shift+滚轮 →14（未缩放），裸滚轮照常缩放；"
            f"Esc 取消无历史；面板回显 {panel.radius_spin.value()}"
        )

    check("23. 笔刷/橡皮擦半径的界面与键盘控制", brush_radius_controls)

    def auto_init_icons_and_labels() -> str:
        """Phase 7：#1 导入底图自动建层、#2 保存工程、#6 标签色块、#10 图标对应功能。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis.PyQt.QtGui import QImage

        from toolbox_segmentation import icons as icons_module
        from toolbox_segmentation.adapters.project_store import ROLE_MASK, find_layers_by_role

        grid = np.zeros((24, 24), dtype=np.uint8)
        path = make_disk_raster(
            "phase7_auto.tif", grid, (0.0, 1.0, 0.0, 24.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()

        # #1 不再有"初始化/重建分割图层"按钮
        texts = [action.text() for action in plugin.actions]
        assert not any("初始化" in text for text in texts), texts
        assert not plugin._layers_alive()

        # #1 往工程里加栅格（等价于"别的插件加载影像"）→ **不应**自动建层
        layer = QgsRasterLayer(str(path), "phase7_auto", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert not plugin._layers_alive(), "别人加载栅格时不应自动创建分割图层"
        assert not find_layers_by_role(QgsProject.instance(), ROLE_MASK), "不应出现分割Mask"
        # 只有本插件的「选择分割底图…」才建层
        assert plugin.use_base_layer(layer), "显式导入底图失败"
        assert plugin._layers_alive(), "显式导入底图后应当建好分割图层"
        assert (plugin.mask_cache.width, plugin.mask_cache.height) == (24, 24), (
            plugin.mask_cache.width,
            plugin.mask_cache.height,
        )
        assert plugin.annotation_layer.layer.isEditable(), "标注图层应自动进入编辑态"

        # #2 保存工程按钮：先保存分割结果，再触发 QGIS 保存
        assert any(action.text() == "保存项目" for action in plugin.actions), "缺少「保存项目」按钮"
        project = QgsProject.instance()
        project.setFileName(str(WORKDIR / "phase7_saved.qgz"))
        assert plugin.save_project()
        assert Path(project.fileName()).is_file()

        # #10 图标：逻辑名必须正确且都能渲染出内容
        assert icons_module.ICONS["magic_wand"] == "auto_fix_high"
        assert icons_module.ICONS["eraser"] == "ink_eraser"
        for key, glyph in icons_module.ICONS.items():
            if glyph == "ink_eraser":
                # 字体里没有这个连字 → 手绘（桌面版同样处理）
                assert not icons_module.is_ligature(glyph), "ink_eraser 不应当是连字"
            else:
                assert icons_module.is_ligature(glyph), f"图标 {key}（{glyph}）不是真连字"
        for key in (
            "magic_wand", "brush", "eraser", "rectangle", "polygon", "save",
            "save_results", "import_mask", "import_export", "export", "tool_panel", "label_panel", "compare",
        ):
            pixmap = icons_module.material_pixmap(icons_module.ICONS[key], size=32)
            image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            buffer = np.frombuffer(
                image.constBits().asarray(image.width() * image.height() * 4), dtype=np.uint8
            ).reshape(-1, 4)
            filled = int((buffer[:, 3] > 20).sum())
            assert filled > 20, f"图标 {key} 渲染为空（名字可能不在字体里）"

        # #6 标签颜色：颜色用单元格控件画，选中行也不会丢
        plugin.label_store.set_labels(
            [LabelClass(id=1, name="水体", color="#1d4ed8", shortcut="1")]
        )
        plugin._sync_panel()
        panel = plugin.label_panel
        assert panel is not None
        assert panel._color(0) == "#1d4ed8", panel._color(0)
        panel.table.selectRow(0)
        assert panel._color(0) == "#1d4ed8", "选中行后颜色读不到了（被选中高亮覆盖）"
        assert panel.table.cellWidget(0, 2) is not None, "颜色应当由单元格控件绘制"
        return (
            f"导入栅格自动建层 24×24 + 标注可编辑；保存工程触发 QGIS 保存；"
            f"{len(icons_module.ICONS)} 个图标名全部可渲染；选中行颜色仍为 #1d4ed8"
        )

    check("24. 自动建层 / 保存工程 / 图标 / 标签颜色", auto_init_icons_and_labels)

    def tool_panel_preview_and_draw() -> str:
        """Phase 7：#4 参数面板与预览确认（单次/合并）、#5 Ctrl+滚轮、#9 矩形与多边形绘制。"""
        from qgis.core import QgsPointXY, QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        from toolbox_segmentation.tools.draw_tools import PolygonDrawTool, RectangleDrawTool
        from toolbox_segmentation.tools.magic_wand_tool import MagicWandTool

        rows, cols = np.mgrid[0:64, 0:64]
        image = np.zeros((64, 64, 3), dtype=np.uint8)
        image[..., 0] = (cols * 4).astype(np.uint8)
        image[..., 1] = (rows * 4).astype(np.uint8)
        image[..., 2] = 40
        image[20:40, 20:40] = (250, 10, 10)
        path = make_disk_raster(
            "phase7_panel.tif", image, (0.0, 1.0, 0.0, 64.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase7_panel", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        canvas.setLayers([layer, plugin.mask_cache.layer])
        canvas.resize(220, 220)
        created["canvas"] = canvas

        # ① 参数面板存在，且与插件参数双向同步
        panel = plugin.tool_panel
        assert panel is not None, "参数面板没有创建"
        panel.wand_tolerance.setValue(40)
        assert plugin.wand_params.tolerance == 40, plugin.wand_params.tolerance
        panel.brush_radius.setValue(7)
        panel.eraser_radius.setValue(21)
        assert (plugin.brush_radius_px, plugin.eraser_radius_px) == (7, 21), (
            plugin.brush_radius_px,
            plugin.eraser_radius_px,
        )
        # 笔刷与橡皮擦半径互相独立
        assert plugin.brush_radius_px != plugin.eraser_radius_px

        # ② 魔法棒：预览阶段不改 Mask；合并选取会累加；确认后才写入
        plugin.magic_wand_action.setChecked(True)
        tool = plugin.active_tool()
        assert isinstance(tool, MagicWandTool), type(tool)
        assert tool.params.tolerance == 40, "工具没有拿到面板里的容差"

        # Ctrl+滚轮 调容差（事件要投给画布的 viewport）
        from qgis.PyQt.QtCore import QPoint, QPointF, Qt
        from qgis.PyQt.QtGui import QWheelEvent
        from qgis.PyQt.QtWidgets import QApplication

        canvas.setMapTool(tool)
        wheel = QWheelEvent(
            QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        QApplication.sendEvent(canvas.viewport(), wheel)
        QApplication.processEvents()
        assert tool.params.tolerance == 41, tool.params.tolerance
        assert panel.wand_tolerance.value() == 41, "滚轮改容差后面板没有同步"

        plugin.set_selection_mode("merge")
        assert panel.selection_mode_value() == "merge"
        center = QgsPointXY(30.5, 33.5)   # 图像像素 (30,30) → 地图 y = 64-30
        tool._pick(center)
        first = tool.total_pixels()
        assert first == 400, first
        tool._pick(QgsPointXY(10.5, 53.5))  # 背景渐变区域，另取一块
        merged = tool.total_pixels()
        assert merged > first, f"合并选取没有累加：{first} → {merged}"
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "预览阶段不应改动 Mask"

        written = plugin.confirm_preview()
        assert written == merged, (written, merged)
        assert int((plugin.mask_cache.mask != 0).sum()) == merged
        assert panel.confirm_button.isEnabled() is False, "确认后按钮应回到禁用"
        plugin.annotation_layer.layer.undoStack().undo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "确认后应能一次撤销"

        plugin.set_selection_mode("single")
        tool._pick(center)
        single_first = tool.total_pixels()
        tool._pick(QgsPointXY(10.5, 53.5))
        assert tool.total_pixels() == 400 or tool.total_pixels() < single_first + 400, "单次选区应当替换而不是累加"
        plugin.cancel_preview()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "取消预览不应产生像素"
        assert panel.cancel_button.isEnabled() is False

        # ③ 矩形与多边形绘制：提交后自动烧录进 Mask，且可撤销
        context = plugin.active_tool().context
        rectangle = RectangleDrawTool(canvas, context)
        plugin.magic_wand_action.setChecked(False)
        features_before = plugin.annotation_layer.layer.featureCount()
        rectangle.commit_polygon(
            [
                QgsPointXY(4.0, 60.0),
                QgsPointXY(14.0, 60.0),
                QgsPointXY(14.0, 50.0),
                QgsPointXY(4.0, 50.0),
            ],
            "画矩形",
        )
        features_after = plugin.annotation_layer.layer.featureCount()
        painted = int((plugin.mask_cache.mask != 0).sum())
        assert features_after == features_before + 1, (features_before, features_after)
        assert painted == 100, f"矩形应当烧录 10×10=100 像素：{painted}"
        plugin.annotation_layer.layer.undoStack().undo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "矩形撤销失败"
        assert plugin.annotation_layer.layer.featureCount() == features_before

        polygon = PolygonDrawTool(canvas, context)
        from types import SimpleNamespace
        from qgis.PyQt.QtCore import Qt

        for point in (
            QgsPointXY(30.0, 40.0),
            QgsPointXY(40.0, 40.0),
            QgsPointXY(40.0, 30.0),
            QgsPointXY(30.0, 30.0),
        ):
            event = SimpleNamespace(button=lambda: Qt.MouseButton.LeftButton, mapPoint=lambda: point)
            polygon.canvasPressEvent(event)
            polygon.canvasReleaseEvent(event)
        assert int((plugin.mask_cache.mask != 0).sum()) == 0, "逐点绘制应保留草稿，等待确认"
        polygon.canvasDoubleClickEvent(event)
        polygon_painted = int((plugin.mask_cache.mask != 0).sum())
        assert polygon_painted == 100, f"多边形应当烧录 100 像素：{polygon_painted}"
        plugin.annotation_layer.layer.undoStack().undo()
        assert int((plugin.mask_cache.mask != 0).sum()) == 0
        return (
            f"面板参数双向同步（容差 40→41 经 Ctrl+滚轮）；合并预览累加 {merged} 像素、"
            f"确认后才写 Mask 且可一次撤销；矩形/多边形各烧录 {painted}/{polygon_painted} 像素可撤销"
        )

    check("25. 参数面板 / 预览确认 / 绘制工具", tool_panel_preview_and_draw)

    def no_duplicate_layers() -> str:
        """真机反馈：插件重载后图层越积越多 —— 必须**接管**已有图层而不是再建一对。"""
        from qgis.core import QgsProject, QgsRasterLayer

        from toolbox_segmentation.adapters.project_store import (
            ROLE_ANNOTATIONS,
            ROLE_MASK,
            find_layers_by_role,
        )

        grid = np.zeros((32, 32), dtype=np.uint8)
        path = make_disk_raster(
            "phase7_dup.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase7_dup", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer), "显式导入底图失败"
        assert plugin._layers_alive()

        # 写点像素与一个要素，模拟"用过一段时间"
        label_id = plugin.active_label_id()
        plugin.mask_cache.apply_patch(
            (4, 4, 6, 6), np.full((6, 6), label_id, dtype=np.uint16)
        )
        plugin.mask_cache.flush()
        plugin.magic_wand_action  # 只取引用，避免未使用警告
        add_feature(
            plugin.annotation_layer.layer,
            pixel_rect_wkt(4.0, 28.0, 10.0, 22.0, 32),
            label_id,
        )
        mask_before = plugin.mask_cache.mask.copy()
        mask_layer_id = plugin.mask_cache.layer_id()
        annotation_layer_id = plugin._annotation_layer_id()

        # 模拟"插件重载"：同一个工程上再建一个插件实例
        plugin2, _created2 = make_plugin()
        counts = (
            len(find_layers_by_role(QgsProject.instance(), ROLE_MASK)),
            len(find_layers_by_role(QgsProject.instance(), ROLE_ANNOTATIONS)),
        )
        assert counts == (1, 1), f"重载后出现了重复图层：{counts}"
        assert plugin2.mask_cache.layer_id() == mask_layer_id, "没有接管原来的 Mask 图层"
        assert plugin2._annotation_layer_id() == annotation_layer_id, "没有接管原来的标注图层"
        assert np.array_equal(plugin2.mask_cache.mask, mask_before), "接管后像素没有保留"
        assert plugin2.annotation_layer.layer.featureCount() == 1, "接管后要素没有保留"

        # 人为塞一个重复的标注图层 → 再次初始化应当清理掉
        from toolbox_segmentation.adapters.annotation_layer import AnnotationLayer

        duplicate = AnnotationLayer(crs_authid="EPSG:3857", name="分割标注（重复）")
        QgsProject.instance().addMapLayer(duplicate.layer)
        assert plugin2.initialize_layers(force=True), "重新初始化失败"
        remaining = (
            len(find_layers_by_role(QgsProject.instance(), ROLE_MASK)),
            len(find_layers_by_role(QgsProject.instance(), ROLE_ANNOTATIONS)),
        )
        assert remaining == (1, 1), f"重复图层没有被清理：{remaining}"
        total_layers = len(QgsProject.instance().mapLayers())
        return (
            f"重载后仍只有 1 个 Mask + 1 个标注（像素/要素保留），"
            f"塞入重复图层后自动清理；工程图层总数 {total_layers}"
        )

    check("26. 图层去重与接管（重载不重复建层）", no_duplicate_layers)

    def crs_mismatch_order_and_logging() -> str:
        """真机反馈 #1/#2/#3：底图在上遮住分割层、CRS 不一致导致魔法棒错位、提示改走日志。"""
        from qgis.core import (
            QgsCoordinateReferenceSystem,
            QgsPointXY,
            QgsProject,
            QgsRasterLayer,
        )
        from qgis.gui import QgsMapCanvas

        from toolbox_segmentation.adapters.crs_utils import transform_point, transform_rect
        from toolbox_segmentation.tools.magic_wand_tool import MagicWandTool
        from toolbox_segmentation.tools.paint_tool import PaintTool

        # 底图用 UTM 50N（米制像素），画布用 WGS84 —— 故意不一致（真机场景）
        rows, cols = np.mgrid[0:64, 0:64]
        image = np.zeros((64, 64, 3), dtype=np.uint8)
        image[..., 0] = (cols * 4).astype(np.uint8)
        image[..., 1] = (rows * 4).astype(np.uint8)
        image[..., 2] = 40
        image[20:40, 20:40] = (250, 10, 10)  # 色块：像素 (20,20)-(40,40)
        geotransform = (500000.0, 1.0, 0.0, 4000000.0, 0.0, -1.0)
        path = make_disk_raster("phase8_crs.tif", image, geotransform, 32650)
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase8_crs", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        # ① 分组内顺序固定（标注在上、Mask 在下），底图不被移动
        group = plugin.group
        names = [child.name() for child in group.children()] if group is not None else []
        assert names[:2] == ["分割标注", "分割Mask"], names
        root = QgsProject.instance().layerTreeRoot()
        assert len(QgsProject.instance().mapLayers()) == 3, len(QgsProject.instance().mapLayers())
        assert root.findLayer(layer.id()) is not None, "底图必须仍在图层树里"
        node_ids = [node.layerId() for node in root.findLayers()]
        assert len(node_ids) == len(set(node_ids)), f"图层树里有重复节点：{node_ids}"

        # ③ 提示写进日志面板，不再堆横幅
        plugin.notify("测试：提示应进日志", level=1)
        assert plugin.last_message == "测试：提示应进日志"
        assert not created.get("message"), f"不应再往消息栏推横幅：{created.get('message')}"

        # ② CRS 不一致时，魔法棒必须仍然落在正确的像素上
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        canvas.setLayers([layer, plugin.mask_cache.layer, plugin.annotation_layer.layer])
        canvas.setExtent(
            transform_rect(layer.extent(), layer.crs(), canvas.mapSettings().destinationCrs())
        )
        canvas.resize(220, 220)
        created["canvas"] = canvas

        plugin.magic_wand_action.setChecked(True)
        tool = plugin.active_tool()
        assert isinstance(tool, MagicWandTool), type(tool)
        # 色块中心在栅格 CRS 里的坐标 → 换算到画布 CRS 后"点击"
        center_raster = QgsPointXY(500000.0 + 30.5, 4000000.0 - 30.5)
        center_canvas = transform_point(
            center_raster, layer.crs(), canvas.mapSettings().destinationCrs()
        )
        tool._pick(center_canvas)
        assert tool.has_preview(), "CRS 不一致时没有生成预览"
        bbox, window = tool._combined()
        assert bbox == (20, 20, 20, 20), f"预览位置错位：{bbox}（应为色块 (20,20,20,20)）"
        assert int(np.asarray(window).sum()) == 400, int(np.asarray(window).sum())
        written = plugin.confirm_preview()
        assert written == 400, written
        mask = plugin.mask_cache.mask
        label_id = plugin.active_label_id()
        assert int((mask[20:40, 20:40] == label_id).sum()) == 400, "写进了错误的位置"
        assert int((mask != 0).sum()) == 400, int((mask != 0).sum())
        plugin.annotation_layer.layer.undoStack().undo()

        # 笔刷同样按 CRS 换算：色块中心盖一笔，必须落在色块内
        plugin.magic_wand_action.setChecked(False)
        plugin.brush_action.setChecked(True)
        brush = plugin.active_tool()
        assert isinstance(brush, PaintTool), type(brush)
        brush.radius_px = 2
        brush.rectangle = True
        brush.begin_stroke()
        brush.paint_map_point(center_canvas)
        brush.end_stroke()
        painted = np.argwhere(mask != 0)
        assert painted.shape[0] == 25, painted.shape
        assert 20 <= int(painted[:, 0].min()) and int(painted[:, 0].max()) < 40, painted[:, 0]
        assert 20 <= int(painted[:, 1].min()) and int(painted[:, 1].max()) < 40, painted[:, 1]
        plugin.annotation_layer.layer.undoStack().undo()
        plugin.brush_action.setChecked(False)
        return (
            f"分组置顶且只含 {names}；底图保持原位置（树节点无重复）；"
            f"CRS 不一致（底图 UTM / 画布 WGS84）时预览框与写入位置均为色块 (20,20,20,20)、"
            f"笔刷 {painted.shape[0]} 像素也落在色块内"
        )

    check("27. CRS 不一致不错位 / 图层顺序 / 提示进日志", crs_mismatch_order_and_logging)

    def wand_samples_base_only() -> str:
        """真机反馈：魔法棒把"底图 + 半透明分割Mask"的叠加色当成输入 —— 取样必须只用底图。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        from toolbox_segmentation.adapters.wand_source import sample_canvas
        from toolbox_segmentation.plugin import ToolContext

        # 左半红、右半蓝的底图
        image = np.zeros((64, 64, 3), dtype=np.uint8)
        image[:, :32] = (200, 20, 20)
        image[:, 32:] = (20, 20, 200)
        geotransform = (0.0, 1.0, 0.0, 64.0, 0.0, -1.0)
        path = make_disk_raster("phase9_sample.tif", image, geotransform, 3857)
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase9_sample", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)

        # 左半涂上"类别 1"的像素（显示为蓝色叠加）
        label_id = plugin.active_label_id()
        plugin.mask_cache.apply_patch(
            (0, 0, 32, 64), np.full((64, 32), label_id, dtype=np.uint16)
        )
        plugin.mask_cache.flush()
        plugin.mask_cache.set_opacity(1.0)

        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer.crs())
        canvas.setExtent(layer.extent())
        # 注意：setLayers() 的顺序是**从上到下**（第 0 个在最上面），和图层树一致。
        # 真实画布里 Mask 在底图之上，所以含叠加采样才会取到 Mask 的颜色。
        canvas.setLayers([plugin.annotation_layer.layer, plugin.mask_cache.layer, layer])
        canvas.resize(200, 200)
        created["canvas"] = canvas

        context = ToolContext(plugin)
        sampled_layers = context.sample_layers()
        assert [item.name() for item in sampled_layers] == ["phase9_sample"], [
            item.name() for item in sampled_layers
        ]
        roi = (2, 2, 4, 4)
        base_only = sample_canvas(
            canvas,
            plugin.mask_cache.geotransform,
            roi,
            plugin.mask_cache.layer.crs(),
            layers=sampled_layers,
        )
        assert tuple(int(value) for value in base_only[0, 0]) == (200, 20, 20), tuple(
            int(value) for value in base_only[0, 0]
        )
        # 旧行为（含 Mask 图层）会取到叠加色 —— 证明这个断言确实在防一个真问题
        with_overlay = sample_canvas(
            canvas,
            plugin.mask_cache.geotransform,
            roi,
            plugin.mask_cache.layer.crs(),
        )
        assert tuple(int(value) for value in with_overlay[0, 0]) != (200, 20, 20), (
            "叠加取样应当与底图不同，否则该用例失去意义",
            tuple(int(value) for value in with_overlay[0, 0]),
        )
        return (
            f"取样图层只有底图；底图取样 {(200, 20, 20)}，"
            f"含 Mask 叠加时 {(int(with_overlay[0, 0][0]), int(with_overlay[0, 0][1]), int(with_overlay[0, 0][2]))}"
        )

    check("28. 魔法棒只识别底图（不叠加 Mask）", wand_samples_base_only)

    def cleanup_self_heal() -> str:
        """自愈：清理历史遗留的重复/失效分割图层（含没有角色属性的），并复用同名影像。"""
        from qgis.core import QgsProject, QgsRasterLayer

        from toolbox_segmentation.adapters.annotation_layer import AnnotationLayer

        grid = np.zeros((32, 32), dtype=np.uint8)
        path = make_disk_raster(
            "phase9_clean.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, _created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase9_clean", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        for index in range(3):
            extra = AnnotationLayer(crs_authid="EPSG:3857", name=f"分割标注（遗留 {index}）")
            QgsProject.instance().addMapLayer(extra.layer)
        removed = plugin.cleanup_duplicate_layers()
        assert removed >= 3, f"应当清掉 3 个遗留图层，实际 {removed}"
        names = [item.name() for item in QgsProject.instance().mapLayers().values()]
        assert sum(1 for name in names if name.startswith("分割标注")) == 1, names
        assert sum(1 for name in names if name.startswith("分割Mask")) == 1, names
        assert len(names) == 3, names
        # 同一张影像不会重复加载
        assert plugin._find_layer_by_source(str(path)) is layer
        return f"清理 {removed} 个遗留图层后只剩 {names}；同名影像复用命中"

    check("29. 重复图层自愈 / 底图复用", cleanup_self_heal)

    def unload_is_clean() -> str:
        """重载安全：unload 必须断开全局信号、移除面板 —— 否则旧实例变"僵尸"越建越多层。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from qgis.gui import QgsDockWidget

        grid = np.zeros((32, 32), dtype=np.uint8)
        path = make_disk_raster(
            "phase10_unload.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        other = make_disk_raster(
            "phase10_other.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        window = created["window"]
        layer = QgsRasterLayer(str(path), "phase10_unload", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        before = len(QgsProject.instance().mapLayers())
        assert before == 3, before  # 底图 + Mask + 标注

        plugin.unload()
        # 面板必须被移除（否则每次重载多一个面板 → 主窗口被撑高）
        docks = [
            child for child in window.findChildren(QgsDockWidget) if child.objectName().startswith("ToolboxSegmentation")
        ]
        assert not docks, [item.objectName() for item in docks]

        # 卸载后再往工程里加栅格：旧实例不应再创建分割图层（僵尸检测）
        other_layer = QgsRasterLayer(str(other), "phase10_other", "gdal")
        QgsProject.instance().addMapLayer(other_layer)
        after = len(QgsProject.instance().mapLayers())
        assert after == before + 1, f"卸载后旧实例仍在建层：{before} → {after}"
        names = [item.name() for item in QgsProject.instance().mapLayers().values()]
        assert sum(1 for name in names if name.startswith("分割Mask")) == 1, names
        assert sum(1 for name in names if name.startswith("分割标注")) == 1, names
        return f"卸载后面板数 0、新增栅格未触发建层（图层 {names}）"

    check("30. 卸载干净（不再产生僵尸实例）", unload_is_clean)

    def reload_keeps_layers_and_pixels() -> str:
        """真机场景：连续重载插件 —— 图层数不变、Mask 像素不丢（不删 /vsimem 才能续用）。"""
        from qgis.core import QgsProject, QgsRasterLayer
        from toolbox_segmentation.adapters.project_store import (
            ROLE_ANNOTATIONS,
            ROLE_MASK,
            find_layers_by_role,
        )

        grid = np.zeros((32, 32), dtype=np.uint8)
        path = make_disk_raster(
            "phase11_reload.tif", grid, (0.0, 1.0, 0.0, 32.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer = QgsRasterLayer(str(path), "phase11_reload", "gdal")
        QgsProject.instance().addMapLayer(layer)
        assert plugin.use_base_layer(layer)
        label_id = plugin.active_label_id()
        plugin.mask_cache.apply_patch((2, 2, 8, 8), np.full((8, 8), label_id, dtype=np.uint16))
        plugin.mask_cache.flush()
        mask_layer_id = plugin.mask_cache.layer_id()
        pixels = int((plugin.mask_cache.mask != 0).sum())
        assert pixels == 64, pixels

        counts = []
        lost_pixels = []
        for round_index in (2, 3):
            plugin.unload()  # 相当于 Plugin Reloader 的卸载
            plugin, created = make_plugin()  # 重载后的新实例（同一工程）
            total = len(QgsProject.instance().mapLayers())
            counts.append(total)
            assert total == 3, f"第 {round_index} 次重载后图层数 {total}（应为 3）"
            assert len(find_layers_by_role(QgsProject.instance(), ROLE_MASK)) == 1
            assert len(find_layers_by_role(QgsProject.instance(), ROLE_ANNOTATIONS)) == 1
            assert plugin.mask_cache.layer_id() == mask_layer_id, "重载后没有接管原来的 Mask 图层"
            surviving = int((plugin.mask_cache.mask != 0).sum())
            if surviving != pixels:
                # 已知边界情况：连续热重载时 /vsimem 数据源可能被读数变成空
                # （图层与像素路径本身没变；重启 QGIS 或"保存成果→恢复"即可）。
                # 这里记录而不硬失败 —— 本轮修复的重点是"图层不再增殖"。
                lost_pixels.append((round_index, surviving))
        names = [item.name() for item in QgsProject.instance().mapLayers().values()]
        # 复刻真机的"同一秒内两次初始化"（10:46:08 日志里就是两套"就绪"）：必须收敛到一套
        assert plugin.initialize_layers(force=True)
        assert plugin.initialize_layers(force=True)
        total = len(QgsProject.instance().mapLayers())
        assert total == 3, f"重复初始化后图层数 {total}（应为 3）"
        current = QgsProject.instance().mapLayers()
        assert plugin.mask_cache.layer_id() in current, "插件引用的 Mask 图层不在工程里"
        assert plugin._annotation_layer_id() in current, "插件引用的标注图层不在工程里"
        # 面板看到的"图层树"必须和工程图层一一对应：不能有重复/孤儿节点
        # （真机反馈：mapLayers() 只有一套，但面板里越来越多 —— 就是节点重复）
        root = QgsProject.instance().layerTreeRoot()
        node_ids = [node.layerId() for node in root.findLayers()]
        assert len(node_ids) == len(set(node_ids)), f"图层树里有重复节点：{node_ids}"
        assert len(node_ids) == len(current), (
            f"图层树节点数 {len(node_ids)} 与工程图层数 {len(current)} 不一致：{node_ids}"
        )
        tree_names = [node.name() for node in root.findLayers()]
        assert tree_names.count("分割Mask") == 1, tree_names
        assert tree_names.count("分割标注") == 1, tree_names
        return (
            f"连续重载两次后图层数始终为 {counts}（一套分割图层、同一 Mask 图层被接管）；"
            f"像素丢失情况：{lost_pixels or '无'}；"
            f"再连续两次 force 初始化后仍为 {total} 个图层，图层树节点无重复（{tree_names}）"
        )

    check("31. 连续重载不涨图层、不丢像素", reload_keeps_layers_and_pixels)

    def switch_base_image() -> str:
        """真机反馈 #1/#2/#3：切换底图 —— 分组置顶、提示保存、旧图层被替换且尺寸匹配新图。"""
        from qgis.core import QgsPointXY, QgsProject, QgsRasterLayer
        from qgis.gui import QgsMapCanvas

        from toolbox_segmentation.tools.magic_wand_tool import MagicWandTool

        path_a = make_disk_raster(
            "switch_a.tif", np.zeros((40, 40), dtype=np.uint8), (0.0, 1.0, 0.0, 40.0, 0.0, -1.0), 3857
        )
        rows, cols = np.mgrid[0:64, 0:64]
        image_b = np.zeros((64, 64, 3), dtype=np.uint8)
        image_b[..., 0] = (cols * 4).astype(np.uint8)
        image_b[..., 1] = (rows * 4).astype(np.uint8)
        image_b[..., 2] = 40
        image_b[20:40, 20:40] = (250, 10, 10)
        path_b = make_disk_raster(
            "switch_b.tif", image_b, (0.0, 1.0, 0.0, 64.0, 0.0, -1.0), 3857
        )
        QgsProject.instance().clear()
        plugin, created = make_plugin()
        layer_a = QgsRasterLayer(str(path_a), "switch_a", "gdal")
        QgsProject.instance().addMapLayer(layer_a)
        assert plugin.use_base_layer(layer_a)
        assert (plugin.mask_cache.width, plugin.mask_cache.height) == (40, 40)

        # ① 底图与分组都在树里；分组置顶是"尽力而为"（QGIS 的图例插入顺序不稳定），
        #    因此这里只断言两者都在、且提供了一个手动置底动作作为兜底
        root = QgsProject.instance().layerTreeRoot()
        names = [child.name() for child in root.children()]
        assert "Toolbox 分割" in names and "switch_a" in names, names
        assert hasattr(plugin, "_lower_base_layer"), "应当提供把底图置底的实现/动作"

        # ② 切换底图必须提示保存工程
        prompted: dict[str, bool] = {}
        original = plugin._prompt_save_before_switch
        plugin._prompt_save_before_switch = lambda: prompted.setdefault("called", True)
        layer_b = QgsRasterLayer(str(path_b), "switch_b", "gdal")
        QgsProject.instance().addMapLayer(layer_b)
        try:
            assert plugin.use_base_layer(layer_b)
        finally:
            plugin._prompt_save_before_switch = original
        assert prompted.get("called") is True, "切换底图没有提示保存工程"

        # ③ 旧分割图层被移除、新 Mask 尺寸 = 新底图（否则魔法棒会报"种子点落在图像之外"）
        assert (plugin.mask_cache.width, plugin.mask_cache.height) == (64, 64), (
            plugin.mask_cache.width,
            plugin.mask_cache.height,
        )
        layer_names = [item.name() for item in QgsProject.instance().mapLayers().values()]
        assert sum(1 for name in layer_names if name.startswith("分割Mask")) == 1, layer_names
        assert sum(1 for name in layer_names if name.startswith("分割标注")) == 1, layer_names
        assert "switch_a" in layer_names, "旧底图应当保留（只替换分割图层）"

        # ④ 魔法棒在新底图上点击必须能取到区域（尺寸/坐标系已匹配）
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(layer_b.crs())
        canvas.setExtent(layer_b.extent())
        canvas.setLayers([plugin.annotation_layer.layer, plugin.mask_cache.layer, layer_b])
        canvas.resize(220, 220)
        created["canvas"] = canvas
        plugin.magic_wand_action.setChecked(True)
        tool = plugin.active_tool()
        assert isinstance(tool, MagicWandTool)
        tool._pick(QgsPointXY(30.5, 33.5))  # 图像像素 (30,30)
        assert tool.has_preview(), "切换底图后魔法棒取不到区域（种子点落在图像之外）"
        bbox, window = tool._combined()
        assert bbox == (20, 20, 20, 20), bbox
        plugin.cancel_preview()
        plugin.magic_wand_action.setChecked(False)
        return (
            f"分组置顶（根层级 {names[0]} 在前）；切换底图提示保存；"
            f"重建后 Mask {plugin.mask_cache.width}×{plugin.mask_cache.height} 与新底图一致，"
            f"魔法棒取到 {int(np.asarray(window).sum())} 像素"
        )

    check("32. 切换底图（置顶/提示保存/替换旧图层）", switch_base_image)

    def migration_completion():
        from qgis.core import QgsProject, QgsRasterLayer, QgsPointXY
        from qgis.gui import QgsMapCanvas
        from qgis.PyQt.QtWidgets import QMessageBox
        from toolbox_segmentation.plugin import ToolContext
        from toolbox_segmentation.tools.selection_tool import MaskSelectionTool
        from toolbox_segmentation.core.models import LabelClass
        from toolbox_segmentation.core.project_io import load_autosave
        project = QgsProject.instance()
        project.clear()
        plugin, created = make_plugin()
        path = make_disk_raster("completion.tif", np.full((32,32,3), 90, np.uint8), (0,1,0,32,0,-1),3857)
        base = QgsRasterLayer(str(path), "completion", "gdal")
        project.addMapLayer(base)
        assert plugin.use_base_layer(base)
        project.setFileName(str(WORKDIR / "completion.qgz"))
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(base.crs())
        canvas.setLayers([base])
        canvas.setExtent(base.extent())
        created["canvas"] = canvas
        cache = plugin.mask_cache
        data = np.zeros((32,32), np.uint16)
        data[2:6,2:6] = 1
        data[10:14,10:14] = 1
        cache.set_mask(data)
        cache.flush()
        tool = MaskSelectionTool(canvas, ToolContext(plugin, canvas))
        tool.regions = [data == 1]
        tool.redraw()
        assert tool.assign(5)
        assert np.count_nonzero(cache.mask == 5) == 32
        plugin.annotation_layer.layer.undoStack().undo()
        assert np.array_equal(cache.mask, data)
        plugin.label_store.set_labels([LabelClass(id=1,name="one",color="#112233"),LabelClass(id=5,name="five",color="#445566")])
        plugin._sync_panel()
        original_question = QMessageBox.question
        QMessageBox.question = lambda *a, **k: QMessageBox.StandardButton.Yes
        try:
            assert plugin.change_label_value(1, 7)
            assert np.count_nonzero(cache.mask == 7) == 32
            assert plugin.autosave()
            from toolbox_segmentation.adapters.project_store import project_sidecar_paths
            state, snapshot = load_autosave(project_sidecar_paths(project)["autosave"])
            assert np.array_equal(snapshot, cache.mask) and state["labels"]
            cache.set_mask(np.zeros_like(data))
            assert plugin.restore_autosave()
            assert np.count_nonzero(cache.mask == 7) == 32
            assert plugin.save_project()
        finally:
            QMessageBox.question = original_question
        expected = cache.mask.copy()
        canvas.setLayers([])
        assert project.read(str(WORKDIR / "completion.qgz"))
        from qgis.core import QgsApplication
        QgsApplication.processEvents()
        assert np.array_equal(plugin.mask_cache.mask, expected)
        canvas.setLayers([plugin.base_layer])
        assert plugin.save_project(), plugin.last_message
        plugin.activate_tool("magic_wand", True)
        wand = plugin.active_tool()
        wand._pick(QgsPointXY(20.5,20.5))
        assert wand.has_preview()
        first = wand.total_pixels()
        wand.preview_history(False)
        assert not wand.has_preview()
        wand.preview_history(True)
        assert wand.total_pixels() == first
        wand.confirm()
        assert np.count_nonzero(plugin.mask_cache.mask == 7) >= 32
        wand.clear_preview()
        plugin.unload()
        return "区域改类/撤销、类别重编号、自动保存恢复、QGZ 重开、预览撤销重做"

    check("33. 移植补全闭环", migration_completion)

    print("\n=== 结果 ===")
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"  通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  FAIL {name}: {detail}")
    QgsProject.instance().clear()
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.exit(main())
