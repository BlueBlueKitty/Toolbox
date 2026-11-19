"""插件生命周期：菜单/工具条、底图导入、工程成果落盘与恢复、魔法棒工具。

Phase 2 提供的最小可用闭环：

1. **选择/导入分割底图**（任何 QGIS 能打开的栅格；无地理参考图像会挂上虚拟像素参考并提示）；
2. **初始化分割图层**（``Toolbox 分割`` 组：Mask 栅格 + 标注面图层，标注层自动进入编辑态）；
3. 用**原生工具**画多边形/矩形 → 立即烧录进 Mask（共用 QGIS 原生撤销，一次 Ctrl+Z 同时回退）；
4. **魔法棒**：单击取种子 → numpy 区域生长 → 预览描边 → Enter 确认（写 Mask 补丁）/ Esc 取消；
5. **保存分割成果**：``<工程目录>/<工程名>_segmentation/`` 下的 ``mask.tif`` + ``annotations.gpkg`` +
   ``labels.json`` + 工程内状态；**恢复分割结果**可原样加载回来；
6. 自动保存定时器（间隔来自 ``~/.toolbox/qgis_segmentation.ini``，只写副本、不提交图层编辑）。
"""

from __future__ import annotations

import os
import json
from pathlib import Path

import numpy as np
from qgis.core import Qgis, QgsLayerTreeGroup, QgsProject, QgsRasterLayer
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QAction, QKeySequence, QShortcut
from qgis.PyQt.QtWidgets import QFileDialog, QToolBar

from . import __version__ as PLUGIN_VERSION
from .adapters.annotation_layer import AnnotationLayer
from .adapters.burn import BurnController
from .adapters import export_io
from .adapters.dual_canvas import MAX_WINDOWS, DualViewWindow
from .adapters.mask_cache import MaskCache
from .adapters.qt_utils import is_alive
from .adapters.project_store import (
    GROUP_NAME,
    ROLE_ANNOTATIONS,
    ROLE_MASK,
    ROLE_PROPERTY,
    add_layer,
    autosave_path,
    ensure_group,
    ensure_project_sidecars,
    find_layers_by_role,
    is_project_saved,
    load_state,
    open_annotations,
    project_sidecar_paths,
    read_labels_json,
    remove_layer,
    save_labels_json,
    save_state,
    sidecar_summary,
    write_annotations,
)
from .core.label_store import LabelStore
from .core.models import DocumentState, LabelClass, MagicWandParams
from .core.project_io import pixel_geotransform, read_mask_tif, save_autosave
from .icons import icon
from .settings import (
    autosave_interval_ms,
    brush_settings,
    dual_view_visible,
    eraser_settings,
    label_panel_visible,
    mask_opacity,
    save_brush_settings,
    save_dual_view_visible,
    save_eraser_settings,
    save_label_panel_visible,
    save_tool_panel_visible,
    save_wand_settings,
    tool_panel_visible,
    wand_settings,
)
from .tools.draw_tools import PolygonDrawTool, RectangleDrawTool
from .tools.magic_wand_tool import MagicWandTool
from .tools.paint_tool import PaintTool
from .tools.selection_tool import MaskSelectionTool
from .ui.label_panel import LabelPanel
from .ui.tool_panel import SELECTION_MERGE, SELECTION_SINGLE, ToolPanel

RASTER_FILTER = (
    "栅格图像 (*.tif *.tiff *.vrt *.img *.hdf *.h5 *.nc *.grd *.png *.jpg *.jpeg *.bmp);;"
    "所有文件 (*)"
)



class ToolContext:
    """地图工具访问插件状态的窄接口（避免工具直接依赖整个插件类）。"""

    def __init__(self, plugin: "ToolboxSegmentationPlugin", canvas=None) -> None:
        self._plugin = plugin
        self.canvas = canvas

    @property
    def mask_cache(self) -> MaskCache | None:
        return self._plugin.mask_cache

    @property
    def annotation_layer(self) -> AnnotationLayer | None:
        return self._plugin.annotation_layer

    @property
    def brush_radius_px(self) -> int:
        return self._plugin.brush_radius_px

    @property
    def brush_rectangle(self) -> bool:
        return self._plugin.brush_rectangle

    @property
    def eraser_radius_px(self) -> int:
        return self._plugin.eraser_radius_px

    @property
    def eraser_rectangle(self) -> bool:
        return self._plugin.eraser_rectangle

    @property
    def selection_mode(self) -> str:
        return self._plugin.selection_mode

    def wand_params(self) -> MagicWandParams:
        return self._plugin.wand_params

    def canvas_crs(self):
        canvas = self.canvas or self._plugin._map_canvas()
        if canvas is None:
            return None
        try:
            return canvas.mapSettings().destinationCrs()
        except Exception:  # pragma: no cover
            return None

    def mask_crs(self):
        """Mask（= 底图）图层的 CRS：所有像素运算都在这套坐标里做。"""
        cache = self._plugin.mask_cache
        if cache is None or not cache.is_alive():
            return None
        try:
            return cache.layer.crs()
        except Exception:  # pragma: no cover
            return None

    def sample_layers(self):
        """取像素时用哪些图层：**只取底图**。

        真机反馈：魔法棒识别的是"底图 + 半透明分割Mask"的叠加色，
        于是总在已分割区域里生长。这里固定只渲染底图（没有底图时才退回
        "画布图层减去分割层"）。
        """
        base = self._plugin.base_layer
        if base is not None and is_alive(base) and base.isValid():
            return [base]
        canvas = self.canvas or self._plugin._map_canvas()
        if canvas is None:
            return []
        excluded = set()
        cache = self._plugin.mask_cache
        if cache is not None and cache.is_alive():
            excluded.add(cache.layer.id())
        annotation = self._plugin.annotation_layer
        if annotation is not None and is_alive(annotation.layer):
            excluded.add(annotation.layer.id())
        return [layer for layer in canvas.layers() if layer.id() not in excluded]

    def active_label_id(self) -> int:
        return self._plugin.active_label_id()

    def label_name(self, label_id: int) -> str:
        label = self._plugin.label_store.get(int(label_id))
        return str(label.name) if label else f"类别 {int(label_id)}"

    def active_label_color(self):
        """活动标签的颜色（预览/笔刷足迹用；真机反馈 #7）。"""
        from qgis.PyQt.QtGui import QColor

        label = self._plugin.label_store.get(self._plugin.active_label_id())
        color = QColor(str(label.color)) if label else QColor("#ff4040")
        if not color.isValid():
            color = QColor("#ff4040")
        return color

    def set_brush_radius(self, radius: int) -> None:
        self._plugin.set_brush_radius(radius)

    def set_brush_footprint(self, rectangle: bool) -> None:
        self._plugin.set_brush_rectangle(rectangle)

    def set_eraser_radius(self, radius: int) -> None:
        self._plugin.set_eraser_radius(radius)

    def set_eraser_footprint(self, rectangle: bool) -> None:
        self._plugin.set_eraser_rectangle(rectangle)

    def set_wand_params(self, params: MagicWandParams) -> None:
        self._plugin.set_wand_params(params)

    def notify_preview(self, pixels: int | None) -> None:
        """预览状态变化 → 面板显示"待确认 N 像素"并启用确认按钮。"""
        self._plugin.notify_preview_state(pixels)

    def notify(self, message: str, level: int = 0) -> None:
        self._plugin.notify(message, level)


class ToolboxSegmentationPlugin:
    """图像分割插件主对象。"""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.actions: list[QAction] = []
        self._toolbar_actions: list[QAction] = []
        self._toolbar: QToolBar | None = None
        self._toolbar_toggle: QAction | None = None
        self.group = None
        self.mask_cache: MaskCache | None = None
        self.annotation_layer: AnnotationLayer | None = None
        self.burn_controller: BurnController | None = None
        self.base_layer: QgsRasterLayer | None = None
        self.label_store = LabelStore()
        self.magic_wand_action: QAction | None = None
        self.magic_wand_tool: MagicWandTool | None = None
        self._active_label_id: int | None = None
        self._autosave_timer: QTimer | None = None
        self.last_message = ""
        self._project_hooks_connected = False
        self.brush_radius_px, self.brush_rectangle = brush_settings()
        self.eraser_radius_px, self.eraser_rectangle = eraser_settings()
        _wand_dict, self.selection_mode = wand_settings()
        self.wand_params = MagicWandParams(**_wand_dict)
        self.tool_panel: ToolPanel | None = None
        self.tool_panel_action: QAction | None = None
        self._raster_hook_connected = False
        self._initializing = False
        self.brush_action: QAction | None = None
        self.eraser_action: QAction | None = None
        self._tool_actions: dict[str, QAction] = {}
        self._active_tool_name: str | None = None
        self._map_tool_hook_connected = False
        self.label_panel: LabelPanel | None = None
        self.label_panel_action: QAction | None = None
        self._shortcuts: list[QShortcut] = []
        self._current_layer_hook_connected = False
        self._sidecar_ready = False
        self._editing_canvas = None
        self.export_menu = None
        self.dual_view: DualViewWindow | None = None
        self.dual_view_action: QAction | None = None

    # ------------------------------------------------------------------ GUI
    def initGui(self) -> None:
        """建立菜单/工具条。

        注意（真机反馈 #1）：**不再有"初始化分割图层"按钮** —— 导入底图（或工程里已有栅格）时
        自动创建 ``分割Mask`` + ``分割标注``，与桌面版"导入图像即开始分割"一致。
        """
        self._toolbar = self.iface.addToolBar("图像分割")
        self._toolbar.setObjectName("ToolboxSegmentationToolbar")
        self._toolbar_toggle = self._toolbar.addAction(icon("toolbar_collapse"), "收起图像分割工具")
        self._toolbar_toggle.setCheckable(True)
        self._toolbar_toggle.setChecked(True)
        self._toolbar_toggle.toggled.connect(self._set_toolbar_expanded)

        self._add_action("打开图像…", "import_image", self.choose_base_image,
                         "打开图像作为分割底图，并创建 Mask 和标注图层", toolbar=True)
        self._add_action("保存项目", "save", self.save_project,
                         "保存 QGIS 工程及关联的 Mask、标注和标签", toolbar=True)
        self._add_action("导入 Mask…", "import_mask", self.import_mask,
                         "导入 Mask 并替换当前 Mask，可撤销", toolbar=True)
        self._add_action("导出 Mask…", "import_export", self.export_mask,
                         "把当前 Mask 导出为 GeoTIFF", toolbar=True)
        self._add_action("清空 Mask", "clear_mask", self.clear_mask,
                         "清空当前 Mask 的全部像素，可撤销", toolbar=True)
        selection_action = self._tool_action(
            "选择 Mask 区域", "select", "选择 Mask 区域：单击选择，Ctrl 多选，Delete 删除，点击标签改类"
        )
        self.rectangle_action = self._tool_action("矩形框", "rectangle", "矩形框：按住左键拖动，松开后写入 Mask")
        self.polygon_action = self._tool_action(
            "多边形", "polygon", "多边形：单击添加顶点或按住左键拖动，双击、右键或回车完成"
        )
        self.magic_wand_action = self._tool_action("魔法棒", "magic_wand",
                                                   "魔法棒：单击图像生成预览，回车确认，Esc 取消，Ctrl+滚轮调整容差")
        self.brush_action = self._tool_action("笔刷", "brush", "笔刷：按住左键绘制当前标签，Ctrl+滚轮调整半径")
        self.eraser_action = self._tool_action("橡皮擦", "eraser", "橡皮擦：按住左键擦除 Mask，Ctrl+滚轮调整半径")
        self._tool_actions = {
            "select": selection_action,
            "magic_wand": self.magic_wand_action,
            "brush": self.brush_action,
            "eraser": self.eraser_action,
            "rectangle": self.rectangle_action,
            "polygon": self.polygon_action,
        }
        self._add_action("保存分割成果", "save_results", self.save_results,
                         "单独保存 Mask、标注和标签")
        self._add_action("从分割成果恢复", "restore", self.load_results,
                         "加载此工程上次保存的分割成果")
        self._add_action("清理重复分割图层", "layers", self.cleanup_layers_action,
                         "移除重复或失效的分割图层")
        self._add_action("把底图放到最下层", "layers", self.lower_base_action,
                         "把底图移到图层树最下方，避免它遮住分割Mask与标注")
        self._add_action("恢复自动保存", "restore", self.restore_autosave)
        self._add_action("分标签导出 Mask", "export", self.export_class_masks)
        self._add_action("像素信息", "category", self.show_pixel_info)
        self._build_export_menu()
        self.tool_panel_action = self._add_action(
            "参数面板", "tool_panel", None, "魔法棒/笔刷/橡皮擦参数与预览确认"
        )
        self.tool_panel_action.setCheckable(True)
        self.tool_panel_action.setChecked(tool_panel_visible())
        self.tool_panel_action.toggled.connect(self.toggle_tool_panel)
        self.label_panel_action = self._add_action(
            "标签面板", "label_panel", None, "标签类别管理（增删改、配色、快捷键）"
        )
        self.label_panel_action.setCheckable(True)
        self.label_panel_action.setChecked(label_panel_visible())
        self.label_panel_action.toggled.connect(self.toggle_label_panel)
        self.dual_view_action = self._add_action(
            "独立对照窗口", "compare", None, "显示或隐藏独立对照窗口，窗口之间同步平移、缩放和光标",
            toolbar=True,
        )
        self.dual_view_action.setCheckable(True)
        self.dual_view_action.setChecked(dual_view_visible())
        self.dual_view_action.toggled.connect(self.toggle_dual_view)
        self._connect_project_signals()
        self._connect_current_layer_hook()
        # 先自愈一次：清理历史上重复的分割图层（真机反馈：图层越积越多）
        self.cleanup_duplicate_layers()
        self._ensure_label_panel()
        self._ensure_tool_panel()
        self.toggle_label_panel(self.label_panel_action.isChecked())
        self.toggle_tool_panel(self.tool_panel_action.isChecked())
        self._log(f"插件已加载（版本 {PLUGIN_VERSION}）")
        # 插件加载时的唯一自动行为：**工程里已经有我们的分割图层**才接管它们。
        # 绝不因为"工程里有栅格"就自动建层 —— 否则别的插件（例如 water_edit_qgis）
        # 加载影像时会把「Toolbox 分割」分组一起带出来（真机反馈）。
        if find_layers_by_role(QgsProject.instance(), ROLE_MASK) or find_layers_by_role(
            QgsProject.instance(), ROLE_ANNOTATIONS
        ):
            self._log("检测到工程里已有分割图层，接管它们（不新建）")
            self.initialize_layers()

    def _tool_action(self, text: str, tool_name: str, tooltip: str) -> QAction:
        """建一个可勾选的工具动作（互斥由 :meth:`activate_tool` 统一处理）。"""
        action = self._add_action(text, tool_name, None, tooltip, toolbar=True)
        action.setCheckable(True)
        action.toggled.connect(
            lambda checked, name=tool_name: self.activate_tool(name, checked)
        )
        return action

    def _connect_raster_hook(self) -> None:
        """监听"往工程里加图层"：加了栅格且还没有分割图层时，自动建好（真机反馈 #1）。"""
        if self._raster_hook_connected:
            return
        try:
            QgsProject.instance().layersAdded.connect(self._on_layers_added)
            self._raster_hook_connected = True
        except Exception:  # pragma: no cover - 老版本
            pass

    def _on_layers_added(self, layers) -> None:
        """**故意什么都不做**。

        早期版本在这里"发现别人加了栅格就自动建分割图层"，结果别的插件（如 water_edit_qgis）
        一加载影像就把「Toolbox 分割」分组带了出来。建层只应由本插件的
        「选择分割底图…」显式触发。
        """
        return

    @staticmethod
    def _log(message: str) -> None:
        """写 QGIS 日志面板**并**落到文本日志（后者便于界面异常时排障）。"""
        try:
            from qgis.core import QgsMessageLog

            QgsMessageLog.logMessage(message, "Toolbox 图像分割", Qgis.MessageLevel.Info)
        except Exception:  # pragma: no cover - 无 GUI
            print(f"[图像分割] {message}")
        try:
            from .settings import append_log_line

            append_log_line(message, level=1)
        except Exception:  # pragma: no cover
            pass

    def _connect_project_signals(self) -> None:
        """工程被清空/图层被删时复位插件状态。

        不做这一步就会出现真机上那种崩溃：
        ``RuntimeError: wrapped C/C++ object of type QgsVectorLayer has been deleted``。
        """
        if self._project_hooks_connected:
            return
        project = QgsProject.instance()
        try:
            project.cleared.connect(self._on_project_changed)
            project.layersRemoved.connect(self._on_layers_removed)
            project.readProject.connect(self._restore_project_results)
            project.writeProject.connect(self._write_project_results)
            self._project_hooks_connected = True
        except Exception:  # pragma: no cover - 老版本接口差异
            pass

    def _write_project_results(self, document):
        """原生 Ctrl+S 也保存成果；工程 XML 引用持久文件，避免重开时失效。"""
        if not self._layers_alive() or not self.save_results():
            return
        paths = project_sidecar_paths(QgsProject.instance())
        sources = {self.mask_cache.layer.id(): paths["mask"],
                   self.annotation_layer.layer.id(): paths["annotations"] + "|layername=annotations"}
        layers = document.elementsByTagName("maplayer")
        for i in range(layers.count()):
            element = layers.at(i).toElement()
            layer_id = element.firstChildElement("id").text()
            if layer_id in sources:
                source = element.firstChildElement("datasource")
                while not source.firstChild().isNull():
                    source.removeChild(source.firstChild())
                source.appendChild(document.createTextNode(sources[layer_id]))
                if layer_id == self.annotation_layer.layer.id():
                    provider = element.firstChildElement("provider")
                    while not provider.firstChild().isNull():
                        provider.removeChild(provider.firstChild())
                    provider.appendChild(document.createTextNode("ogr"))

    def _restore_project_results(self, *args):
        # readProject 发出时图层树仍在装配；下一轮事件再替换图层，避免悬空引用。
        QTimer.singleShot(0, self._finish_restore_project)

    def _finish_restore_project(self):
        """工程完成读取后从已保存的分割结果建立可编辑图层。"""
        if not self._project_hooks_connected:
            return
        project = QgsProject.instance()
        paths = project_sidecar_paths(project)
        if Path(paths["mask"]).is_file():
            source = load_state(project).display_state.get("base_source")
            self.base_layer = self._find_layer_by_source(source) if source else None
            self.base_layer = self.base_layer or self._first_raster_layer(project)
            self.cleanup_duplicate_layers()
            self.load_results()
            self._sync_panel()
            self._rebuild_shortcuts()

    def _on_project_changed(self) -> None:
        """工程被清空/切换：只丢弃引用，不去碰已销毁的对象。"""
        self._reset_state(dispose_mask=True)

    def _on_layers_removed(self, layer_ids) -> None:
        """用户删掉了分割图层：同样丢弃引用。"""
        if self._initializing:
            return  # 初始化过程中我们自己会增删图层，别在这里复位状态
        removed = {str(value) for value in (layer_ids or [])}
        if not removed:
            return
        mask_id = self.mask_cache.layer_id() if self.mask_cache is not None else ""
        annotation_id = (
            self._annotation_layer_id()
            if self.annotation_layer is not None
            else ""
        )
        if (mask_id and mask_id in removed) or (annotation_id and annotation_id in removed):
            self._reset_state(dispose_mask=True)
            self.notify("分割图层已被移除，状态已复位（可重新「初始化分割图层」）", level=1)

    def _annotation_layer_id(self) -> str:
        layer = self.annotation_layer.layer if self.annotation_layer else None
        if not is_alive(layer):
            return ""
        try:
            return layer.id()
        except RuntimeError:
            return ""

    def _layers_alive(self) -> bool:
        """插件当前持有的两个图层是否都还在。"""
        if self.mask_cache is None or self.annotation_layer is None:
            return False
        if not self.mask_cache.is_alive():
            return False
        return is_alive(self.annotation_layer.layer)

    def _reset_state(self, *, dispose_mask: bool = False) -> None:
        """丢弃所有图层引用（**不**假设对象还活着）。"""
        self._stop_autosave()
        self._close_dual_view()
        self._editing_canvas = None
        if self.magic_wand_tool is not None:
            if isinstance(self.magic_wand_tool, MagicWandTool):
                self.magic_wand_tool.clear_preview()
            canvas = self._map_canvas()
            if canvas is not None:
                try:
                    canvas.unsetMapTool(self.magic_wand_tool)
                except Exception:  # pragma: no cover - 已替换/已销毁
                    pass
            self.magic_wand_tool = None
            self._active_tool_name = None
        self._uncheck_tool_actions()
        if self.burn_controller is not None:
            self.burn_controller.disconnect_signals()  # 内部已做存活检查
            self.burn_controller = None
        if self.annotation_layer is not None:
            layer = self.annotation_layer.layer
            try:
                if is_alive(layer) and layer.isEditable():
                    layer.rollBack()
            except Exception:  # pragma: no cover
                pass
            self.annotation_layer = None
        if self.mask_cache is not None:
            if dispose_mask:
                self.mask_cache.dispose()
            self.mask_cache = None
        # 面板留空但保留（工程清空后不应显示上一个工程的标签）
        self._active_tool_name = None
        self.notify_preview_state(None)
        self._sync_tool_panel()
        if self.label_panel is not None and is_alive(self.label_panel):
            try:
                self.label_panel.set_labels([], None)
            except Exception:  # pragma: no cover
                pass

    # ------------------------------------------------------------------ 标签面板
    def _ensure_label_panel(self) -> LabelPanel:
        """创建（或复用）标签 Dock 并接好信号。"""
        if self.label_panel is not None and is_alive(self.label_panel):
            return self.label_panel
        main_window = None
        try:
            main_window = self.iface.mainWindow()
        except Exception:  # pragma: no cover - 无 GUI
            main_window = None
        panel = LabelPanel(main_window)
        panel.labelsChanged.connect(self._on_labels_changed)
        panel.valueChangeRequested.connect(self.change_label_value)
        panel.activeLabelChanged.connect(self.set_active_label)
        panel.brushRadiusChanged.connect(self.set_brush_radius)
        panel.brushFootprintChanged.connect(self.set_brush_rectangle)
        panel.set_brush_settings(self.brush_radius_px, self.brush_rectangle)
        if main_window is not None:
            try:
                main_window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, panel)
            except Exception:  # pragma: no cover - 无主窗口
                pass
        self.label_panel = panel
        self._sync_panel()
        self._rebuild_shortcuts()
        return panel

    def toggle_label_panel(self, checked: bool) -> None:
        """显示/隐藏标签面板（并记住选择）。"""
        panel = self._ensure_label_panel()
        try:
            panel.setVisible(bool(checked))
        except Exception:  # pragma: no cover - 已销毁
            pass
        if self.label_panel_action is not None and self.label_panel_action.isChecked() != bool(checked):
            self.label_panel_action.blockSignals(True)
            self.label_panel_action.setChecked(bool(checked))
            self.label_panel_action.blockSignals(False)
        save_label_panel_visible(bool(checked))

    def _sync_panel(self) -> None:
        """把标签表与活动标签灌进面板（工程加载/重建后调用）。"""
        if self.label_panel is None or not is_alive(self.label_panel):
            return
        self.label_panel.reserved_ids = set(int(v) for v in np.unique(self.mask_cache.mask)) if self.mask_cache else set()
        self.label_panel.set_labels(self.label_store.labels(), self.active_label_id() or None)

    def _on_labels_changed(self) -> None:
        """面板改了标签表：刷新调色板 / 分类渲染 / 值映射 / 快捷键，并持久化。"""
        if self.label_panel is None or not is_alive(self.label_panel):
            return
        labels = self.label_panel.labels()
        for field in ("name", "color", "shortcut"):
            values = [str(getattr(label, field)).strip().casefold() for label in labels if str(getattr(label, field)).strip()]
            if len(values) != len(set(values)):
                self.notify(f"类别的 {field} 不得重复", 2)
                self._sync_panel()
                return
        if not labels:
            self.notify("至少需要保留一个标签类别", level=2)
            self._sync_panel()
            return
        self.label_store.set_labels(labels)
        labels = self.label_store.labels()
        active = self.active_label_id()
        if active not in {label.id for label in labels}:
            active = labels[0].id
            self._active_label_id = active
        if self.mask_cache is not None and self.mask_cache.is_alive():
            self.mask_cache.set_labels(labels)
        if self.annotation_layer is not None and is_alive(self.annotation_layer.layer):
            self.annotation_layer.refresh_labels(labels, active)
        self._rebuild_shortcuts()
        self._sync_panel()
        self._persist_labels()
        self._check_deleted_label_pixels(labels)

    def change_label_value(self, old, new):
        """类别重编号是结构修改，与桌面版一致重建历史。"""
        from qgis.PyQt.QtWidgets import QMessageBox
        if new in self.label_store.used_ids() or (self.mask_cache is not None and np.any(self.mask_cache.mask == new)):
            self.notify("新值已被标签或 Mask 使用", 2)
            return False
        if QMessageBox.question(self._main_window(), "修改类别值", "同步修改 Mask 与标注并清空撤销历史？") != QMessageBox.StandardButton.Yes:
            return False
        self.label_store.rename_value(old, new)
        if self.mask_cache:
            changed = self.mask_cache.mask.copy()
            changed[changed == old] = new
            self.mask_cache.set_mask(changed)
            self.mask_cache.flush()
        if self.annotation_layer:
            layer = self.annotation_layer.layer
            index = self.annotation_layer.field_index("label_id")
            for feature in layer.getFeatures():
                if int(feature[index] or 0) == old:
                    layer.changeAttributeValue(feature.id(), index, new)
            layer.undoStack().clear()
            self.mask_cache.set_mask(changed)
            self.mask_cache.flush()
            if self.burn_controller:
                self.burn_controller.adopt_current_state()
            self.annotation_layer.refresh_labels(self.label_store.labels(), new if self.active_label_id() == old else self.active_label_id())
        if self.active_label_id() == old:
            self._active_label_id = new
        if self.mask_cache:
            self.mask_cache.set_labels(self.label_store.labels())
        self._sync_panel()
        self._rebuild_shortcuts()
        self._persist_labels()
        return True

    def _check_deleted_label_pixels(self, labels) -> None:
        """删掉标签后，Mask 里可能还留着该值（显示为中性灰），提示用户。"""
        if self.mask_cache is None or not self.mask_cache.is_alive():
            return
        orphan = self.mask_cache.unknown_values()
        if orphan:
            self.notify(
                f"提示：Mask 中仍存在未定义类别值 {orphan}（显示为灰色），"
                "可用橡皮擦清除或稍后的类别管理功能处理",
                level=2,
            )

    def _persist_labels(self) -> None:
        """标签表持久化：写进工程状态；分割结果文件夹**已知存在**时同时更新 labels.json。

        注意：这里刻意不对分割结果文件夹做存在性检查（stat）——分割结果文件夹可能在用户目录下，
        受限环境里对工作区外路径做 stat 可能被阻塞；用 ``_sidecar_ready`` 标记代替。
        """
        project = QgsProject.instance()
        try:
            state = self._document_state()
            save_state(project, state)
            if not self._sidecar_ready:
                return
            paths = project_sidecar_paths(project)
            save_labels_json(paths["labels"], state, self.label_store.labels())
        except Exception:  # pragma: no cover - 持久化失败不影响编辑
            pass

    def _rebuild_shortcuts(self) -> None:
        """按标签快捷键重建 QShortcut（单字符，应用级）。"""
        for shortcut in self._shortcuts:
            try:
                shortcut.setEnabled(False)
                shortcut.deleteLater()
            except Exception:  # pragma: no cover
                pass
        self._shortcuts = []
        main_window = None
        try:
            main_window = self.iface.mainWindow()
        except Exception:  # pragma: no cover
            main_window = None
        if main_window is None:
            return
        for label in self.label_store.labels():
            key = str(label.shortcut or "").strip()
            if len(key) != 1:
                continue
            try:
                shortcut = QShortcut(QKeySequence(key), main_window)
                shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
                shortcut.activated.connect(
                    lambda _key=key: self.activate_label_by_shortcut(_key)
                )
                self._shortcuts.append(shortcut)
            except Exception:  # pragma: no cover
                continue

    def activate_label_by_shortcut(self, key: str) -> bool:
        """快捷键切换活动标签（返回是否命中）。"""
        target = str(key or "").strip().upper()
        for label in self.label_store.labels():
            if str(label.shortcut or "").strip().upper() == target and target:
                self.set_active_label(label.id)
                return True
        return False

    def set_active_label(self, label_id: int) -> bool:
        """设置活动标签：同步标注层默认值、面板高亮与工程状态。"""
        labels = self.label_store.labels()
        if int(label_id) not in {label.id for label in labels}:
            return False
        self._active_label_id = int(label_id)
        if self.annotation_layer is not None and is_alive(self.annotation_layer.layer):
            self.annotation_layer.set_active_label(self._active_label_id, labels)
        if self.label_panel is not None and is_alive(self.label_panel):
            self.label_panel.set_active_id(self._active_label_id)
        tool = self.active_tool()
        if isinstance(tool, MaskSelectionTool):
            tool.assign(self._active_label_id)
        elif isinstance(tool, MagicWandTool) and tool.has_preview():
            tool.confirm()
        self._persist_labels()
        label = self.label_store.get(self._active_label_id)
        if label is not None:
            self.notify(f"活动标签：{label.name}（{label.id}）", level=1)
        return True

    def _connect_current_layer_hook(self) -> None:
        """跟随 QGIS 活动图层变化，更新面板提示（原生集成的一部分）。"""
        if self._current_layer_hook_connected:
            return
        try:
            self.iface.currentLayerChanged.connect(self._on_current_layer_changed)
            self._current_layer_hook_connected = True
        except Exception:  # pragma: no cover - 老版本/无 GUI
            pass

    def _on_current_layer_changed(self, layer) -> None:
        if self.label_panel is None or not is_alive(self.label_panel):
            return
        if self.annotation_layer is not None and layer is self.annotation_layer.layer:
            self.label_panel.hint.setText("正在编辑「分割标注」：活动标签决定新要素类别与绘制颜色")
        elif self.mask_cache is not None and layer is self.mask_cache.layer:
            self.label_panel.hint.setText("当前是「分割Mask」（像素权威数据）：用笔刷/橡皮擦直接改像素")
        else:
            self.label_panel.hint.setText("双击单元格编辑；颜色列点击选色；快捷键为单个字符")

    # ------------------------------------------------------------------ 导入导出
    def cleanup_layers_action(self) -> bool:
        """手动触发"只留一套"的清理，并把清理前后的图层清单写进日志（排障用）。"""
        before = self._layer_inventory()
        self._log(f"[清理] 清理前图层：{before}")
        keep_mask = self.mask_cache.layer if (self.mask_cache is not None and self.mask_cache.is_alive()) else None
        keep_annotation = (
            self.annotation_layer.layer
            if self.annotation_layer is not None and is_alive(self.annotation_layer.layer)
            else None
        )
        removed = self.cleanup_duplicate_layers(keep_mask, keep_annotation, notify=False)
        after = self._layer_inventory()
        self._log(f"[清理] 清理后图层（删除 {removed} 个）：{after}")
        self.notify(f"已清理 {removed} 个重复/失效的分割图层；当前图层：{after}", level=1)
        # 清理后如果插件状态指向的图层已被删掉，就重建一次（保证状态与工程一致）
        if self.mask_cache is not None and self.mask_cache.layer_id() not in QgsProject.instance().mapLayers():
            self.initialize_layers(force=True)
        return True

    def lower_base_action(self) -> bool:
        """手动把底图放到图层树最下方（自动置底有时不生效时的兜底）。"""
        base = self.base_layer
        if base is None or not is_alive(base):
            self.notify("当前没有可置底的底图", level=2)
            return False
        moved = self._lower_base_layer(base)
        self._ensure_group_on_top()
        self._log(f"手动把底图置底：{'成功' if moved else '无需移动'}；当前图层 {self._layer_inventory()}")
        self.notify(
            f"底图置底：{'已移动' if moved else '本来就在最下方'}；当前图层 {self._layer_inventory()}",
            level=1,
        )
        return moved

    def _build_export_menu(self) -> None:
        """把其余导入和导出操作集中在插件子菜单。"""
        from qgis.PyQt.QtWidgets import QMenu

        window = None
        try:
            window = self.iface.mainWindow()
        except Exception:  # pragma: no cover
            pass
        menu = QMenu("导入 / 导出", window)
        menu.setObjectName("ToolboxSegmentationExportMenu")
        menu.setIcon(icon("import_export"))
        menu.setToolTipsVisible(True)
        items = (
            ("导入矢量标注…", "export_vector", self.import_vector,
             "把外部矢量（GeoPackage/Shapefile/GeoJSON…）烧录进 Mask"),
            ("导出矢量…", "export_vector", self.export_vector,
             "逐类别多边形化并写成矢量文件（可选简化容差）"),
            ("导出数据集…", "export_dataset", self.export_dataset_dialog,
             "导出 COCO / YOLO / VOC 标注数据集"),
        )
        for text, icon_key, slot, tooltip in items:
            action = QAction(icon(icon_key), text, window)
            action.setObjectName(f"ToolboxSegmentation::{text}")
            action.setToolTip(tooltip)
            action.setStatusTip(tooltip)
            action.triggered.connect(slot)
            menu.addAction(action)
        try:
            self.iface.addPluginToMenu("图像分割", menu.menuAction())
        except Exception:  # pragma: no cover
            pass
        self.export_menu = menu

    def _mask_ready(self) -> bool:
        if not self._layers_alive():
            self.notify("请先初始化分割图层", level=2)
            return False
        return True

    def import_mask(self) -> bool:
        """导入 GeoTIFF 掩膜 → 一条可撤销的 Mask 补丁（尺寸不符时拒绝）。"""
        if not self._mask_ready():
            return False
        path, _selected = QFileDialog.getOpenFileName(
            self.iface.mainWindow(), "导入 Mask", str(Path.home()), "Mask (*.tif *.tiff *.png *.bmp)"
        )
        if not path:
            return False
        try:
            from .core.mask_io import read_aligned_mask
            imported = read_aligned_mask(path, self.mask_cache.width, self.mask_cache.height,
                                         self.mask_cache.geotransform, self.mask_cache.crs_wkt)
        except Exception as exc:
            self.notify(f"读取 Mask 失败：{exc}", level=2)
            return False
        current = self.mask_cache.mask
        if imported.shape != current.shape:
            self.notify(
                f"尺寸不一致：导入 {imported.shape[1]}×{imported.shape[0]}，"
                f"当前 Mask {current.shape[1]}×{current.shape[0]}；请先对齐底图或重采样",
                level=2,
            )
            return False
        report = export_io.mask_import_report(imported, current)
        if report["matches_current"]:
            self.notify("导入的 Mask 与当前完全一致，无需改动", level=1)
            return True
        bbox = (0, 0, current.shape[1], current.shape[0])
        before = current.copy()
        after = np.asarray(imported, dtype=np.uint16).copy()
        from .adapters.undo import MaskPatchCommand, push_command

        if not push_command(
            self.annotation_layer.layer,
            MaskPatchCommand(self.mask_cache, bbox, before, after, "导入 Mask"),
        ):
            return False
        labels = self.label_store.labels()
        known = {label.id for label in labels}
        for value in np.unique(imported):
            if value and int(value) not in known:
                labels.append(LabelClass(id=int(value), name=f"类别 {value}", color=self._class_color(int(value))))
        self.label_store.set_labels(labels)
        self.mask_cache.set_labels(labels)
        self.annotation_layer.refresh_labels(labels, self.active_label_id())
        self._sync_panel()
        self._persist_labels()
        self.mask_cache.flush()
        self.notify(
            f"已导入 Mask：{report['pixels']} 个非零像素，类别 {report['labels']}，"
            f"改动 {report['changed_pixels']} 像素（可 Ctrl+Z 撤销）",
            level=0,
        )
        return True

    def export_mask(self) -> bool:
        """导出当前 Mask 为 GeoTIFF。"""
        if not self._mask_ready():
            return False
        suggested = str(Path.home() / "mask.tif")
        path, _selected = QFileDialog.getSaveFileName(
            self.iface.mainWindow(), "导出 Mask", suggested, "GeoTIFF (*.tif);;PNG (*.png);;BMP (*.bmp)"
        )
        if not path:
            return False
        try:
            if Path(path).suffix.lower() in (".png", ".bmp"):
                from .core.mask_io import write_palette_mask
                write_palette_mask(path, self.mask_cache.mask, self.label_store.labels())
                self.notify(f"Mask 已导出：{path}", level=0)
                return True
            written = export_io.export_mask_to_tif(
                self.mask_cache.mask,
                path,
                self.mask_cache.geotransform,
                self.mask_cache.crs_wkt,
            )
        except Exception as exc:
            self.notify(f"导出 Mask 失败：{exc}", level=2)
            return False
        self.notify(f"Mask 已导出：{written}", level=0)
        return True

    def export_vector(self) -> bool:
        """Mask → 矢量文件（逐类别多边形化 + 可选简化容差）。"""
        if not self._mask_ready():
            return False
        filters = ";;".join(export_io.VECTOR_FILTERS.keys())
        suggested = str(Path.home() / "mask_polygons.gpkg")
        path, selected_filter = QFileDialog.getSaveFileName(
            self.iface.mainWindow(), "导出矢量", suggested, filters
        )
        if not path:
            return False
        tolerance = 0.0
        try:
            from qgis.PyQt.QtWidgets import QInputDialog

            tolerance, ok = QInputDialog.getDouble(
                self.iface.mainWindow(),
                "简化容差",
                "多边形简化容差（像素，0 = 不简化）：",
                0.0,
                0.0,
                20.0,
                2,
            )
            if not ok:
                return False
        except Exception:  # pragma: no cover - 无对话框时按不简化处理
            tolerance = 0.0
        driver = None
        for label, (candidate_driver, suffix) in export_io.VECTOR_FILTERS.items():
            if label == selected_filter or path.lower().endswith(suffix):
                driver = candidate_driver
                break
        crs = self.mask_cache.layer.crs() if self.mask_cache.is_alive() else None
        try:
            result = export_io.export_mask_to_vector(
                self.mask_cache.mask,
                self.label_store.labels(),
                self.mask_cache.geotransform,
                path,
                crs_wkt=self.mask_cache.crs_wkt,
                crs_authid=crs.authid() if crs is not None and crs.isValid() and crs.authid() else "EPSG:3857",
                simplify_tolerance=float(tolerance),
                driver=driver,
            )
        except Exception as exc:
            self.notify(f"导出矢量失败：{exc}", level=2)
            return False
        self.notify(
            f"已导出矢量：{result['features']} 个多边形 → {result['path']}"
            f"（简化容差 {result['simplify_tolerance']} 像素）",
            level=0,
        )
        return True

    def export_dataset_dialog(self) -> bool:
        """导出 COCO / YOLO / VOC 数据集。"""
        if not self._mask_ready():
            return False
        try:
            from qgis.PyQt.QtWidgets import QInputDialog

            fmt, ok = QInputDialog.getItem(
                self.iface.mainWindow(),
                "导出数据集",
                "格式：",
                ["COCO (json)", "YOLO (txt)", "VOC (xml)"],
                0,
                False,
            )
            if not ok:
                return False
            fmt = fmt.split()[0].lower()
        except Exception:  # pragma: no cover
            fmt = "coco"
        directory = QFileDialog.getExistingDirectory(
            self.iface.mainWindow(), "选择数据集输出目录", str(Path.home())
        )
        if not directory:
            return False
        stem = "mask"
        if self.base_layer is not None and is_alive(self.base_layer):
            stem = Path(self.base_layer.source()).stem or "mask"
        try:
            result = export_io.export_dataset(
                fmt,
                directory,
                self.mask_cache.mask,
                self.label_store.labels(),
                image_stem=stem,
            )
        except Exception as exc:
            self.notify(f"导出数据集失败：{exc}", level=2)
            return False
        files = "、".join(Path(value).name for value in result["files"].values())
        self.notify(
            f"已导出 {result['format'].upper()}：{result['instances']} 个实例，{files} → {directory}",
            level=0,
        )
        return True

    # ------------------------------------------------------------------ 并排视图
    def toggle_dual_view(self, checked: bool) -> None:
        """开关**独立窗口**里的第二个画布（上限 2 窗，与主视图同步；真机反馈 #8）。"""
        if not checked:
            self._close_dual_view()
            save_dual_view_visible(False)
            return
        canvas = self._map_canvas()
        if canvas is None:
            return
        if self.dual_view is not None and is_alive(self.dual_view):
            view = self.dual_view
        else:
            view = DualViewWindow(self.iface.mapCanvas(), self._main_window())
            view.canvasActivated.connect(self._activate_canvas)
            saved = load_state(QgsProject.instance()).display_state.get("dual_view", {})
            view.hidden_layers = set(saved.get("hidden", []))
            view.sync_view.setChecked(saved.get("sync_extent", True))
            view.sync_cursor.setChecked(saved.get("sync_cursor", True))
            view.independent_layers.setChecked(saved.get("independent", False))
            try:
                view.closed.connect(self._on_dual_view_closed)
            except Exception:  # pragma: no cover
                pass
            self.dual_view = view
        self.iface.mapCanvas().installEventFilter(view)
        view.mirror_layers()
        try:
            view.show_window()
        except Exception:  # pragma: no cover - 无 GUI
            pass
        save_dual_view_visible(True)
        self.notify(f"并排视图已弹出独立窗口（最多 {MAX_WINDOWS} 个窗口，视图与光标同步）", level=1)

    def _on_dual_view_closed(self) -> None:
        """用户直接关掉窗口时同步按钮状态。"""
        name = self._active_tool_name
        tool = self.active_tool()
        if tool is not None and self._editing_canvas is not None:
            tool.canvas.unsetMapTool(tool)
        self._editing_canvas = None
        self.dual_view = None
        if name and self._layers_alive():
            self.activate_tool(name, True)
        if self.dual_view_action is not None and self.dual_view_action.isChecked():
            self.dual_view_action.blockSignals(True)
            self.dual_view_action.setChecked(False)
            self.dual_view_action.blockSignals(False)
        save_dual_view_visible(False)

    def _close_dual_view(self) -> None:
        view = self.dual_view
        self.dual_view = None
        if view is None:
            return
        try:
            view.detach()
            view.close()
        except Exception:  # pragma: no cover - 已销毁
            pass

    # ------------------------------------------------------------------ 参数面板
    def _main_window(self):
        try:
            return self.iface.mainWindow()
        except Exception:  # pragma: no cover
            return None

    def _ensure_tool_panel(self) -> ToolPanel:
        """创建（或复用）参数 Dock 并接好信号。"""
        if self.tool_panel is not None and is_alive(self.tool_panel):
            return self.tool_panel
        main_window = self._main_window()
        panel = ToolPanel(main_window)
        panel.wandParamsChanged.connect(self._on_wand_params_changed)
        panel.brushParamsChanged.connect(self._on_brush_params_changed)
        panel.eraserParamsChanged.connect(self._on_eraser_params_changed)
        panel.selectionModeChanged.connect(self.set_selection_mode)
        panel.previewDisplayChanged.connect(self._preview_display_changed)
        panel.confirmRequested.connect(self.confirm_preview)
        panel.cancelRequested.connect(self.cancel_preview)
        if main_window is not None:
            try:
                main_window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, panel)
            except Exception:  # pragma: no cover
                pass
        self.tool_panel = panel
        self._sync_tool_panel()
        return panel

    def toggle_tool_panel(self, checked: bool) -> None:
        panel = self._ensure_tool_panel()
        try:
            panel.setVisible(bool(checked))
        except Exception:  # pragma: no cover
            pass
        if self.tool_panel_action is not None and self.tool_panel_action.isChecked() != bool(checked):
            self.tool_panel_action.blockSignals(True)
            self.tool_panel_action.setChecked(bool(checked))
            self.tool_panel_action.blockSignals(False)
        save_tool_panel_visible(bool(checked))

    def _sync_tool_panel(self) -> None:
        """把插件里保存的参数灌进面板（ini 载入 / 滚轮调整 / 工具切换后调用）。"""
        if self.tool_panel is None or not is_alive(self.tool_panel):
            return
        try:
            self.tool_panel.set_wand_params(self.wand_params)
            self.tool_panel.set_selection_mode(self.selection_mode)
            self.tool_panel.set_brush_settings(self.brush_radius_px, self.brush_rectangle)
            self.tool_panel.set_eraser_settings(self.eraser_radius_px, self.eraser_rectangle)
            self.tool_panel.set_active_tool(self._active_tool_name)
        except Exception:  # pragma: no cover - 面板已销毁
            pass

    def _on_wand_params_changed(self) -> None:
        if self.tool_panel is None or not is_alive(self.tool_panel):
            return
        self.set_wand_params(self.tool_panel.wand_params(), persist=True)

    def _on_brush_params_changed(self) -> None:
        if self.tool_panel is None or not is_alive(self.tool_panel):
            return
        radius, rectangle = self.tool_panel.brush_settings()
        self.brush_radius_px = int(radius)
        self.brush_rectangle = bool(rectangle)
        save_brush_settings(self.brush_radius_px, self.brush_rectangle)
        self._apply_brush_to_tool()

    def _on_eraser_params_changed(self) -> None:
        if self.tool_panel is None or not is_alive(self.tool_panel):
            return
        radius, rectangle = self.tool_panel.eraser_settings()
        self.eraser_radius_px = int(radius)
        self.eraser_rectangle = bool(rectangle)
        save_eraser_settings(self.eraser_radius_px, self.eraser_rectangle)
        self._apply_brush_to_tool()

    def set_selection_mode(self, mode: str) -> None:
        """单次选区 / 合并选取（真机反馈 #4）。"""
        self.selection_mode = SELECTION_MERGE if mode == SELECTION_MERGE else SELECTION_SINGLE
        save_wand_settings(self.wand_params.to_dict(), self.selection_mode)
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool):
            tool.set_selection_mode(self.selection_mode)
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_selection_mode(self.selection_mode)
        self.notify(
            "预览方式：合并选取（多次点击累加）" if self.selection_mode == SELECTION_MERGE
            else "预览方式：单次选区（新点击替换）",
            level=1,
        )

    def set_wand_params(self, params: MagicWandParams, *, persist: bool = True) -> MagicWandParams:
        """更新魔法棒参数（面板与 Ctrl+滚轮都会走这里）。"""
        self.wand_params = params
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool):
            tool.params = params
            tool.parameters_changed()
        if persist:
            save_wand_settings(params.to_dict(), self.selection_mode)
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_wand_params(params)
        return params

    def _preview_display_changed(self, value):
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool):
            tool.only_new = value
            if tool.has_preview():
                tool._redraw_preview()

    def notify_preview_state(self, pixels: int | None) -> None:
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_preview_state(pixels)

    def confirm_preview(self) -> int:
        """「确认预览」：把魔法棒预览写成一条可撤销的 Mask 补丁。"""
        tool = self.active_tool()
        if not isinstance(tool, MagicWandTool):
            self.notify("请先激活魔法棒并在地图上取种子", level=2)
            return 0
        written = tool.confirm()
        self.notify_preview_state(None)
        return written

    def cancel_preview(self) -> None:
        """「取消预览」：丢弃预览，不产生历史。"""
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool):
            tool.clear_preview()
            self.notify("已取消魔法棒预览", level=1)
        self.notify_preview_state(None)

    # ------------------------------------------------------------------ 保存工程
    def save_project(self) -> bool:
        """保存工程：先写分割结果文件，再保存 QGIS 工程（真机反馈 #2）。"""
        if not self._resolve_preview():
            return False
        project = QgsProject.instance()
        if not project.fileName():
            path, _ = QFileDialog.getSaveFileName(self._main_window(), "保存 QGIS 工程", "", "QGIS (*.qgz)")
            if not path:
                return False
            project.setFileName(path if Path(path).suffix else path + ".qgz")
        if not self.save_results():
            return False
        if not project.write():
            self.notify("QGIS 工程保存失败", level=2)
            return False
        self.notify("已保存分割成果和 QGIS 工程", level=0)
        return True

    # ------------------------------------------------------------------ 导入外部数据
    def import_vector(self) -> bool:
        """导入外部矢量标注 → 追加进标注图层并烧录进 Mask（一条可撤销的历史）。"""
        if not self._mask_ready():
            return False
        path, _selected = QFileDialog.getOpenFileName(
            self._main_window(),
            "导入矢量标注",
            str(Path.home()),
            "矢量文件 (*.gpkg *.shp *.geojson *.json *.kml *.tab);;所有文件 (*)",
        )
        if not path:
            return False
        layer = QgsVectorLayer(path, "导入矢量", "ogr")
        if not layer.isValid():
            self.notify(f"无法打开矢量文件：{path}", level=2)
            return False
        annotation = self.annotation_layer
        target = annotation.layer
        transform = None
        try:
            source_crs = layer.crs()
            target_crs = target.crs()
            if source_crs.isValid() and target_crs.isValid() and source_crs != target_crs:
                from qgis.core import QgsCoordinateTransform

                transform = QgsCoordinateTransform(
                    source_crs, target_crs, QgsProject.instance()
                )
        except Exception:  # pragma: no cover - 坐标系处理失败则不做变换
            transform = None

        label_index = annotation.label_field_index
        name_index = annotation.field_index("label")
        source_index = annotation.field_index("source_tool")
        source_fields = {field.name() for field in layer.fields()}
        active_label = int(self.active_label_id())
        imported = 0
        target.beginEditCommand("导入矢量标注")
        for feature in layer.getFeatures():
            geometry = feature.geometry()
            if geometry is None or geometry.isEmpty():
                continue
            if transform is not None:
                geometry = QgsGeometry(geometry)
                try:
                    geometry.transform(transform)
                except Exception:  # pragma: no cover
                    continue
            new_feature = QgsFeature(target.fields())
            new_feature.setGeometry(geometry)
            attributes = [None] * len(target.fields())
            label_value = active_label
            for candidate in ("label_id", "class_id", "label", "category"):
                if candidate in source_fields:
                    try:
                        value = feature[candidate]
                        if value is not None and str(value).strip():
                            label_value = int(float(value))
                            break
                    except (KeyError, TypeError, ValueError):
                        continue
            if label_index >= 0:
                attributes[label_index] = int(label_value)
            if name_index >= 0:
                attributes[name_index] = self.label_store.get(label_value).name if self.label_store.get(label_value) else f"类别 {label_value}"
            if source_index >= 0:
                attributes[source_index] = "import"
            new_feature.setAttributes(attributes)
            if target.addFeature(new_feature):
                imported += 1
        target.endEditCommand()
        if imported == 0:
            self.notify("没有可导入的面要素", level=2)
            return False
        self.notify(
            f"已导入 {imported} 个要素并烧录进 Mask（可 Ctrl+Z 撤销）", level=0
        )
        return True

    def _add_action(
        self, text: str, icon_key: str, slot, tooltip: str = "", *, toolbar: bool = False,
    ) -> QAction:
        action = QAction(icon(icon_key), text, self.iface.mainWindow())
        action.setObjectName(f"ToolboxSegmentation::{text}")
        action.setToolTip(tooltip or text)
        action.setStatusTip(tooltip or text)
        if slot is not None:
            action.triggered.connect(slot)
        if toolbar:
            self._toolbar.addAction(action)
            self._toolbar_actions.append(action)
        self.iface.addPluginToMenu("图像分割", action)
        self.actions.append(action)
        return action

    def _set_toolbar_expanded(self, expanded: bool) -> None:
        # 只改变工具栏上的动作，菜单和工具的选中状态仍由原 QAction 管理。
        for action in self._toolbar_actions:
            if expanded:
                self._toolbar.addAction(action)
            else:
                self._toolbar.removeAction(action)
        self._toolbar_toggle.setIcon(icon("toolbar_collapse" if expanded else "toolbar_expand"))
        self._toolbar_toggle.setText("收起图像分割工具" if expanded else "展开图像分割工具")

    def unload(self) -> None:
        """卸载：**必须断开所有全局信号并移除面板**。

        真机反馈的根因：不断开信号的话，重载后旧实例会变成"僵尸"——继续响应
        ``QgsProject.layersAdded`` 并各自建一套 Mask/标注图层（越重载越多，
        而且新实例的清理会被它们再加回来）；不移除 Dock 则每次重载留一个面板，
        主窗口被越撑越高（用户看不到日志面板）。

        注意：这里 **不 dispose** Mask 数据集（``dispose_mask=False``）——
        ``/vsimem`` 文件一旦删掉，工程里那个 Mask 图层就变成坏图层，
        下次重载只能删掉重建（图层越积越多、像素也会丢）。保留数据源才能"接管续用"。
        """
        self._disconnect_all_signals()
        self._reset_state(dispose_mask=False)
        self._close_dual_view()
        for attribute in ("tool_panel", "label_panel"):
            panel = getattr(self, attribute, None)
            if panel is None:
                continue
            try:
                panel.setVisible(False)
                panel.setParent(None)
                panel.deleteLater()
            except Exception:  # pragma: no cover - 已销毁
                pass
            setattr(self, attribute, None)
        if self.export_menu is not None:
            try:
                self.iface.removePluginMenu("图像分割", self.export_menu.menuAction())
            except Exception:  # pragma: no cover
                pass
            self.export_menu = None
        for shortcut in self._shortcuts:
            try:
                shortcut.setEnabled(False)
                shortcut.deleteLater()
            except Exception:  # pragma: no cover
                pass
        self._shortcuts = []
        for action in self.actions:
            try:
                self.iface.removePluginMenu("图像分割", action)
                action.deleteLater()
            except Exception:  # pragma: no cover
                pass
        self.actions = []
        self._toolbar_actions.clear()
        if self._toolbar is not None:
            self.iface.mainWindow().removeToolBar(self._toolbar)
            self._toolbar.deleteLater()
            self._toolbar = None
            self._toolbar_toggle = None

    def _disconnect_all_signals(self) -> None:
        """断开本插件连接的所有全局信号（重载安全的关键）。"""
        project = QgsProject.instance()
        for signal, slot in (
            (getattr(project, "cleared", None), self._on_project_changed),
            (getattr(project, "readProject", None), self._restore_project_results),
            (getattr(project, "writeProject", None), self._write_project_results),
            (getattr(project, "layersAdded", None), self._on_layers_added),
            (getattr(project, "layersRemoved", None), self._on_layers_removed),
        ):
            if signal is None:
                continue
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):  # pragma: no cover - 未连接/已销毁
                pass
        try:
            self.iface.currentLayerChanged.disconnect(self._on_current_layer_changed)
        except Exception:  # pragma: no cover
            pass
        canvas = self._map_canvas()
        if canvas is not None:
            try:
                canvas.mapToolSet.disconnect(self._on_map_tool_changed)
            except Exception:  # pragma: no cover
                pass
        self._project_hooks_connected = False
        self._raster_hook_connected = False
        self._current_layer_hook_connected = False
        self._map_tool_hook_connected = False

    # ------------------------------------------------------------------ 底图
    def choose_base_image(self) -> bool:
        """文件对话框选择底图并作为分割底图。"""
        start_dir = str(Path.home())
        path, _selected = QFileDialog.getOpenFileName(
            self.iface.mainWindow(), "选择分割底图", start_dir, RASTER_FILTER
        )
        if not path:
            return False
        # 同一张影像已在工程里 → 直接复用，避免重复加载出多个底图（真机反馈）
        existing = self._find_layer_by_source(path)
        if existing is not None:
            self.notify(f"该影像已在工程中，直接复用：{existing.name()}", level=1)
            return self.use_base_layer(existing)
        layer = self.iface.addRasterLayer(path, Path(path).stem)
        if layer is None or not layer.isValid():
            self.notify(f"无法加载栅格：{path}", level=2)
            return False
        return self.use_base_layer(layer)

    def use_base_layer(self, layer: QgsRasterLayer) -> bool:
        """把某个栅格图层设为分割底图：处理虚拟参考、（必要时）重建分割图层。"""
        if layer is None or not layer.isValid():
            self.notify("底图无效", level=2)
            return False
        self._prepare_virtual_reference(layer)
        previous = self.base_layer
        same_base = (
            previous is not None
            and is_alive(previous)
            and previous.id() == layer.id()
            and self._layers_alive()
        )
        if not same_base and self._layers_alive():
            # 换了底图：旧 Mask 尺寸/坐标系不再匹配 → 提示保存工程，然后重建
            if not self._prompt_save_before_switch():
                return False
        self.base_layer = layer
        return self.initialize_layers(force=not same_base)

    def _prompt_save_before_switch(self) -> bool:
        """切换底图前提示保存工程（旧的分割成果将被重建）。"""
        project = QgsProject.instance()
        message = (
            "即将切换底图：当前的分割Mask与标注会被**重建**（旧成果不会自动保留）。\n\n"
            "是否先保存 QGIS 工程与分割成果？"
        )
        try:
            from qgis.PyQt.QtWidgets import QMessageBox

            answer = QMessageBox.question(
                self._main_window(),
                "图像分割 · 切换底图",
                message,
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )
            if answer == QMessageBox.StandardButton.Save:
                return self.save_project()
            if answer == QMessageBox.StandardButton.Cancel:
                return False
        except Exception:  # pragma: no cover - 无 GUI 时退化为日志提示
            pass
        self.notify("注意：已切换底图并重建分割图层；如需保留旧成果请另行保存工程（Ctrl+S）", level=2)
        return True

    def _prepare_virtual_reference(self, layer: QgsRasterLayer) -> None:
        """无地理参考图像：挂一个占位 CRS 并标记，保证像素↔地图坐标可用。"""
        try:
            if layer.crs().isValid():
                return
            from qgis.core import QgsCoordinateReferenceSystem

            placeholder = QgsCoordinateReferenceSystem("EPSG:3857")
            layer.setCrs(placeholder)
            layer.setCustomProperty("toolbox_segmentation/virtual_reference", True)
            self.notify(
                "该图像没有地理参考，已按「像素即坐标」挂上占位坐标系（EPSG:3857）；"
                "与真实地理影像叠加时请注意坐标系差异。",
                level=2,
            )
        except Exception:  # pragma: no cover - 老版本 QGIS
            pass

    # ------------------------------------------------------------------ 数据层
    def initialize_layers(self, force: bool = False) -> bool:
        """建好/重建分割图层组并接通烧录与魔法棒链路。"""
        project = QgsProject.instance()
        self._log(
            f"initialize_layers(force={force}) 开始；当前图层 {self._layer_inventory()}"
        )
        # 无论走哪条分支，先把重复/失效的分割图层清干净（自愈，真机反馈：越积越多）
        self.cleanup_duplicate_layers(notify=False)
        if not force and self._layers_alive():
            self.notify("分割图层已就绪（如需换底图请用「选择分割底图」）", level=1)
            return True
        # 之前持有的图层可能已被工程清空/用户删除：先安全复位
        if force:
            # force 语义 = 换底图/重建：**必须**拆掉旧图层，否则会"接管"旧尺寸的 Mask，
            # 新底图配旧 Mask 就会报"种子点落在图像之外"（真机反馈 #3）
            self._teardown_layers()
        self._reset_state(dispose_mask=False)
        self._initializing = True
        try:
            return self._initialize_layers_inner(project)
        finally:
            self._initializing = False

    def _initialize_layers_inner(self, project: QgsProject) -> bool:
        base = self.base_layer
        if not is_alive(base):
            base = None
            self.base_layer = None
        if base is None:
            base = self._first_raster_layer(project)
        self.base_layer = base

        width, height, geotransform, crs_wkt, crs_authid = self._raster_geometry(base)
        state = load_state(project)
        panel = state.magic_panel_settings
        if panel.get("params"):
            self.wand_params = MagicWandParams(**panel["params"])
            self.selection_mode = panel.get("selection_mode", "single")
            self.brush_radius_px, self.brush_rectangle = panel.get("brush", (10, False))
            self.eraser_radius_px, self.eraser_rectangle = panel.get("eraser", (12, False))
        labels = self._labels_from_state_or_sidecar(project, state)
        self.label_store.set_labels(labels)

        # 已有分割图层则**接管**而不是再建一对（真机反馈：重载插件后图层越积越多）
        mask_layer = self._take_existing_layer(project, ROLE_MASK)
        annotation_layer = self._take_existing_layer(project, ROLE_ANNOTATIONS)
        adopted_mask = False
        if mask_layer is not None:
            try:
                self.mask_cache = MaskCache.adopt(mask_layer)
                adopted_mask = True
            except Exception as exc:
                self.notify(f"已有的「分割Mask」不可用（{exc}），将重建", level=2)
                remove_layer(project, mask_layer)
        if self.mask_cache is None:
            self.mask_cache = MaskCache(width, height, geotransform, crs_wkt, mask=None)
        self.mask_cache.set_labels(labels)
        self.mask_cache.set_opacity(mask_opacity())
        if annotation_layer is not None:
            self.annotation_layer = AnnotationLayer(existing_layer=annotation_layer)
        else:
            # 标注图层必须与底图同坐标系，否则烧录位置会错位
            self.annotation_layer = AnnotationLayer(crs_authid=crs_authid)
        self.annotation_layer.set_labels(labels)

        active = state.active_label_id or (labels[0].id if labels else None)
        self._active_label_id = active
        self.annotation_layer.set_active_label(active, labels)

        # 用分组装我们这两个图层，并把分组置顶 —— 这样底图无论如何都在下面。
        # **只搬动我们自己的图层**（摘节点 → 校验 → 加入分组），绝不移动底图：
        # addMapLayer/insertLayer 对已有节点的图层会新建节点（"面板图层变多"的根因），
        # 而且 QGIS 把新图层追加到图例**末尾**，所以必须靠"分组置顶"来保证可见性。
        self.group = ensure_group(project)
        self._ensure_group_on_top()
        self.group = self.group or ensure_group(project)
        if annotation_layer is not None:
            self.group.addLayer(self.annotation_layer.layer)
        else:
            add_layer(project, self.annotation_layer.layer, self.group)
        if adopted_mask:
            self.group.addLayer(self.mask_cache.layer)
        else:
            add_layer(project, self.mask_cache.layer, self.group)
        self._enforce_layer_order(base)
        # 收敛保证：保留"我正在用的这两个"，其余同名/同角色的全部删掉
        removed = self.cleanup_duplicate_layers(
            self.mask_cache.layer if self.mask_cache.is_alive() else None,
            self.annotation_layer.layer if is_alive(self.annotation_layer.layer) else None,
            notify=False,
        )
        self._log(
            f"initialize_layers 结束（清理 {removed} 个多余图层）；"
            f"当前图层 {self._layer_inventory()}"
        )
        # 延后一拍再收敛一次：防止"初始化之后、同一轮事件里"又被其它路径加进来图层
        # （真机上出现过同一秒两套图层的情况）
        try:
            QTimer.singleShot(0, self._deferred_cleanup)
        except Exception:  # pragma: no cover - 无事件循环
            pass

        self.burn_controller = BurnController(self.annotation_layer, self.mask_cache)
        if not self.annotation_layer.layer.isEditable():
            self.annotation_layer.layer.startEditing()
        try:
            self.iface.setActiveLayer(self.annotation_layer.layer)
        except Exception:  # pragma: no cover - 无 GUI
            pass
        self._start_autosave()
        self._sync_panel()
        self._rebuild_shortcuts()
        self._sync_tool_panel()
        if self.dual_view_action is not None and self.dual_view_action.isChecked():
            self.toggle_dual_view(True)

        self.notify(
            f"[v{PLUGIN_VERSION}] 分割图层已就绪（{width}×{height}，底图："
            f"{base.name() if base else '虚拟网格'}）；{sidecar_summary(project)}",
            level=0,
        )
        return True

    def _find_layer_by_source(self, path: str):
        """按数据源路径找已在工程里的图层（避免同一张影像被加载多次）。"""
        try:
            target = os.path.normcase(os.path.normpath(str(path)))
        except Exception:  # pragma: no cover
            return None
        for layer in QgsProject.instance().mapLayers().values():
            try:
                source = str(layer.source()).split("|")[0]
                candidate = os.path.normcase(os.path.normpath(source))
            except Exception:  # pragma: no cover
                continue
            if candidate == target:
                return layer
        return None

    def normalize_layer_tree(self) -> int:
        """清理**图层树**里的孤儿/重复节点（**不移动**任何图层）。

        真机反馈的根因：``QgsLayerTreeGroup.insertLayer()`` 只在**本分组子树**里查找，
        底图节点挂在根下时找不到就**新建节点** → 同一个图层在面板里出现两次、每次都加一个。
        因此本插件现在**完全不动**图层与分组的位置，只做两件安全的事：

        1. 孤儿节点（图层已不在工程里）→ 摘掉节点；
        2. 同一图层的重复节点 → 只保留第一个，其余摘掉；摘完再校验图层仍在工程里，
           万一被连带移除（QGIS 的 registry bridge 会这么做）就把它重新加回工程。

        注意：这里刻意用 ``removeChildNode(node)``（删节点）而不是 ``removeLayer(layer)``
        —— 后者会把图层从工程里一并删掉（实测会导致"对象已删除"崩溃）。
        """
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        project_ids = set(project.mapLayers().keys())
        removed = 0
        seen: set[str] = set()
        for node in list(root.findLayers()):
            try:
                layer_id = node.layerId()
                layer = node.layer()
                parent = node.parent()
            except Exception:  # pragma: no cover
                continue
            if layer_id in project_ids and layer_id not in seen:
                seen.add(layer_id)
                continue
            try:
                parent.removeChildNode(node)
                removed += 1
            except Exception:  # pragma: no cover - 不是分组节点
                continue
            # 校验：图层不能被连带删掉
            if layer is not None and layer_id not in project.mapLayers():
                try:
                    project.addMapLayer(layer, True)
                    self._log(f"图层树清理：图层 {layer.name()} 被连带移除，已重新加入工程")
                except Exception:  # pragma: no cover
                    pass
        return removed

    def _ensure_group_on_top(self) -> None:
        """让「Toolbox 分割」分组位于图层树顶部，保证分割结果不被底图盖住。

        **只搬动本插件自己的两个图层**，绝不触碰底图。搬动时逐个摘节点、搬完校验图层
        仍在工程里（被连带移除就加回去），最后只删除**已空**的旧分组
        （还有子节点的旧分组保持原样，避免误删用户的图层）。
        """
        root = QgsProject.instance().layerTreeRoot()
        children = root.children()
        existing = root.findGroup(GROUP_NAME)
        if existing is not None and children and children[0] is existing:
            self.group = existing
            return
        target = root.insertGroup(0, GROUP_NAME)
        owned = [
            layer
            for layer in (
                self.annotation_layer.layer if self.annotation_layer is not None else None,
                self.mask_cache.layer if self.mask_cache is not None else None,
            )
            if layer is not None and is_alive(layer)
        ]
        for layer in owned:
            try:
                node = self._node_for_layer(layer.id())
                parent = node.parent() if node is not None else None
                if parent is not None:
                    try:
                        parent.removeChildNode(node)  # 只删节点；下面会校验图层是否还在
                    except Exception:  # pragma: no cover
                        pass
                if layer.id() not in QgsProject.instance().mapLayers():
                    QgsProject.instance().addMapLayer(layer, False)  # 被连带移除则加回
                target.addLayer(layer)
            except Exception:  # pragma: no cover
                continue
        if existing is not None and existing is not target and not existing.children():
            try:
                root.removeChildNode(existing)  # 只删空分组，安全
            except Exception:  # pragma: no cover
                pass
        self.group = target

    def _node_for_layer(self, layer_id: str):
        """按 layerId 找图层树节点。

        **坑**：``QgsLayerTreeGroup.findLayer(id)`` 在本版本里**不递归**（根层级/子分组里
        的图层找不到），而 ``findLayers()`` 是递归的 —— 一律用后者，别用 findLayer。
        """
        try:
            for node in QgsProject.instance().layerTreeRoot().findLayers():
                if node.layerId() == layer_id:
                    return node
        except Exception:  # pragma: no cover
            return None
        return None

    def _lower_base_layer(self, base) -> bool:
        """把底图移到图例**末尾**（最下面），保证分割结果不被遮住。

        写法：摘掉它的节点（图层可能因此掉出工程 → 立刻校验并加回），再
        ``addMapLayer(..., True)`` 追加到末尾（QGIS 新图层总是追加到末尾）。
        这样**不会**产生重复节点 —— 关键是用 :meth:`_node_for_layer`（递归查找）定位节点。
        """
        if base is None or not is_alive(base):
            return False
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        children = root.children()
        if children and getattr(children[-1], "layerId", lambda: "")() == base.id():
            return False  # 已经在最下面
        node = self._node_for_layer(base.id())
        if node is None:
            return False
        parent = node.parent()
        if parent is None:
            return False
        try:
            parent.removeChildNode(node)
        except Exception:  # pragma: no cover
            return False
        if base.id() not in project.mapLayers():
            try:
                project.addMapLayer(base, False)
            except Exception:  # pragma: no cover
                return False
        try:
            project.addMapLayer(base, True)
        except Exception:  # pragma: no cover
            return False
        return True

    def _enforce_layer_order(self, base) -> None:
        """收尾：分组置顶 + 底图压到最下面 + 清理重复/孤儿节点。

        只搬动``base``（用户的底图）与**我们自己的**两个图层，而且每次搬动都遵循
        "摘节点 → 校验图层仍在工程里（不在就加回）→ 重新添加"这个唯一验证过
        不产生重复节点的写法。
        """
        orphans = self.normalize_layer_tree()
        if orphans:
            self._log(f"图层树清理：删除 {orphans} 个孤儿/重复节点")
        if self._lower_base_layer(base):
            self._log("已把底图放到图层树最下方（分割结果不会被遮住）")
        self._ensure_group_on_top()
        orphans = self.normalize_layer_tree()
        if orphans:
            self._log(f"图层树清理：删除 {orphans} 个重复节点（置顶后）")
        root = QgsProject.instance().layerTreeRoot()
        children = root.children()
        if children and self.group is not None and children[0] is not self.group:
            self._log("提示：「Toolbox 分割」分组不在图层树最上方，底图可能遮住分割结果")
        self._log(f"图层顺序检查完成；当前图层 {self._layer_inventory()}")

    def _teardown_layers(self) -> None:
        """移除**所有**分割图层（按角色属性找，不只插件记住的那两个）。

        注意：这里先把图层从工程里摘掉再复位状态；对象可能已被销毁，
        所以整个过程都走 :meth:`_reset_state` 的存活检查。
        """
        project = QgsProject.instance()
        for role in (ROLE_MASK, ROLE_ANNOTATIONS):
            for layer in find_layers_by_role(project, role):
                remove_layer(project, layer)
        self._reset_state(dispose_mask=True)

    def _take_existing_layer(self, project: QgsProject, role: str):
        """取该角色的第一个可用图层，并清理多余副本（返回 None 表示没有可用的）。"""
        layers = find_layers_by_role(project, role)
        if not layers:
            return None
        keep = None
        removed = 0
        for layer in layers:
            if keep is None and layer.isValid():
                keep = layer
                continue
            remove_layer(project, layer)
            removed += 1
        if removed:
            self.notify(f"清理了 {removed} 个重复/失效的分割图层", level=1)
        return keep

    def cleanup_duplicate_layers(
        self,
        keep_mask=None,
        keep_annotation=None,
        *,
        notify: bool = True,
    ) -> int:
        """自愈：把重复/失效的分割图层清成"只留一套"。

        ``keep_mask`` / ``keep_annotation`` 指定**必须保留**的图层（默认保留"第一个可用"）。
        初始化末尾会传入"我正在用的那两个"，这样即便发生并发/重复初始化，
        最终工程里也只会剩下真正在被使用的那一套 —— 不再依赖"谁是第一个"。

        同时按 **角色属性** 与 **图层名**（``分割Mask``/``分割标注`` 前缀）识别，
        这样连早期版本创建、没有角色属性的图层也能被收拾干净。
        """
        project = QgsProject.instance()
        removed = 0
        plan = (
            (ROLE_MASK, ("分割Mask", "分割 Mask"), keep_mask),
            (ROLE_ANNOTATIONS, ("分割标注", "分割 标注"), keep_annotation),
        )
        for role, prefixes, keep in plan:
            candidates: list = []
            seen: set[str] = set()
            for layer in find_layers_by_role(project, role):
                if layer.id() not in seen:
                    candidates.append(layer)
                    seen.add(layer.id())
            for layer in list(project.mapLayers().values()):
                try:
                    if layer.id() in seen:
                        continue
                    name = layer.name()
                except Exception:  # pragma: no cover - 已销毁
                    continue
                if any(name.startswith(prefix) for prefix in prefixes):
                    candidates.append(layer)
                    seen.add(layer.id())
            if not candidates:
                continue
            keep_layer = keep if keep is not None else None
            if keep_layer is None:
                for layer in candidates:
                    try:
                        if layer.isValid():
                            keep_layer = layer
                            break
                    except Exception:  # pragma: no cover
                        continue
            for layer in candidates:
                if layer is keep_layer:
                    try:
                        layer.setCustomProperty(ROLE_PROPERTY, role)
                    except Exception:  # pragma: no cover
                        pass
                    continue
                remove_layer(project, layer)
                removed += 1
        if removed and notify:
            self.notify(
                f"已清理 {removed} 个重复/失效的分割图层（只保留一套）", level=1
            )
        return removed

    def _deferred_cleanup(self) -> None:
        """事件循环下一拍再清一次（只留正在用的那两个图层）。"""
        try:
            keep_mask = (
                self.mask_cache.layer
                if self.mask_cache is not None and self.mask_cache.is_alive()
                else None
            )
            keep_annotation = (
                self.annotation_layer.layer
                if self.annotation_layer is not None and is_alive(self.annotation_layer.layer)
                else None
            )
            removed = self.cleanup_duplicate_layers(
                keep_mask, keep_annotation, notify=False
            )
            if removed:
                self._log(
                    f"延后清理：删除了 {removed} 个初始化后新增的多余分割图层；"
                    f"当前图层 {self._layer_inventory()}"
                )
        except Exception:  # pragma: no cover - 清理失败不影响主流程
            pass

    def _layer_inventory(self) -> list[str]:
        """当前工程的图层清单（名字/角色），用于排障日志。"""
        inventory = []
        try:
            project = QgsProject.instance()
        except Exception:  # pragma: no cover
            return inventory
        for layer in project.mapLayers().values():
            try:
                role = str(layer.customProperty(ROLE_PROPERTY) or "-")
                valid = "有效" if layer.isValid() else "失效"
                inventory.append(f"{layer.name()}[{role},{valid}]")
            except Exception:  # pragma: no cover
                inventory.append("<已销毁>")
        return inventory

    def _labels_from_state_or_sidecar(self, project: QgsProject, state: DocumentState) -> list[LabelClass]:
        """标签来源优先级：工程状态 → 分割结果文件夹中的 labels.json → 默认标签。"""
        labels = self.label_store.labels()
        if labels and state.active_label_id is not None:
            return labels
        paths = project_sidecar_paths(project)
        payload = read_labels_json(paths["labels"])
        if payload:
            try:
                return [LabelClass.from_dict(item) for item in payload]
            except (TypeError, ValueError):
                pass
        return labels

    @staticmethod
    def _class_color(value):
        from qgis.PyQt.QtGui import QColor
        return QColor.fromHsv((int(value) * 137) % 360, 190, 220).name()

    def _resolve_preview(self):
        from qgis.PyQt.QtWidgets import QMessageBox
        tool = self.active_tool()
        if not isinstance(tool, MagicWandTool) or not tool.has_preview():
            return True
        answer = QMessageBox.question(self._main_window(), "未确认预览", "是否应用魔法棒预览？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel)
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Yes:
            tool.confirm()
            return not tool.has_preview()
        tool.clear_preview()
        return True

    def clear_mask(self):
        from qgis.PyQt.QtWidgets import QMessageBox
        from .adapters.undo import push_mask_patch
        if not self._mask_ready() or not self._resolve_preview():
            return False
        if QMessageBox.question(self._main_window(), "清空 Mask", "清空全部 Mask 像素？可撤销。") != QMessageBox.StandardButton.Yes:
            return False
        cache = self.mask_cache
        return push_mask_patch(self.annotation_layer.layer, cache, (0,0,cache.width,cache.height), cache.mask, np.zeros_like(cache.mask), "清空 Mask")

    def restore_autosave(self):
        from .core.project_io import load_autosave
        from .adapters.undo import push_mask_patch
        from qgis.PyQt.QtWidgets import QMessageBox
        if not self._mask_ready():
            return False
        path = project_sidecar_paths(QgsProject.instance())["autosave"]
        state, mask = load_autosave(path)
        cache = self.mask_cache
        if mask is None or mask.shape != cache.mask.shape:
            self.notify("没有可恢复的匹配 Mask 快照", 2)
            return False
        if state.get("base_source") and self.base_layer and state["base_source"] != self.base_layer.source():
            self.notify("自动保存属于另一幅底图", 2)
            return False
        if QMessageBox.question(self._main_window(), "恢复自动保存", "用自动保存快照恢复 Mask 和标签？") != QMessageBox.StandardButton.Yes:
            return False
        push_mask_patch(self.annotation_layer.layer, cache, (0,0,cache.width,cache.height), cache.mask, mask, "恢复自动保存")
        if state.get("labels"):
            self.label_store.set_labels([LabelClass.from_dict(v) for v in state["labels"]])
            cache.set_labels(self.label_store.labels())
            self._sync_panel()
            self._rebuild_shortcuts()
        if "annotations" in state:
            from qgis.core import QgsFeature, QgsGeometry
            layer = self.annotation_layer.layer
            self.burn_controller.disconnect_signals()
            layer.deleteFeatures([feature.id() for feature in layer.getFeatures()])
            for entry in state["annotations"]:
                if entry is None:
                    continue
                wkt, label_id, source_tool = entry
                feature = QgsFeature(layer.fields())
                feature.setGeometry(QgsGeometry.fromWkt(wkt))
                feature["label_id"] = label_id
                feature["source_tool"] = source_tool
                layer.addFeature(feature)
            layer.undoStack().clear()
            self.burn_controller = BurnController(self.annotation_layer, cache)
            self.burn_controller.adopt_current_state()
            cache.set_mask(mask)
            cache.flush()
        self._active_label_id = state.get("active_label_id") or self.active_label_id()
        self.annotation_layer.refresh_labels(self.label_store.labels(), self.active_label_id())
        self._sync_panel()
        self._persist_labels()
        self.notify("已恢复自动保存 Mask、标注和标签", 0)
        return True

    def export_class_masks(self):
        if not self._mask_ready():
            return False
        directory = QFileDialog.getExistingDirectory(self._main_window(), "分标签导出 Mask")
        if not directory:
            return False
        from .core.project_io import write_mask_tif
        for value in np.unique(self.mask_cache.mask):
            if value:
                write_mask_tif(str(Path(directory) / f"class_{value}.tif"), (self.mask_cache.mask == value).astype(np.uint16), self.mask_cache.geotransform, self.mask_cache.crs_wkt)
        self.notify(f"已分标签导出：{directory}", 0)
        return True

    def show_pixel_info(self):
        from .tools.pixel_info_tool import PixelInfoTool
        if self._mask_ready():
            canvas = self._map_canvas()
            canvas.setMapTool(PixelInfoTool(canvas, ToolContext(self)))

    def active_label_id(self) -> int:
        return int(self._active_label_id or 0)

    # ------------------------------------------------------------------ 成果
    def save_results(self) -> bool:
        """保存分割结果：mask.tif + annotations.gpkg + labels.json + 工程状态。"""
        if not self._layers_alive():
            self.notify("请先初始化分割图层", level=2)
            return False
        if not self._resolve_preview():
            return False
        project = QgsProject.instance()
        paths = ensure_project_sidecars(project)
        self._sidecar_ready = True
        try:
            self.mask_cache.save_to(paths["mask"])
            write_annotations(self.annotation_layer.layer, paths["annotations"])
            state = self._document_state()
            save_labels_json(paths["labels"], state, self.label_store.labels())
            save_state(project, state)
        except Exception as exc:  # pragma: no cover - IO 失败
            self.notify(f"保存失败：{exc}", level=2)
            return False
        self.notify(f"分割成果已保存：{paths['dir']}", level=0)
        if not is_project_saved(project):
            self.notify("注意：当前 QGIS 工程尚未保存，成果在临时目录里；请保存工程。", level=2)
        return True

    def load_results(self) -> bool:
        """恢复分割结果：Mask / 标注 / 标签表一起加载回来。"""
        project = QgsProject.instance()
        paths = project_sidecar_paths(project)
        mask_path = Path(paths["mask"])
        annotations_path = Path(paths["annotations"])
        if not mask_path.is_file() and not annotations_path.is_file():
            self.notify(f"分割结果文件夹里没有可恢复的成果：{paths['dir']}", level=2)
            return False
        try:
            mask, metadata = (
                read_mask_tif(mask_path) if mask_path.is_file() else (None, {})
            )
        except Exception as exc:
            self.notify(f"读取 Mask 失败：{exc}", level=2)
            return False

        self._teardown_layers()
        for role in (ROLE_MASK, ROLE_ANNOTATIONS):
            for layer in find_layers_by_role(project, role):
                remove_layer(project, layer)
        label_payload = read_labels_json(paths["labels"])
        if label_payload:
            try:
                self.label_store.set_labels([LabelClass.from_dict(item) for item in label_payload])
            except (TypeError, ValueError):
                pass
        labels = self.label_store.labels()

        if mask is not None:
            height, width = mask.shape
            geotransform = tuple(metadata.get("geotransform") or pixel_geotransform(height))
            crs_wkt = metadata.get("crs_wkt")
        else:
            width, height, geotransform, crs_wkt, _authid = self._raster_geometry(self.base_layer)

        self.mask_cache = MaskCache(width, height, geotransform, crs_wkt, mask=mask)
        self.mask_cache.set_labels(labels)
        self.mask_cache.set_opacity(mask_opacity())

        crs_authid = None
        if crs_wkt:
            from qgis.core import QgsCoordinateReferenceSystem

            crs = QgsCoordinateReferenceSystem.fromWkt(crs_wkt)
            crs_authid = crs.authid() if crs.isValid() and crs.authid() else None
        self.annotation_layer = AnnotationLayer(crs_authid=crs_authid or "EPSG:3857")
        if annotations_path.is_file():
            source = open_annotations(str(annotations_path))
            if source is not None:
                self.annotation_layer.layer.dataProvider().addFeatures(list(source.getFeatures()))
                source = None  # 不持有分割结果文件的读取句柄，Windows 下后续保存才能原子替换。
        self.annotation_layer.set_labels(labels)
        active = load_state(project).active_label_id
        self._active_label_id = active if active in {label.id for label in labels} else (labels[0].id if labels else None)
        self.annotation_layer.set_active_label(self._active_label_id, labels)

        self.group = ensure_group(project)
        add_layer(project, self.mask_cache.layer, self.group)
        add_layer(project, self.annotation_layer.layer, self.group)
        self.burn_controller = BurnController(self.annotation_layer, self.mask_cache)
        adopted = self.burn_controller.adopt_current_state()
        if not self.annotation_layer.layer.isEditable():
            self.annotation_layer.layer.startEditing()
        self._start_autosave()
        self._sync_panel()
        self._rebuild_shortcuts()
        self.notify(
            f"已恢复分割结果：Mask {width}×{height}、标注 {adopted} 条（{paths['dir']}）", level=0
        )
        return True

    def _document_state(self) -> DocumentState:
        state = load_state(QgsProject.instance())
        state.active_label_id = self.active_label_id() or state.active_label_id
        state.magic_panel_settings = {"params": self.wand_params.to_dict(), "selection_mode": self.selection_mode,
            "brush": [self.brush_radius_px, self.brush_rectangle], "eraser": [self.eraser_radius_px, self.eraser_rectangle]}
        if self.dual_view is not None and is_alive(self.dual_view):
            state.display_state["dual_view"] = {"hidden": list(self.dual_view.hidden_layers),
                "sync_extent": self.dual_view.synchronizer.sync_extent, "sync_cursor": self.dual_view.synchronizer.sync_cursor, "independent": self.dual_view.independent_layers.isChecked()}
        if self.base_layer:
            state.display_state["base_source"] = self.base_layer.source()
        return state

    # ------------------------------------------------------------------ 自动保存
    def _start_autosave(self) -> None:
        self._stop_autosave()
        interval = autosave_interval_ms()
        if interval <= 0:
            return
        timer = QTimer()
        timer.setInterval(interval)
        timer.timeout.connect(self.autosave)
        timer.start()
        self._autosave_timer = timer

    def _stop_autosave(self) -> None:
        if self._autosave_timer is not None:
            try:
                self._autosave_timer.stop()
            except Exception:  # pragma: no cover
                pass
            self._autosave_timer = None

    def autosave(self) -> bool:
        """写自动保存副本（**不提交图层编辑**，因此不会清空撤销历史）。"""
        if self.mask_cache is None or not self.mask_cache.is_alive():
            return False
        project = QgsProject.instance()
        try:
            path = autosave_path(project)
            from .core.project_io import write_mask_tif
            snapshot = str(Path(path).with_suffix(".mask.tif"))
            write_mask_tif(snapshot, self.mask_cache.mask, self.mask_cache.geotransform, self.mask_cache.crs_wkt)
            state = json.loads(self._document_state().to_json())
            state["labels"] = [label.to_dict() for label in self.label_store.labels()]
            state["annotations"] = [self.annotation_layer.wkt_and_label(feature.id()) for feature in self.annotation_layer.layer.getFeatures()]
            state["base_source"] = self.base_layer.source() if self.base_layer else None
            save_autosave(path, state, mask_path=snapshot)
            return True
        except Exception:  # pragma: no cover - 自动保存失败不打扰用户
            return False

    # ------------------------------------------------------------------ 工具
    def activate_tool(self, tool_name: str, checked: bool) -> None:
        """激活/停用插件的地图工具（魔法棒 / 笔刷 / 橡皮擦 / 矩形 / 多边形）。"""
        if not checked:
            if not self._resolve_preview():
                action = self._tool_actions.get(tool_name)
                if action:
                    action.blockSignals(True)
                    action.setChecked(True)
                    action.blockSignals(False)
                return
            self._unset_active_tool(tool_name)
            return
        if not self._layers_alive():
            self.notify("请先导入底图（会自动创建分割图层）", level=2)
            self._uncheck_tool_actions()
            return
        canvas = self._map_canvas()
        if canvas is None:
            return
        self._uncheck_tool_actions(except_name=tool_name)
        context = ToolContext(self, canvas)
        if not self._resolve_preview():
            return
        if tool_name == "select":
            tool = MaskSelectionTool(canvas, context)
        elif tool_name == "magic_wand":
            tool = MagicWandTool(canvas, context)
            if self.tool_panel:
                tool.only_new = self.tool_panel.only_new.isChecked()
        elif tool_name in ("brush", "eraser"):
            tool = PaintTool(canvas, context, erase=(tool_name == "eraser"))
        elif tool_name == "rectangle":
            tool = RectangleDrawTool(canvas, context)
        elif tool_name == "polygon":
            tool = PolygonDrawTool(canvas, context)
        else:  # pragma: no cover - 防御
            return
        self.magic_wand_tool = tool  # 统一保存"当前插件工具"
        self._active_tool_name = tool_name
        canvas.setMapTool(tool)
        self._connect_map_tool_hook(canvas)
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_active_tool(tool_name)
        hints = {
            "magic_wand": "魔法棒：单击取种子 → 生成预览 → 面板「确认预览」写入 Mask（Ctrl+滚轮调容差）",
            "brush": "笔刷：按住左键涂抹活动标签（Ctrl+滚轮调半径；[ ] 也可）",
            "eraser": "橡皮擦：按住左键擦除为背景（Ctrl+滚轮调半径；[ ] 也可）",
            "rectangle": "矩形：按下拖动松手即成面（自动烧录进 Mask）",
            "polygon": "多边形：按下左键拖动连续绘制，双击/右键/回车结束，Esc 取消",
        }
        self.notify(hints.get(tool_name, tool_name), level=1)

    def active_tool(self):
        """返回当前激活的插件工具对象（没有则 None）。"""
        tool = self.magic_wand_tool
        if tool is None or not is_alive(tool):
            return None
        return tool

    def _activate_canvas(self, canvas):
        if canvas is self._editing_canvas:
            return
        if not self._resolve_preview():
            return
        name = self._active_tool_name
        old = self.active_tool()
        if old is not None:
            old.canvas.unsetMapTool(old)
        self._editing_canvas = canvas
        if name:
            self.activate_tool(name, True)

    def _map_canvas(self):
        if self._editing_canvas is not None and is_alive(self._editing_canvas):
            return self._editing_canvas
        try:
            return self.iface.mapCanvas()
        except Exception:  # pragma: no cover - 无 GUI
            return None

    def _unset_active_tool(self, tool_name: str) -> None:
        """停用指定工具（若是当前工具则从画布上摘掉）。"""
        if getattr(self, "_active_tool_name", None) != tool_name:
            return
        canvas = self._map_canvas()
        tool = self.magic_wand_tool
        self.magic_wand_tool = None
        self._active_tool_name = None
        if canvas is not None and tool is not None:
            try:
                canvas.unsetMapTool(tool)
            except Exception:  # pragma: no cover - 已被替换/销毁
                pass

    def _uncheck_tool_actions(self, except_name: str | None = None) -> None:
        """取消勾选其它工具按钮（不触发递归）。"""
        for name, action in self._tool_actions.items():
            if name == except_name or action is None:
                continue
            try:
                action.blockSignals(True)
                action.setChecked(False)
                action.blockSignals(False)
            except Exception:  # pragma: no cover
                pass

    def _connect_map_tool_hook(self, canvas) -> None:
        """用户切回 QGIS 原生工具时，同步取消插件工具按钮的勾选状态。"""
        if self._map_tool_hook_connected:
            return
        try:
            canvas.mapToolSet.connect(self._on_map_tool_changed)
            self._map_tool_hook_connected = True
        except Exception:  # pragma: no cover - 老版本
            pass

    def _on_map_tool_changed(self, new_tool, _old_tool) -> None:
        if new_tool is self.magic_wand_tool:
            return
        self.magic_wand_tool = None
        self._active_tool_name = None
        self._uncheck_tool_actions()

    # ------------------------------------------------------------------ 笔刷设置
    def set_brush_radius(self, radius: int) -> int:
        """设置笔刷半径（图像像素）：写回设置文件、同步面板与当前激活的工具。"""
        self.brush_radius_px = int(max(1, min(400, int(radius))))
        save_brush_settings(self.brush_radius_px, self.brush_rectangle)
        self._sync_brush_ui()
        return self.brush_radius_px

    def set_brush_rectangle(self, rectangle: bool) -> bool:
        """切换圆形/矩形足迹：写回设置文件、同步面板与当前激活的工具。"""
        self.brush_rectangle = bool(rectangle)
        save_brush_settings(self.brush_radius_px, self.brush_rectangle)
        self._sync_brush_ui()
        return self.brush_rectangle

    def set_eraser_radius(self, radius: int) -> int:
        """橡皮擦半径（独立于笔刷）。"""
        self.eraser_radius_px = int(max(1, min(400, int(radius))))
        save_eraser_settings(self.eraser_radius_px, self.eraser_rectangle)
        self._sync_brush_ui()
        return self.eraser_radius_px

    def set_eraser_rectangle(self, rectangle: bool) -> bool:
        """橡皮擦足迹形状。"""
        self.eraser_rectangle = bool(rectangle)
        save_eraser_settings(self.eraser_radius_px, self.eraser_rectangle)
        self._sync_brush_ui()
        return self.eraser_rectangle

    def _sync_brush_ui(self) -> None:
        """把笔刷/橡皮擦参数同步到两个面板与正在使用的工具（避免四处不一致）。"""
        if self.label_panel is not None and is_alive(self.label_panel):
            try:
                self.label_panel.set_brush_settings(self.brush_radius_px, self.brush_rectangle)
            except Exception:  # pragma: no cover - 面板已销毁
                pass
        self._sync_tool_panel()
        self._apply_brush_to_tool()

    def _apply_brush_to_tool(self) -> None:
        """按当前工具是笔刷还是橡皮擦，把对应参数塞进工具并重画足迹。"""
        tool = self.active_tool()
        if not isinstance(tool, PaintTool):
            return
        if tool.erase:
            tool.radius_px = self.eraser_radius_px
            tool.rectangle = self.eraser_rectangle
        else:
            tool.radius_px = self.brush_radius_px
            tool.rectangle = self.brush_rectangle
        try:
            tool.refresh_footprint()
        except Exception:  # pragma: no cover
            pass

    def _first_raster_layer(self, project: QgsProject) -> QgsRasterLayer | None:
        """取第一个"普通"栅格作为底图（**跳过**插件自己的「分割Mask」图层）。"""
        for layer in project.mapLayers().values():
            if not isinstance(layer, QgsRasterLayer) or not layer.isValid():
                continue
            try:
                if layer.customProperty("toolbox_segmentation/role") is not None:
                    continue  # 分割Mask 不是底图
            except Exception:  # pragma: no cover
                pass
            return layer
        return None

    @staticmethod
    def _raster_geometry(base: QgsRasterLayer | None):
        """返回 ``(width, height, geotransform, crs_wkt, crs_authid)``；无底图时用虚拟像素网格。"""
        if is_alive(base) and base.isValid():
            provider = base.dataProvider()
            extent = provider.extent()
            width = base.width()
            height = base.height()
            res_x = base.rasterUnitsPerPixelX()
            res_y = base.rasterUnitsPerPixelY()
            geotransform = (
                extent.xMinimum(),
                res_x,
                0.0,
                extent.yMaximum(),
                0.0,
                -res_y,
            )
            crs = base.crs()
            crs_wkt = crs.toWkt() if crs.isValid() else None
            crs_authid = crs.authid() if crs.isValid() and crs.authid() else "EPSG:3857"
            return width, height, geotransform, crs_wkt, crs_authid
        return 1024, 1024, pixel_geotransform(1024), None, "EPSG:3857"

    def notify(self, message: str, level: int = 0) -> None:
        """所有提示写进 **QGIS 原生日志面板**（真机反馈 #3：不要横幅堆叠）。

        level 0=成功 1=信息 2=警告；同时记到 ``self.last_message`` 便于自检断言。
        """
        self.last_message = str(message)
        try:
            from .settings import append_log_line

            append_log_line(str(message), level=level)
        except Exception:  # pragma: no cover - 日志写入失败不影响功能
            pass
        try:
            from qgis.core import QgsMessageLog

            level_enum = (
                Qgis.MessageLevel.Success
                if level == 0
                else Qgis.MessageLevel.Info
                if level == 1
                else Qgis.MessageLevel.Warning
            )
            QgsMessageLog.logMessage(str(message), "Toolbox 图像分割", level_enum)
        except Exception:  # pragma: no cover - 无 GUI 环境
            print(f"[图像分割] {message}")
