"""QGIS 图像分割工具、栅格预览和 Mask 工程管理。"""

from __future__ import annotations

import os
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
from qgis.core import Qgis, QgsLayerTreeGroup, QgsProject, QgsRasterLayer
from qgis.gui import QgsDockWidget
from qgis.PyQt.QtCore import QByteArray, QEvent, QObject, QSignalBlocker, Qt, QTimer
from qgis.PyQt.QtGui import QAction, QKeySequence, QShortcut
from qgis.PyQt.QtWidgets import (QApplication, QComboBox, QFileDialog, QListWidget, QListWidgetItem, QMenu, QMessageBox,
                                 QPushButton, QTabWidget, QToolBar, QToolButton, QVBoxLayout, QWidget)

from . import __version__ as PLUGIN_VERSION
from .adapters import export_io
from .adapters.comparison_layout import ComparisonLayout
from .adapters.comparison_window import ComparisonWindow
from .adapters.map_view_sync import CanvasSynchronizer
from .adapters.mask_cache import MaskCache
from .adapters.preview_layer import PreviewLayer
from .adapters.undo import push_mask_patch, release_commands
from .adapters.qt_utils import is_alive
from .adapters.project_store import (
    ROLE_PREVIEW,
    ROLE_MASK,
    ROLE_PROPERTY,
    add_layer,
    autosave_path,
    ensure_group,
    ensure_project_sidecars,
    find_layers_by_role,
    is_project_saved,
    load_state,
    project_sidecar_paths,
    read_labels_json,
    remove_layer,
    save_labels_json,
    save_state,
    sidecar_summary,
)
from .core.label_store import LabelStore
from .core.models import DocumentState, LabelClass, MagicWandParams
from .core.project_io import pixel_geotransform, read_mask_tif, save_autosave
from .icons import icon
from .settings import (
    autosave_interval_ms,
    brush_settings,
    comparison_view_floating,
    last_base_image_path,
    last_directory,
    mask_opacity,
    preview_opacity,
    save_brush_settings,
    save_wand_settings,
    update_section,
    wand_settings,
)
from .tools.draw_tools import PolygonDrawTool, RectangleDrawTool
from .tools.magic_wand_tool import MagicWandTool
from .tools.paint_tool import PaintTool
from .tools.pixel_info_tool import PixelInfoTool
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

    def is_mask_rendering(self, editing_canvas) -> bool:
        if editing_canvas.isDrawing():
            return True
        canvases = (self._plugin.iface.mapCanvas(), *self._plugin._comparison_views)
        return any(
            canvas is not editing_canvas and is_alive(canvas) and canvas.isVisible()
            and self.mask_cache.layer in canvas.layers() and canvas.isDrawing()
            for canvas in canvases
        )

    def pause_mask_preview_jobs(self, editing_canvas):
        paused = []
        canvases = dict.fromkeys((editing_canvas, self._plugin.iface.mapCanvas(), *self._plugin._comparison_views))
        for canvas in canvases:
            if not is_alive(canvas) or self.mask_cache.layer not in canvas.layers():
                continue
            if canvas.previewJobsEnabled():
                canvas.setPreviewJobsEnabled(False)
                # isDrawing only tracks the main job. Stop remaining preview
                # jobs without interrupting a foreground render.
                if not canvas.isDrawing():
                    canvas.stopRendering()
                paused.append(canvas)
        return paused

    def show_mask_preview(self, mask, bbox, color) -> None:
        self._plugin._ensure_preview_layer().show(mask, bbox, color)

    def clear_mask_preview(self) -> None:
        preview = self._plugin.preview_layer
        if preview is not None:
            preview.clear()

    @property
    def brush_radius_px(self) -> int:
        return self._plugin.brush_radius_px

    @property
    def brush_rectangle(self) -> bool:
        return self._plugin.brush_rectangle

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
        """识别只取底图渲染颜色。"""
        base = self._plugin.base_layer
        return [base] if is_alive(base) and base.isValid() else []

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

    def set_brush_radius(self, radius: int) -> int:
        return self._plugin.set_brush_radius(radius)

    def set_brush_footprint(self, rectangle: bool) -> None:
        self._plugin.set_brush_rectangle(rectangle)

    def set_wand_params(self, params: MagicWandParams) -> None:
        self._plugin.set_wand_params(params)

    def notify_preview(self, pixels: int | None) -> None:
        """预览状态变化 → 面板显示"待确认 N 像素"并启用确认按钮。"""
        self._plugin.notify_preview_state(pixels)

    def notify(self, message: str, level: int = 0) -> None:
        self._plugin.notify(message, level)


class ToolboxSegmentationPlugin(QObject):
    """图像分割插件主对象。"""

    def __init__(self, iface) -> None:
        super().__init__()
        self.iface = iface
        self.actions: list[QAction] = []
        self._toolbar_actions: list[QAction] = []
        self._toolbar: QToolBar | None = None
        self._toolbar_toggle: QAction | None = None
        self.sidebar: QgsDockWidget | None = None
        self.sidebar_action: QAction | None = None
        self.undo_action: QAction | None = None
        self.redo_action: QAction | None = None
        self.group = None
        self.mask_cache: MaskCache | None = None
        self.preview_layer: PreviewLayer | None = None
        self.base_layer: QgsRasterLayer | None = None
        self.label_store = LabelStore()
        self.magic_wand_action: QAction | None = None
        self.magic_wand_tool: MagicWandTool | None = None
        self._active_label_id: int | None = None
        self._autosave_timer: QTimer | None = None
        self.last_message = ""
        self._project_hooks_connected = False
        self.brush_radius_px, self.brush_rectangle = brush_settings()
        _wand_dict, self.selection_mode = wand_settings()
        self.wand_params = MagicWandParams(**_wand_dict)
        self.tool_panel: ToolPanel | None = None
        self._raster_hook_connected = False
        self._initializing = False
        self.brush_action: QAction | None = None
        self.eraser_action: QAction | None = None
        self._tool_actions: dict[str, QAction] = {}
        self._active_tool_name: str | None = None
        self._map_tool_hook_canvas = None
        self.label_panel: LabelPanel | None = None
        self._shortcuts: list[QShortcut] = []
        self._current_layer_hook_connected = False
        self._sidecar_ready = False
        self._result_save_failed = False
        self._editing_canvas = None
        self._comparison_views = {}
        self._comparison_layout = None
        self._view_sync = None
        self._hover_canvas = None

    # ------------------------------------------------------------------ GUI
    def initGui(self) -> None:
        """建立菜单和工具条。"""
        QApplication.instance().installEventFilter(self)
        self._toolbar = self.iface.addToolBar("图像分割")
        self._toolbar.setObjectName("ToolboxSegmentationToolbar")
        self._toolbar_toggle = self._add_action("打开图像分割", "workspace", self._toggle_workspace)
        self._toolbar_toggle.setCheckable(True)
        self._toolbar.addAction(self._toolbar_toggle)
        self._add_action("打开图像…", "import_image", self.choose_base_image,
                         "打开图像作为分割底图，并创建分割Mask和预览Mask", toolbar=True)
        self._add_action("打开工程文件…", "open_project", self.open_project,
                         "打开 QGIS 工程并恢复分割 Mask 和标签", toolbar=True)
        self._add_action("保存项目", "save", self.save_project,
                         "保存 QGIS 工程和关联的 Mask、标签", toolbar=True)
        self._add_action("导入 Mask…", "import_mask", self.import_mask,
                         "导入 Mask 并替换当前 Mask，可撤销", toolbar=True)
        self._add_action("导出…", "export", self.show_export_dialog,
                         "设置并导出栅格、矢量或训练数据集", toolbar=True)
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
        self._add_action("清空 Mask", "clear_mask", self.clear_mask,
                         "清空当前 Mask 的全部像素，可撤销", toolbar=True)
        self._tool_actions = {
            "select": selection_action,
            "magic_wand": self.magic_wand_action,
            "brush": self.brush_action,
            "eraser": self.eraser_action,
            "rectangle": self.rectangle_action,
            "polygon": self.polygon_action,
        }
        self.undo_action = self._add_action("撤销 Mask 编辑", "undo", self._undo_mask_edit, toolbar=True)
        self.undo_action.setEnabled(False)
        self.redo_action = self._add_action("重做 Mask 编辑", "redo", self._redo_mask_edit, toolbar=True)
        self.redo_action.setEnabled(False)
        self._comparison_action = self._add_action(
            "新增对照视图", "compare", self.add_comparison_view,
            "新增对照视图，使用下拉箭头选择停靠或浮动",
            toolbar=True,
        )
        comparison_menu = QMenu(self._toolbar)
        comparison_menu.addAction("在主窗口打开", lambda: self.add_comparison_view(floating=False))
        comparison_menu.addAction("在独立窗口中打开", lambda: self.add_comparison_view(floating=True))
        self._comparison_action.setMenu(comparison_menu)
        self._tool_actions["pixel_info"] = self._tool_action("像素信息", "pixel_info", "点击地图查询像素信息")
        self.sidebar_action = self._add_action("显示侧栏", "sidebar", self._toggle_sidebar, toolbar=True)
        self.sidebar_action.setCheckable(True)
        self._connect_project_signals()
        self._connect_current_layer_hook()
        # 先自愈一次：清理历史上重复的分割图层（真机反馈：图层越积越多）
        self.cleanup_duplicate_layers()
        self._create_sidebar()
        startup = getattr(self.iface, "initializationCompleted", None)
        if startup is not None:
            startup.connect(self._collapse_on_startup)
        self._log(f"插件已加载（版本 {PLUGIN_VERSION}）")
        # 插件加载时的唯一自动行为：**工程里已经有我们的分割图层**才接管它们。
        # 绝不因为"工程里有栅格"就自动建层 —— 否则别的插件（例如 water_edit_qgis）
        # 加载影像时会把「Toolbox 分割」分组一起带出来（真机反馈）。
        if find_layers_by_role(QgsProject.instance(), ROLE_MASK):
            self.initialize_layers()
        self._restore_comparison_layout(QgsProject.instance())

    def _tool_action(self, text: str, tool_name: str, tooltip: str, *, toolbar: bool = True) -> QAction:
        """建一个可勾选的工具动作（互斥由 :meth:`activate_tool` 统一处理）。"""
        action = self._add_action(text, tool_name, None, tooltip, toolbar=toolbar)
        action.setCheckable(True)
        action.toggled.connect(
            lambda checked, name=tool_name: self.activate_tool(name, checked)
        )
        return action

    def _create_sidebar(self) -> None:
        dock = QgsDockWidget("图像分割", self._main_window())
        dock.setObjectName("ToolboxSegmentationSidebar")
        dock.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        tabs = QTabWidget(dock)
        self.tool_panel = ToolPanel(tabs)
        self.label_panel = LabelPanel(tabs)
        tabs.addTab(self.tool_panel, "工具参数")
        tabs.addTab(self.label_panel, "标签")
        panel = QWidget(tabs)
        self._comparison_panel = panel
        layout = QVBoxLayout(panel)
        self._comparison_picker = QComboBox(panel)
        self._comparison_picker.currentIndexChanged.connect(self._refresh_comparison_panel)
        layout.addWidget(self._comparison_picker)
        self._comparison_layers = QListWidget(panel)
        self._comparison_layers.itemChanged.connect(self._change_comparison_layer)
        layout.addWidget(self._comparison_layers)
        self._comparison_placement = QPushButton("切换窗口位置", panel)
        self._comparison_placement.clicked.connect(self._toggle_selected_comparison)
        layout.addWidget(self._comparison_placement)
        self._comparison_close = QPushButton("关闭对照视图", panel)
        self._comparison_close.clicked.connect(self._close_selected_comparison)
        layout.addWidget(self._comparison_close)
        tabs.addTab(panel, "对照视图")
        self._refresh_comparison_panel()
        dock.setWidget(tabs)
        self.sidebar = dock

        self.tool_panel.wandParamsChanged.connect(self._on_wand_params_changed)
        self.tool_panel.brushParamsChanged.connect(self._on_brush_params_changed)
        self.tool_panel.selectionModeChanged.connect(self.set_selection_mode)
        slider = self.tool_panel.preview_transparency
        slider.setValue(round((1 - preview_opacity()) * 100))
        self.tool_panel.previewOpacityChanged.connect(self._preview_opacity_changed)
        slider.sliderReleased.connect(self._save_preview_opacity)
        self.tool_panel.confirmRequested.connect(self.confirm_preview)
        self.tool_panel.cancelRequested.connect(self.cancel_preview)
        self.label_panel.labelsChanged.connect(self._on_labels_changed)
        self.label_panel.valueChangeRequested.connect(self.change_label_value)
        self.label_panel.activeLabelChanged.connect(self.set_active_label)
        self._sync_tool_panel()
        self._sync_panel()

        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.hide()
        dock.visibilityChanged.connect(self._sync_sidebar_action)

    def _sync_sidebar_action(self, visible: bool) -> None:
        self.sidebar_action.setChecked(visible)
        text = "隐藏侧栏" if visible else "显示侧栏"
        self.sidebar_action.setText(text)
        self.sidebar_action.setToolTip(text)
        self.sidebar_action.setStatusTip(text)
        # 从 QGIS 的“视图 → 面板”恢复 Dock 时，也展开工作区工具栏。
        if visible and not self._toolbar_toggle.isChecked():
            self._set_workspace_expanded(True)

    def _collapse_on_startup(self) -> None:
        """在 QGIS 恢复上次窗口布局后，关闭分割侧栏和工具。"""
        if self._comparison_views:
            return
        self.sidebar.hide()
        self._set_workspace_expanded(False)

    def _toggle_sidebar(self, visible: bool) -> None:
        if visible:
            if not self._toolbar_toggle.isChecked():
                self._set_workspace_expanded(True)
            self.sidebar.setUserVisible(True)
        else:
            self.sidebar.hide()

    def _toggle_workspace(self, expanded: bool) -> None:
        if not expanded:
            # 对话框期间仍处于展开状态，只有确认收起后才改变界面。
            self._toolbar_toggle.setChecked(True)
            if not self._confirm_workspace_collapse():
                return
            if self._active_tool_name:
                self._unset_active_tool(self._active_tool_name)
                self._uncheck_tool_actions()
                self._sync_tool_panel()
            self._close_comparison_views()
            self._toggle_sidebar(False)
        self._set_workspace_expanded(expanded)
        if expanded:
            self._toggle_sidebar(True)

    def _set_workspace_expanded(self, expanded: bool) -> None:
        self._toolbar_toggle.setChecked(expanded)
        text = "收起图像分割" if expanded else "打开图像分割"
        self._toolbar_toggle.setText(text)
        self._toolbar_toggle.setToolTip(text)
        self._toolbar_toggle.setStatusTip(text)
        for action in self._toolbar_actions:
            if expanded:
                self._toolbar.addAction(action)
                if action is self._comparison_action:
                    button = self._toolbar.widgetForAction(action)
                    button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            else:
                self._toolbar.removeAction(action)
        for shortcut in self._shortcuts:
            shortcut.setEnabled(expanded)

    def _confirm_workspace_collapse(self) -> bool:
        has_mask = self._layers_alive()
        if not QgsProject.instance().isDirty() and not (has_mask and self._result_save_failed):
            return self._resolve_preview()
        buttons = QMessageBox.StandardButton
        prompt = QMessageBox(self._main_window())
        prompt.setIcon(QMessageBox.Icon.Question)
        prompt.setWindowTitle("收起图像分割")
        prompt.setText("收起前是否保存 QGIS 工程与分割成果？" if has_mask else "收起前是否保存 QGIS 工程？")
        if has_mask:
            prompt.setInformativeText("当前会话会保留已完成的标注和撤销历史。")
        prompt.setStandardButtons(buttons.Save | buttons.No | buttons.Cancel)
        prompt.button(buttons.Save).setText("保存并收起")
        prompt.button(buttons.No).setText("不保存，收起")
        prompt.button(buttons.Cancel).setText("取消")
        prompt.setDefaultButton(buttons.Save)
        prompt.setEscapeButton(buttons.Cancel)
        choice = prompt.exec()
        prompt.deleteLater()
        if choice == buttons.Save:
            return self.save_project()
        return choice == buttons.No and self._resolve_preview()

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
        """连接工程持久化和图层生命周期信号。"""
        if self._project_hooks_connected:
            return
        project = QgsProject.instance()
        try:
            project.cleared.connect(self._on_project_changed)
            project.layersRemoved.connect(self._on_layers_removed)
            project.readProject.connect(self._restore_project_results)
            project.writeProject.connect(self._write_project_results)
            project.writeMapLayer.connect(self._write_result_layer)
            self._project_hooks_connected = True
        except Exception:  # pragma: no cover - 老版本接口差异
            pass

    def _write_project_results(self, document):
        """先保存正式 Mask，并从已写入的图层树排除临时预览。"""
        self._save_comparison_layout()
        if self._layers_alive():
            self._result_save_failed = not self._save_mask_and_labels()
        preview = self.preview_layer
        if preview is None or not is_alive(preview.layer):
            return
        preview_id = preview.layer.id()
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        node = root.findLayer(preview_id)
        if node is not None:
            parent = node.parent()
            index = parent.children().index(node)
            saved_node = node.clone()
            custom_order = [layer.id() for layer in root.customLayerOrder()] if root.hasCustomLayerOrder() else None

            def restore_preview():
                if self.preview_layer is not preview or not is_alive(parent):
                    return
                dirty = project.isDirty()
                project.addMapLayer(preview.layer, False)
                parent.insertChildNode(index, saved_node)
                if custom_order is not None:
                    root.setCustomLayerOrderByIds(custom_order)
                project.setDirty(dirty)

            # QGIS reads the layer registry after writeProject returns.
            # Restore on the event loop even if the project write fails.
            QTimer.singleShot(0, restore_preview)
            project.takeMapLayer(preview.layer)
        for tag, attribute in (("layer-tree-layer", "id"), ("layer", "id"), ("item", None)):
            nodes = document.elementsByTagName(tag)
            for index in range(nodes.count() - 1, -1, -1):
                element = nodes.at(index).toElement()
                if (element.attribute(attribute) if attribute else element.text()) == preview_id:
                    element.parentNode().removeChild(element)

    def _write_result_layer(self, layer, element, document):
        """QGIS 在工程信号之后逐层序列化，通过该信号指定持久数据源。"""
        if self._layers_alive() and layer is self.mask_cache.layer:
            project = QgsProject.instance()
            path = project_sidecar_paths(project)["mask"]
            if Path(path).is_file():
                source = element.firstChildElement("datasource")
                while not source.firstChild().isNull():
                    source.removeChild(source.firstChild())
                source.appendChild(document.createTextNode(project.writePath(path)))

    def _restore_project_results(self, *args):
        # readProject 发出时图层树仍在装配；下一轮事件再替换图层，避免悬空引用。
        QTimer.singleShot(0, self._finish_restore_project)

    def _finish_restore_project(self):
        """工程完成读取后从已保存的分割结果建立可编辑图层。"""
        if not self._project_hooks_connected:
            return
        project = QgsProject.instance()
        if Path(project_sidecar_paths(project)["mask"]).is_file():
            self.load_results()
        else:
            self.cleanup_duplicate_layers()
        self._restore_comparison_layout(project)

    def _on_project_changed(self) -> None:
        """工程被清空或切换时释放分割会话。"""
        self._reset_state(dispose_mask=True)
        self._close_comparison_views()
        self.base_layer = None
        self.label_store = LabelStore()
        self._active_label_id = None
        self._sidecar_ready = False

    def _on_layers_removed(self, layer_ids) -> None:
        if self._initializing:
            return
        if self.mask_cache is not None and self.mask_cache.layer_id() in layer_ids:
            self._reset_state(dispose_mask=True)
            self.notify("分割Mask已被移除，请重新选择分割底图", level=1)
        elif self.preview_layer is not None and not is_alive(self.preview_layer.layer):
            self.preview_layer.dispose()
            self.preview_layer = None

    def _layers_alive(self) -> bool:
        return self.mask_cache is not None and self.mask_cache.is_alive()

    def _reset_state(self, *, dispose_mask: bool = False) -> None:
        """丢弃所有图层引用（**不**假设对象还活着）。"""
        self._stop_autosave()
        self._result_save_failed = False
        self._clear_tool_hover()
        tool = self.active_tool()
        self._disconnect_map_tool_hook()
        if tool is not None:
            if isinstance(tool, MagicWandTool):
                tool.clear_preview()
            if is_alive(tool.canvas):
                tool.canvas.unsetMapTool(tool)
                self._restore_pan_tool(tool.canvas)
        self._editing_canvas = None
        self.magic_wand_tool = None
        self._active_tool_name = None
        self._uncheck_tool_actions()
        if self.preview_layer is not None:
            preview, self.preview_layer = self.preview_layer, None
            if is_alive(preview.layer):
                remove_layer(QgsProject.instance(), preview.layer)
            preview.dispose()
        if self.mask_cache is not None:
            cache, self.mask_cache = self.mask_cache, None
            if is_alive(cache.layer):
                stack = cache.layer.undoStack()
                if self.undo_action is not None:
                    stack.canUndoChanged.disconnect(self.undo_action.setEnabled)
                    stack.indexChanged.disconnect(self._mark_mask_edited)
                if self.redo_action is not None:
                    stack.canRedoChanged.disconnect(self.redo_action.setEnabled)
                stack.clear()
            release_commands(cache.layer_id())
            if dispose_mask:
                cache.dispose()
        if self.undo_action is not None:
            self.undo_action.setEnabled(False)
        if self.redo_action is not None:
            self.redo_action.setEnabled(False)
        # 面板留空但保留（工程清空后不应显示上一个工程的标签）
        self.group = None
        self._active_tool_name = None
        self.notify_preview_state(None)
        self._sync_tool_panel()
        if self.label_panel is not None and is_alive(self.label_panel):
            try:
                self.label_panel.set_labels([], None)
            except Exception:  # pragma: no cover
                pass

    # ------------------------------------------------------------------ 标签面板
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
        self.label_store.set_labels(labels)
        labels = self.label_store.labels()
        active = self.label_panel.active_id()
        self._active_label_id = active if active in {label.id for label in labels} else (labels[0].id if labels else None)
        if self.mask_cache is not None and self.mask_cache.is_alive():
            self.mask_cache.set_labels(labels)
        self._rebuild_shortcuts()
        self._sync_panel()
        self._refresh_label_color()
        self._persist_labels()
        self._check_deleted_label_pixels(labels)

    def change_label_value(self, old, new):
        """类别重编号是结构修改，与桌面版一致重建历史。"""
        from qgis.PyQt.QtWidgets import QMessageBox
        if new in self.label_store.used_ids() or (self.mask_cache is not None and np.any(self.mask_cache.mask == new)):
            self.notify("新值已被标签或 Mask 使用", 2)
            return False
        if QMessageBox.question(self._main_window(), "修改类别值", "修改 Mask 中的类别值并清空撤销历史？") != QMessageBox.StandardButton.Yes:
            return False
        self.label_store.rename_value(old, new)
        if self.mask_cache:
            changed = self.mask_cache.mask.copy()
            changed[changed == old] = new
            self.mask_cache.set_mask(changed)
            self.mask_cache.flush()
            self.mask_cache.layer.undoStack().clear()
            release_commands(self.mask_cache.layer)
        if self.active_label_id() == old:
            self._active_label_id = new
        if self.mask_cache:
            self.mask_cache.set_labels(self.label_store.labels())
        self._sync_panel()
        self._refresh_label_color()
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
                shortcut.setEnabled(bool(self._toolbar_toggle and self._toolbar_toggle.isChecked()))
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
        """设置活动标签并更新面板与工程状态。"""
        labels = self.label_store.labels()
        if int(label_id) not in {label.id for label in labels}:
            return False
        self._active_label_id = int(label_id)
        if self.label_panel is not None and is_alive(self.label_panel):
            self.label_panel.set_active_id(self._active_label_id)
        tool = self.active_tool()
        if isinstance(tool, MaskSelectionTool):
            tool.assign(self._active_label_id)
        self._refresh_label_color()
        self._persist_labels()
        label = self.label_store.get(self._active_label_id)
        if label is not None:
            self.notify(f"活动标签：{label.name}（{label.id}）", level=1)
        return True

    def _refresh_label_color(self) -> None:
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool) and self.preview_layer is not None:
            self.preview_layer.set_color(tool.context.active_label_color())
        elif isinstance(tool, PaintTool):
            tool.refresh_footprint()
        elif isinstance(tool, (RectangleDrawTool, PolygonDrawTool)):
            tool.refresh_preview_color()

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
        if self.mask_cache is not None and layer is self.mask_cache.layer:
            self.label_panel.hint.setText("当前是「分割Mask」，可绘制、擦除或使用魔法棒")
        elif self.preview_layer is not None and layer is self.preview_layer.layer:
            self.label_panel.hint.setText("当前是「预览Mask」，确认魔法棒选区后写入分割Mask")
        else:
            self.label_panel.hint.setText("双击单元格编辑；颜色列点击选色；快捷键为单个字符")

    # ------------------------------------------------------------------ 导入导出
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
        cache = self.mask_cache
        if not push_mask_patch(cache.layer, cache, bbox, before, after, "导入 Mask"):
            return False
        labels = self.label_store.labels()
        known = {label.id for label in labels}
        for value in np.unique(imported):
            if value and int(value) not in known:
                labels.append(LabelClass(id=int(value), name=f"类别 {value}", color=self._class_color(int(value))))
        self.label_store.set_labels(labels)
        self.mask_cache.set_labels(labels)
        self._sync_panel()
        self._persist_labels()
        self.mask_cache.flush()
        self.notify(
            f"已导入 Mask：{report['pixels']} 个非零像素，类别 {report['labels']}，"
            f"改动 {report['changed_pixels']} 像素（可 Ctrl+Z 撤销）",
            level=0,
        )
        return True

    def show_export_dialog(self) -> bool:
        from .ui.export_dialog import ExportDialog

        if not self._mask_ready():
            return False
        base = self.base_layer
        stem = Path(base.source()).stem if is_alive(base) else "mask"
        project = QgsProject.instance()
        state = self._document_state()
        labels = self.label_store.labels()
        vector_formats = export_io.VECTOR_FILTERS if self._has_georeferenced_base() else {}
        dialog = ExportDialog(
            self._main_window(), f"{stem}_mask", vector_formats,
            last_directory("export"), state.export_dialog, label_count=len(labels),
        )
        if not dialog.exec():
            return False
        settings = dialog.settings()
        if settings != state.export_dialog:
            state.export_dialog = settings
            save_state(project, state)
            project.setDirty(True)
        raster, vector, driver, tolerance, dataset = dialog.outputs()
        results = []
        if raster:
            results.append(self.export_mask(str(raster)))
            for path, label in zip(dialog.split_mask_paths(), labels):
                results.append(self.export_mask(str(path), label=label))
        if vector:
            results.append(self.export_vector(str(vector), driver, tolerance))
        if dataset:
            results.append(self.export_dataset(dataset, str(dialog.directory / f"{dialog.stem}_{dataset}"), dialog.stem))
        if any(results):
            update_section("export", {"last_directory": str(dialog.directory.absolute())})
        success = all(results)
        message = self.last_message
        if len(results) > 1:
            message = f"已完成 {sum(results)}/{len(results)} 项导出"
            self.notify(message, level=0 if success else 2)
        if hasattr(self.iface, "messageBar"):
            bar = self.iface.messageBar()
            if success:
                bar.pushSuccess("导出成功", message)
            else:
                bar.pushWarning("导出未完成", message)
        return success

    def _has_georeferenced_base(self) -> bool:
        base = self.base_layer
        return bool(
            is_alive(base) and base.crs().isValid()
            and not base.customProperty("toolbox_segmentation/virtual_reference", False)
        )

    def export_mask(self, path: str, *, label: LabelClass | None = None) -> bool:
        """导出当前 Mask 为 GeoTIFF、PNG 或 BMP。"""
        try:
            mask = self.mask_cache.mask
            labels = self.label_store.labels() if label is None else [label]
            if Path(path).suffix.lower() in (".png", ".bmp"):
                from .core.mask_io import write_palette_mask
                if label is not None:
                    mask = np.where(mask == label.id, mask, 0)
                write_palette_mask(path, mask, labels)
                self.notify(f"Mask 已导出：{path}", level=0)
                return True
            if label is not None:
                mask = (mask == label.id).astype(np.uint16)
                labels = [replace(label, id=1)]
            written = export_io.export_mask_to_tif(
                mask,
                path,
                self.mask_cache.geotransform,
                self.mask_cache.crs_wkt,
                labels=labels,
            )
        except Exception as exc:
            self.notify(f"导出 Mask 失败：{exc}", level=2)
            return False
        self.notify(f"Mask 已导出：{written}", level=0)
        return True

    def export_vector(self, path: str, driver: str, tolerance: float) -> bool:
        """将正式 Mask 按类别多边形化并保存。"""
        if not self._has_georeferenced_base():
            self.notify("底图没有地理参考，可导出 Mask 或训练数据集。", level=2)
            return False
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

    def export_dataset(self, fmt: str, directory: str, stem: str) -> bool:
        """导出 COCO / YOLO / VOC 数据集。"""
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

    # ------------------------------------------------------------------ 对照视图
    def add_comparison_view(self, *, floating=None) -> None:
        if self.iface.mapCanvas() is None:
            return
        if floating is None:
            floating = comparison_view_floating()
        else:
            update_section("comparison", {"floating": floating})
        titles = {view.windowTitle() for view in self._comparison_views.values()}
        number = 1
        while f"图像分割对照 {number}" in titles:
            number += 1
        view = self._create_comparison(f"图像分割对照 {number}", self._comparison_layer_keys())
        self.sidebar.widget().setCurrentWidget(self._comparison_panel)
        self._toggle_sidebar(True)
        if floating:
            self._float_comparison(view)
        else:
            self._embed_comparison(view)
        self._view_sync.align(self.iface.mapCanvas(), (view.canvas,))

    def _create_comparison(self, title, layers=()):
        primary = self.iface.mapCanvas()
        if not self._toolbar_toggle.isChecked():
            self._toggle_workspace(True)
        if self._view_sync is None:
            self._comparison_layout = ComparisonLayout(primary, self._main_window())
            self._view_sync = CanvasSynchronizer(primary)
            self._view_sync.add_canvas(primary)
            self._view_sync.canvasActivated.connect(self._select_comparison_canvas)
            self._view_sync.canvasActivated.connect(self._activate_canvas)
            self._view_sync.canvasHovered.connect(self._show_tool_hover)
        view = ComparisonWindow(title, primary, self._main_window(), layers)
        view.closing.connect(self._on_comparison_close)
        view.embedRequested.connect(lambda: self._embed_comparison(view))
        view.layersChanged.connect(self._refresh_comparison_panel)
        view.floating_geometry = QByteArray()
        self._comparison_views[view.canvas] = view
        self._view_sync.add_canvas(view.canvas)
        self._comparison_picker.addItem(title, view.canvas)
        self._select_comparison_canvas(view.canvas)
        return view

    def _embed_comparison(self, view):
        if view.isWindow():
            view.floating_geometry = view.saveGeometry()
        self._comparison_layout.add(view)
        view.set_embedded(True)
        self._align_placed_comparison(view)
        QgsProject.instance().setDirty(True)
        self._refresh_comparison_panel()

    def _float_comparison(self, view):
        self._comparison_layout.remove(view)
        view.setParent(self._main_window(), Qt.WindowType.Window)
        view.set_embedded(False)
        view.resize(760, 580)
        if not view.floating_geometry.isEmpty():
            view.restoreGeometry(view.floating_geometry)
        view.show()
        self._align_placed_comparison(view)
        QgsProject.instance().setDirty(True)
        self._refresh_comparison_panel()

    def _align_placed_comparison(self, view):
        canvas = view.canvas
        self._view_sync.align(self.iface.mapCanvas(), (canvas,))
        # Reparenting can queue a second resize after the window is shown.
        def align_after_layout():
            if canvas in self._comparison_views:
                self._view_sync.align(self.iface.mapCanvas(), (canvas,))

        QTimer.singleShot(0, align_after_layout)

    def _select_comparison_canvas(self, canvas):
        if canvas in self._comparison_views:
            self._comparison_picker.setCurrentIndex(self._comparison_picker.findData(canvas))

    def _selected_comparison(self):
        return self._comparison_views.get(self._comparison_picker.currentData())

    def _refresh_comparison_panel(self):
        view = self._selected_comparison()
        self._comparison_close.setEnabled(view is not None)
        self._comparison_placement.setEnabled(view is not None)
        with QSignalBlocker(self._comparison_layers):
            self._comparison_layers.clear()
            if view is None:
                return
            self._comparison_placement.setText("放回主窗口" if view.isWindow() else "浮动为独立窗口")
            for row in range(view.layer_list.count()):
                self._comparison_layers.addItem(QListWidgetItem(view.layer_list.item(row)))

    def _change_comparison_layer(self, item):
        view = self._selected_comparison()
        if view is not None:
            view.set_layer_visible(item.data(Qt.ItemDataRole.UserRole), item.checkState())

    def _toggle_selected_comparison(self):
        view = self._selected_comparison()
        if view is not None:
            if view.isWindow():
                self._embed_comparison(view)
            else:
                self._float_comparison(view)

    def _close_selected_comparison(self):
        view = self._selected_comparison()
        if view is not None:
            view.close()

    def _save_comparison_layout(self):
        project = QgsProject.instance()
        if not self._comparison_views:
            project.removeEntry("ToolboxSegmentation", "comparisonLayout")
            return
        views = list(self._comparison_views.values())
        layout = self._comparison_layout.snapshot({view: view.windowTitle() for view in views})
        entries = []
        layer_keys = self._comparison_layer_keys()
        for view in views:
            geometry = view.saveGeometry() if view.isWindow() else view.floating_geometry
            entries.append({
                "name": view.windowTitle(), "floating": view.isWindow(),
                "geometry": bytes(geometry.toHex()).decode("ascii"),
                "layers": sorted(layer_keys.get(layer_id, layer_id) for layer_id in view.visible_ids),
            })
        project.writeEntry("ToolboxSegmentation", "comparisonLayout",
                           json.dumps({"tree": layout, "views": entries}, ensure_ascii=False))

    def _comparison_layer_keys(self):
        keys = {}
        if self._layers_alive():
            keys[self.mask_cache.layer.id()] = "toolbox:mask"
        if self.preview_layer is not None and is_alive(self.preview_layer.layer):
            keys[self.preview_layer.layer.id()] = "toolbox:preview"
        return keys

    def _restore_comparison_layout(self, project):
        serialized, exists = project.readEntry("ToolboxSegmentation", "comparisonLayout")
        if not exists or self._comparison_views or self.iface.mapCanvas() is None:
            return
        try:
            state = json.loads(serialized)
        except (TypeError, ValueError):
            return
        if not isinstance(state, dict):
            return
        dirty = project.isDirty()
        primary = self.iface.mapCanvas()
        embedded = {"": primary}
        layer_ids = {key: layer_id for layer_id, key in self._comparison_layer_keys().items()}
        for entry in state.get("views", []):
            view = self._create_comparison(
                entry["name"], (layer_ids.get(key, key) for key in entry["layers"])
            )
            view.floating_geometry = QByteArray.fromHex(entry.get("geometry", "").encode("ascii"))
            if entry["floating"]:
                self._float_comparison(view)
            else:
                view.set_embedded(True)
                embedded[view.windowTitle()] = view
        if len(embedded) > 1:
            self._comparison_layout.restore(state["tree"], embedded)
        if self._view_sync is not None:
            self._view_sync.align(primary, self._comparison_views)
            self._refresh_comparison_panel()
        project.setDirty(dirty)

    def _leave_comparison_canvas(self) -> None:
        self._disconnect_map_tool_hook()
        tool = self.active_tool()
        if tool is not None:
            tool.canvas.unsetMapTool(tool)
        self._editing_canvas = None
        self.magic_wand_tool = None
        self._active_tool_name = None

    def _on_comparison_close(self, canvas) -> None:
        self._clear_tool_hover()
        if self._editing_canvas is canvas:
            name = self._active_tool_name
            self._leave_comparison_canvas()
            if name and self._layers_alive():
                self.activate_tool(name, True)
        view = self._comparison_views.pop(canvas)
        self._comparison_layout.remove(view)
        self._comparison_picker.removeItem(self._comparison_picker.findData(canvas))
        self._refresh_comparison_panel()
        QgsProject.instance().setDirty(True)
        sync = self._view_sync
        sync.remove_canvas(canvas)
        if not self._comparison_views:
            sync.remove_canvas(sync.parent())
            sync.deleteLater()
            self._view_sync = None
            self._comparison_layout = None

    def _close_comparison_views(self) -> None:
        project = QgsProject.instance()
        dirty = project.isDirty()
        if self._editing_canvas in self._comparison_views:
            self._leave_comparison_canvas()
        for view in tuple(self._comparison_views.values()):
            view.close()
        project.setDirty(dirty)

    # ------------------------------------------------------------------ 参数面板
    def _main_window(self):
        try:
            return self.iface.mainWindow()
        except Exception:  # pragma: no cover
            return None

    def _sync_tool_panel(self) -> None:
        """把插件里保存的参数灌进面板（ini 载入 / 滚轮调整 / 工具切换后调用）。"""
        if self.tool_panel is None or not is_alive(self.tool_panel):
            return
        try:
            self.tool_panel.set_wand_params(self.wand_params)
            self.wand_params = self.tool_panel.wand_params()
            self.tool_panel.set_selection_mode(self.selection_mode)
            self.tool_panel.set_brush_settings(self.brush_radius_px, self.brush_rectangle)
            self.brush_radius_px, self.brush_rectangle = self.tool_panel.brush_settings()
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
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_wand_params(params)
            params = self.tool_panel.wand_params()
        self.wand_params = params
        tool = self.active_tool()
        if isinstance(tool, MagicWandTool):
            tool.params = params
            tool.parameters_changed()
        if persist:
            save_wand_settings(params.to_dict(), self.selection_mode)
        return params

    def _preview_opacity_changed(self, transparency: int) -> None:
        if self.preview_layer is not None:
            self.preview_layer.set_opacity((100 - transparency) / 100)
        if not self.tool_panel.preview_transparency.isSliderDown():
            self._save_preview_opacity()

    def _save_preview_opacity(self) -> None:
        opacity = (100 - self.tool_panel.preview_transparency.value()) / 100
        update_section("mask", {"preview_opacity": opacity})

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
    def open_project(self) -> bool:
        """打开 QGIS 工程，由工程加载信号恢复分割成果。"""
        path, _ = QFileDialog.getOpenFileName(
            self._main_window(), "打开工程文件", last_directory("project"), "QGIS 工程 (*.qgz *.qgs)"
        )
        if not path:
            return False
        edited_layers = self.iface.editableLayers(True)
        if self._layers_alive() or QgsProject.instance().isDirty() or edited_layers:
            buttons = QMessageBox.StandardButton
            choice = QMessageBox.question(
                self._main_window(), "打开工程文件", "打开新工程前，是否保存当前工程和分割成果？",
                buttons.Save | buttons.Discard | buttons.Cancel, buttons.Save,
            )
            if choice == buttons.Save:
                if edited_layers:
                    self.iface.actionSaveAllEdits().trigger()
                    if self.iface.editableLayers(True):
                        return False
                if not self.save_project():
                    return False
            elif choice != buttons.Discard:
                return False
        if not self.iface.addProject(path):
            self.notify(f"无法打开 QGIS 工程：{path}", level=2)
            return False
        update_section("project", {"last_directory": str(Path(path).parent)})
        return True

    def save_project(self) -> bool:
        """保存工程：先写分割结果文件，再保存 QGIS 工程（真机反馈 #2）。"""
        if not self._resolve_preview():
            return False
        project = QgsProject.instance()
        first_save = not project.fileName()
        previous_sidecar_ready = self._sidecar_ready
        if first_save:
            path, _ = QFileDialog.getSaveFileName(self._main_window(), "保存 QGIS 工程", "", "QGIS (*.qgz)")
            if not path:
                return False
            project.setFileName(path if Path(path).suffix else path + ".qgz")
        has_mask = self._layers_alive()
        if has_mask and not self._save_mask_and_labels():
            if first_save:
                project.setFileName("")
            return False
        if not project.write():
            if first_save:
                project.setFileName("")
                self._sidecar_ready = previous_sidecar_ready
            self.notify(f"QGIS 工程保存失败：{project.error()}", level=2)
            return False
        if self._result_save_failed:
            return False
        self.notify("已保存分割成果和 QGIS 工程" if has_mask else "已保存 QGIS 工程", level=0)
        return True

    # ------------------------------------------------------------------ 导入外部数据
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
            self._toolbar_actions.append(action)
        self.iface.addPluginToMenu("图像分割", action)
        self.actions.append(action)
        return action

    def unload(self) -> None:
        """卸载：**必须断开所有全局信号并移除面板**。

        真机反馈的根因：不断开信号的话，重载后旧实例会变成"僵尸"——继续响应
        ``QgsProject.layersAdded`` 并各自建一套分割图层（越重载越多，
        而且新实例的清理会被它们再加回来）；不移除 Dock 则每次重载留一个面板，
        主窗口被越撑越高（用户看不到日志面板）。

        注意：这里 **不 dispose** Mask 数据集（``dispose_mask=False``）——
        ``/vsimem`` 文件一旦删掉，工程里那个 Mask 图层就变成坏图层，
        下次重载只能删掉重建（图层越积越多、像素也会丢）。保留数据源才能"接管续用"。
        """
        QApplication.instance().removeEventFilter(self)
        self._disconnect_all_signals()
        self._reset_state(dispose_mask=False)
        self._close_comparison_views()
        if self.sidebar is not None and is_alive(self.sidebar):
            self.sidebar.visibilityChanged.disconnect(self._sync_sidebar_action)
            self.sidebar.hide()
            self.iface.removeDockWidget(self.sidebar)
            self.sidebar.setParent(None)
            self.sidebar.deleteLater()
        self.sidebar = self.tool_panel = self.label_panel = None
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
        self.sidebar_action = self.undo_action = self.redo_action = None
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
            (getattr(self.iface, "initializationCompleted", None), self._collapse_on_startup),
            (getattr(project, "cleared", None), self._on_project_changed),
            (getattr(project, "readProject", None), self._restore_project_results),
            (getattr(project, "writeProject", None), self._write_project_results),
            (getattr(project, "writeMapLayer", None), self._write_result_layer),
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
        self._disconnect_map_tool_hook()
        self._project_hooks_connected = False
        self._raster_hook_connected = False
        self._current_layer_hook_connected = False

    # ------------------------------------------------------------------ 底图
    def choose_base_image(self) -> bool:
        """文件对话框选择底图并作为分割底图。"""
        path, _selected = QFileDialog.getOpenFileName(
            self._main_window(), "选择分割底图", last_base_image_path(), RASTER_FILTER
        )
        if not path:
            return False
        # 同一张影像已在工程里 → 直接复用，避免重复加载出多个底图（真机反馈）
        layer = self._find_layer_by_source(path)
        if layer is not None:
            self.notify(f"该影像已在工程中，直接复用：{layer.name()}", level=1)
        else:
            layer = self.iface.addRasterLayer(path, Path(path).stem)
        if layer is None or not layer.isValid():
            self.notify(f"无法加载栅格：{path}", level=2)
            return False
        if not self.use_base_layer(layer):
            return False
        update_section("base_image", {"last_path": path})
        return True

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
        initialized = self.initialize_layers(force=not same_base)
        if initialized and not same_base and is_alive(previous) and previous.id() != layer.id():
            self._move_layer_node(previous, QgsProject.instance().layerTreeRoot())
        return initialized

    def _prompt_save_before_switch(self) -> bool:
        """切换底图前提示保存工程（旧的分割成果将被重建）。"""
        project = QgsProject.instance()
        message = (
            "即将切换底图：当前的分割Mask会被重建（旧成果不会自动保留）。\n\n"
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
        """创建分割Mask和预览Mask。"""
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
        state = load_state(project)
        if base is None:
            base = self._saved_base_layer(project, state) or self._first_raster_layer(project)
        self.base_layer = base

        width, height, geotransform, crs_wkt, _ = self._raster_geometry(base)
        panel = state.magic_panel_settings
        if panel.get("params"):
            self.wand_params = MagicWandParams(**panel["params"])
            self.selection_mode = panel.get("selection_mode", "single")
            self.brush_radius_px, self.brush_rectangle = panel.get("brush", (10, False))
        labels = self._load_project_labels(project)
        self.label_store.set_labels(labels)

        # 已有分割图层则**接管**而不是再建一对（真机反馈：重载插件后图层越积越多）
        mask_layer = self._take_existing_layer(project, ROLE_MASK)
        if mask_layer is not None:
            try:
                if mask_layer.source().startswith("/vsimem/"):
                    self.mask_cache = MaskCache.adopt(mask_layer)
                else:
                    saved_mask, metadata = read_mask_tif(mask_layer.source())
                    height, width = saved_mask.shape
                    self.mask_cache = MaskCache(
                        width, height, metadata.get("geotransform"), metadata.get("crs_wkt"), mask=saved_mask
                    )
                    remove_layer(project, mask_layer)
            except Exception as exc:
                self.notify(f"已有的「分割Mask」不可用（{exc}），将重建", level=2)
                remove_layer(project, mask_layer)
        if self.mask_cache is None:
            self.mask_cache = MaskCache(width, height, geotransform, crs_wkt, mask=None)
        self.mask_cache.set_labels(labels)
        self.mask_cache.set_opacity(mask_opacity())
        active = state.active_label_id
        self._active_label_id = active if active in {label.id for label in labels} else (labels[0].id if labels else None)
        self._attach_mask_layers(project, base)
        self.notify(
            f"[v{PLUGIN_VERSION}] 分割图层已就绪（{width}×{height}，底图："
            f"{base.name() if base else '虚拟网格'}）；{sidecar_summary(project)}",
            level=0,
        )
        return True

    def _attach_mask_layers(self, project, base) -> None:
        """将预览放在正式 Mask 上面，并选中正式 Mask 的撤销栈。"""
        cache = self.mask_cache
        if self.undo_action is not None:
            stack = cache.layer.undoStack()
            self.undo_action.setEnabled(stack.canUndo())
            stack.canUndoChanged.connect(self.undo_action.setEnabled)
            stack.indexChanged.connect(self._mark_mask_edited)
        if self.redo_action is not None:
            stack = cache.layer.undoStack()
            self.redo_action.setEnabled(stack.canRedo())
            stack.canRedoChanged.connect(self.redo_action.setEnabled)
        self.group = ensure_group(project)
        root = project.layerTreeRoot()
        if root.children()[0] is not self.group:
            # Clone before detaching so the registry bridge still finds each layer.
            original = self.group
            self.group = original.clone()
            root.insertChildNode(0, self.group)
            original.parent().removeChildNode(original)
        self._move_layer_node(cache.layer, self.group)
        self._ensure_preview_layer()
        if is_alive(base):
            self._move_layer_node(base, self.group)
        self.iface.setActiveLayer(cache.layer)
        self._start_autosave()
        self._sync_panel()
        self._rebuild_shortcuts()
        self._sync_tool_panel()

    def _mark_mask_edited(self, _index: int) -> None:
        QgsProject.instance().setDirty(True)

    def _ensure_preview_layer(self) -> PreviewLayer:
        if self.preview_layer is None:
            project = QgsProject.instance()
            opacity = preview_opacity()
            if self.tool_panel is not None:
                opacity = (100 - self.tool_panel.preview_transparency.value()) / 100
            self.preview_layer = PreviewLayer(self.mask_cache, opacity)
            project.addMapLayer(self.preview_layer.layer, False)
            self.group.insertLayer(0, self.preview_layer.layer)
        return self.preview_layer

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

    @staticmethod
    def _move_layer_node(layer, group) -> None:
        project = QgsProject.instance()
        layer_id = layer.id()
        node = next((node for node in project.layerTreeRoot().findLayers() if node.layerId() == layer_id), None)
        if node is None:
            add_layer(project, layer, group)
        elif node.parent() is not group or group.children()[-1] is not node:
            group.addChildNode(node.clone())
            node.parent().removeChildNode(node)

    def _saved_base_layer(self, project, state):
        layer_id = state.display_state.get("base_layer_id")
        saved = project.mapLayer(layer_id) if layer_id else None
        if isinstance(saved, QgsRasterLayer) and saved.isValid():
            return saved
        source = state.display_state.get("base_source")
        return self._find_layer_by_source(source) if source else None

    def _teardown_layers(self) -> None:
        project = QgsProject.instance()
        self._initializing = True
        try:
            self._reset_state(dispose_mask=True)
            for role in (ROLE_MASK, ROLE_PREVIEW, "annotations"):
                for layer in find_layers_by_role(project, role):
                    remove_layer(project, layer)
        finally:
            self._initializing = False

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

    def cleanup_duplicate_layers(self, keep_mask=None, *, notify: bool = True) -> int:
        """保留一份正式 Mask，移除旧版标注和重复的预览图层。"""
        project = QgsProject.instance()
        masks = find_layers_by_role(project, ROLE_MASK)
        if keep_mask is None:
            keep_mask = next((layer for layer in masks if layer.isValid()), None)
        preview = self.preview_layer.layer if self.preview_layer else None
        obsolete = (
            [layer for layer in masks if layer is not keep_mask]
            + [layer for layer in find_layers_by_role(project, ROLE_PREVIEW) if layer is not preview]
            + find_layers_by_role(project, "annotations")
        )
        for layer in obsolete:
            remove_layer(project, layer)
        if obsolete and notify:
            self.notify(f"已清理 {len(obsolete)} 个多余的分割图层", level=1)
        return len(obsolete)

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

    def _load_project_labels(self, project: QgsProject) -> list[LabelClass]:
        """优先读取工程自己的标签文件。"""
        paths = project_sidecar_paths(project)
        payload = read_labels_json(paths["labels"])
        if payload is not None:
            try:
                return [LabelClass.from_dict(item) for item in payload]
            except (TypeError, ValueError):
                pass
        return self.label_store.labels()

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
        if not self._mask_ready() or not self._resolve_preview():
            return False
        if QMessageBox.question(self._main_window(), "清空 Mask", "清空全部 Mask 像素？可撤销。") != QMessageBox.StandardButton.Yes:
            return False
        cache = self.mask_cache
        return push_mask_patch(cache.layer, cache, (0,0,cache.width,cache.height), cache.mask, np.zeros_like(cache.mask), "清空 Mask")

    def restore_autosave(self):
        from .core.project_io import load_autosave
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
        if not self._resolve_preview():
            return False
        labels = state.get("labels")
        if labels is not None:
            self.label_store.set_labels([LabelClass.from_dict(value) for value in labels])
        cache.layer.undoStack().clear()
        release_commands(cache.layer)
        cache.set_mask(mask)
        cache.set_labels(self.label_store.labels())
        cache.flush()
        active = state.get("active_label_id")
        labels = self.label_store.labels()
        self._active_label_id = active if active in {label.id for label in labels} else (labels[0].id if labels else None)
        self._sync_panel()
        self._rebuild_shortcuts()
        self._persist_labels()
        self.notify("已恢复自动保存的 Mask 和标签", 0)
        return True

    def active_label_id(self) -> int:
        return int(self._active_label_id or 0)

    def eventFilter(self, watched, event) -> bool:
        event_type = event.type()
        if (
            event_type not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
            or self.undo_action is None
            or not self.undo_action.isEnabled()
            or not self._toolbar_toggle.isChecked()
            or not event.matches(QKeySequence.StandardKey.Undo)
            or not self._layers_alive()
        ):
            return False
        tool = self.active_tool()
        for canvas in (self.iface.mapCanvas(), *self._comparison_views):
            if watched is canvas or (canvas is not None and watched is canvas.viewport()):
                if canvas.currentLayer() is self.mask_cache.layer or (tool is not None and canvas.mapTool() is tool):
                    # ShortcutOverride prevents the native QGIS Undo shortcut from
                    # consuming the key before the canvas receives KeyPress.
                    event.accept()
                    if event_type == QEvent.Type.KeyPress:
                        self.undo_action.trigger()
                    return True
                break
        return False

    def _undo_mask_edit(self) -> None:
        if self._layers_alive():
            self.mask_cache.layer.undoStack().undo()

    def _redo_mask_edit(self) -> None:
        if self._layers_alive():
            self.mask_cache.layer.undoStack().redo()

    # ------------------------------------------------------------------ 成果
    def save_results(self) -> bool:
        """保存 Mask、标签表和工程状态。"""
        if not self._layers_alive():
            self.notify("请先初始化分割图层", level=2)
            return False
        if not self._resolve_preview():
            return False
        return self._save_mask_and_labels()

    def _save_mask_and_labels(self) -> bool:
        project = QgsProject.instance()
        try:
            paths = ensure_project_sidecars(project)
            self.mask_cache.save_to(paths["mask"])
            state = self._document_state()
            save_labels_json(paths["labels"], state, self.label_store.labels())
            save_state(project, state)
        except Exception as exc:  # pragma: no cover - IO 失败
            self.notify(f"保存失败：{exc}", level=2)
            return False
        self._sidecar_ready = True
        self._result_save_failed = False
        self.notify(f"分割成果已保存：{paths['dir']}", level=0)
        if not is_project_saved(project):
            self.notify("注意：当前 QGIS 工程尚未保存，成果在临时目录里；请保存工程。", level=2)
        return True

    def load_results(self) -> bool:
        """从工程分割结果文件恢复 Mask 和标签。"""
        project = QgsProject.instance()
        paths = project_sidecar_paths(project)
        mask_path = Path(paths["mask"])
        if not mask_path.is_file():
            self.notify(f"分割结果文件夹里没有可恢复的 Mask：{paths['dir']}", level=2)
            return False
        try:
            mask, metadata = read_mask_tif(mask_path)
        except Exception as exc:
            self.notify(f"读取 Mask 失败：{exc}", level=2)
            return False

        self._teardown_layers()
        state = load_state(project)
        self.label_store.set_labels(self._load_project_labels(project))
        labels = self.label_store.labels()
        height, width = mask.shape
        geotransform = tuple(metadata.get("geotransform") or pixel_geotransform(height))
        self.mask_cache = MaskCache(width, height, geotransform, metadata.get("crs_wkt"), mask=mask)
        self.mask_cache.set_labels(labels)
        self.mask_cache.set_opacity(mask_opacity())
        active = state.active_label_id
        self._active_label_id = active if active in {label.id for label in labels} else (labels[0].id if labels else None)
        if not is_alive(self.base_layer):
            self.base_layer = self._saved_base_layer(project, state) or self._first_raster_layer(project)
        self._sidecar_ready = True
        self._attach_mask_layers(project, self.base_layer)
        self.notify(f"已恢复分割Mask（{width}×{height}）：{paths['dir']}", level=0)
        return True

    def _document_state(self) -> DocumentState:
        state = load_state(QgsProject.instance())
        state.active_label_id = self._active_label_id
        state.magic_panel_settings = {"params": self.wand_params.to_dict(), "selection_mode": self.selection_mode,
            "brush": [self.brush_radius_px, self.brush_rectangle]}
        if is_alive(self.base_layer):
            state.display_state["base_source"] = self.base_layer.source()
            state.display_state["base_layer_id"] = self.base_layer.id()
        else:
            state.display_state.pop("base_source", None)
            state.display_state.pop("base_layer_id", None)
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
        if not self._resolve_preview():
            return
        if self._toolbar_toggle is not None and not self._toolbar_toggle.isChecked():
            self._toggle_workspace(True)
        self.iface.setActiveLayer(self.mask_cache.layer)
        context = ToolContext(self, canvas)
        if tool_name == "select":
            tool = MaskSelectionTool(canvas, context)
        elif tool_name == "magic_wand":
            tool = MagicWandTool(canvas, context)
        elif tool_name in ("brush", "eraser"):
            tool = PaintTool(canvas, context, erase=(tool_name == "eraser"))
        elif tool_name == "rectangle":
            tool = RectangleDrawTool(canvas, context)
        elif tool_name == "polygon":
            tool = PolygonDrawTool(canvas, context)
        elif tool_name == "pixel_info":
            tool = PixelInfoTool(canvas, context)
        else:  # pragma: no cover - 防御
            return
        self._clear_tool_hover()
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
            "pixel_info": "像素信息：单击地图查询原值、渲染 RGB 和 Mask 类别",
        }
        self.notify(hints.get(tool_name, tool_name), level=1)

    def active_tool(self):
        """返回当前激活的插件工具对象（没有则 None）。"""
        tool = self.magic_wand_tool
        if tool is None or not is_alive(tool):
            return None
        return tool

    def _activate_canvas(self, canvas):
        if canvas is self._map_canvas():
            return
        if not self._resolve_preview():
            return
        self._clear_tool_hover()
        name = self._active_tool_name
        old = self.active_tool()
        if old is not None:
            self._disconnect_map_tool_hook()
            old.canvas.unsetMapTool(old)
            self._restore_pan_tool(old.canvas)
            self.magic_wand_tool = None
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
        self._clear_tool_hover()
        canvas = self._map_canvas()
        tool = self.magic_wand_tool
        self.magic_wand_tool = None
        self._active_tool_name = None
        if canvas is not None and tool is not None:
            try:
                self._disconnect_map_tool_hook()
                canvas.unsetMapTool(tool)
                self._restore_pan_tool(canvas)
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
        if canvas is self._map_tool_hook_canvas:
            return
        self._disconnect_map_tool_hook()
        canvas.mapToolSet.connect(self._on_map_tool_changed)
        self._map_tool_hook_canvas = canvas

    def _disconnect_map_tool_hook(self) -> None:
        canvas = self._map_tool_hook_canvas
        self._map_tool_hook_canvas = None
        if is_alive(canvas):
            canvas.mapToolSet.disconnect(self._on_map_tool_changed)

    def _restore_pan_tool(self, canvas) -> None:
        view = self._comparison_views.get(canvas)
        if view is not None:
            canvas.setMapTool(view.pan_tool)
        elif canvas is self.iface.mapCanvas():
            self.iface.actionPan().trigger()

    def _on_map_tool_changed(self, new_tool, _old_tool) -> None:
        if new_tool is self.magic_wand_tool:
            return
        self._clear_tool_hover()
        self.magic_wand_tool = None
        self._active_tool_name = None
        self._uncheck_tool_actions()
        if self.tool_panel is not None and is_alive(self.tool_panel):
            self.tool_panel.set_active_tool(None)

    def _show_tool_hover(self, canvas, position) -> None:
        tool = self.active_tool()
        if position is None:
            if canvas is self._hover_canvas:
                self._clear_tool_hover()
            elif isinstance(tool, PaintTool) and canvas is tool.canvas and self._hover_canvas is None:
                tool.clear_footprint()
            return
        if tool is None or canvas is tool.canvas:
            self._clear_tool_hover()
            return
        if canvas is not self._hover_canvas:
            self._clear_tool_hover()
            self._hover_canvas = canvas
            canvas.viewport().setCursor(tool.canvas.cursor())
        if isinstance(tool, PaintTool):
            point = canvas.getCoordinateTransform().toMapCoordinatesF(position.x(), position.y())
            tool.queue_footprint(point, canvas=canvas)

    def _clear_tool_hover(self) -> None:
        canvas = self._hover_canvas
        if canvas is None:
            return
        self._hover_canvas = None
        if is_alive(canvas):
            canvas.viewport().unsetCursor()
        tool = self.active_tool()
        if isinstance(tool, PaintTool):
            tool.clear_footprint()

    # ------------------------------------------------------------------ 笔刷设置
    def set_brush_radius(self, radius: int) -> int:
        """设置笔刷半径（图像像素）：写回设置文件、同步面板与当前激活的工具。"""
        self.brush_radius_px = int(max(1, min(400, int(radius))))
        if self.tool_panel is not None and is_alive(self.tool_panel):
            radius_input = self.tool_panel.brush_radius
            self.brush_radius_px = max(radius_input.minimum(), min(radius_input.maximum(), self.brush_radius_px))
        save_brush_settings(self.brush_radius_px, self.brush_rectangle)
        self._sync_brush_ui()
        return self.brush_radius_px

    def set_brush_rectangle(self, rectangle: bool) -> bool:
        """切换圆形/矩形足迹：写回设置文件、同步面板与当前激活的工具。"""
        self.brush_rectangle = bool(rectangle)
        save_brush_settings(self.brush_radius_px, self.brush_rectangle)
        self._sync_brush_ui()
        return self.brush_rectangle

    def _sync_brush_ui(self) -> None:
        """把笔刷和橡皮擦参数同步到侧栏和当前工具。"""
        self._sync_tool_panel()
        self._apply_brush_to_tool()

    def _apply_brush_to_tool(self) -> None:
        """更新当前绘制工具的共用参数并重画足迹。"""
        tool = self.active_tool()
        if not isinstance(tool, PaintTool):
            return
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
