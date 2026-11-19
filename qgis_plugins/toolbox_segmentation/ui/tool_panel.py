"""工具参数面板（Dock）：魔法棒参数 + 单次/合并选区 + 确认预览 + 笔刷/橡皮擦参数。

与桌面版对齐的交互：

* 魔法棒点击后**只生成预览**，必须按「确认预览」才写进 Mask（可撤销的一条补丁）；
* **单次选区**：每次点击替换上一次预览；**合并选取**：多次点击累加进同一个预览；
* 面板上直接改参数（容差/连通/比较模式/最小面积/填孔、笔刷与橡皮擦的半径与形状）；
* ``Ctrl+滚轮`` 在地图上调整"当前工具"的参数，面板数值同步跟着变。

面板只负责界面与信号，实际动作由 ``plugin.py`` 落到工具与 Mask 上（避免状态分散）。
"""

from __future__ import annotations

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from qgis.gui import QgsDockWidget

from ..core.models import MagicWandParams
from ..icons import icon

MODE_LABELS: list[tuple[str, str]] = [
    ("RGBA / RGB（全部通道）", "rgba"),
    ("RGB（忽略 Alpha）", "rgb"),
    ("仅 R 通道", "r"),
    ("仅 G 通道", "g"),
    ("仅 B 通道", "b"),
    ("仅 H 色相", "h"),
    ("仅 S 饱和度", "s"),
    ("仅 V 明度", "v"),
]
SELECTION_SINGLE = "single"
SELECTION_MERGE = "merge"


class ToolPanel(QgsDockWidget):
    """魔法棒 / 笔刷 / 橡皮擦 的参数面板。"""

    wandParamsChanged = pyqtSignal()
    brushParamsChanged = pyqtSignal()
    eraserParamsChanged = pyqtSignal()
    selectionModeChanged = pyqtSignal(str)
    confirmRequested = pyqtSignal()
    cancelRequested = pyqtSignal()
    previewDisplayChanged = pyqtSignal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__("图像分割 · 工具参数", parent)
        self.setObjectName("ToolboxSegmentationToolPanel")
        self._updating = False

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # ---------------------------------------------------------- 魔法棒
        self.wand_group = QGroupBox("魔法棒", container)
        wand_form = QFormLayout(self.wand_group)
        wand_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.wand_mode = QComboBox(self.wand_group)
        for text, _value in MODE_LABELS:
            self.wand_mode.addItem(text)
        self.wand_connectivity = QComboBox(self.wand_group)
        self.wand_connectivity.addItems(["8 连通（默认）", "4 连通"])
        self.wand_tolerance = QSpinBox(self.wand_group)
        self.wand_tolerance.setRange(0, 255)
        self.wand_tolerance.setToolTip("颜色容差：0 = 完全相同；越大选取范围越大（Ctrl+滚轮可调）")
        self.wand_min_area = QSpinBox(self.wand_group)
        self.wand_min_area.setRange(0, 1_000_000)
        self.wand_min_area.setSingleStep(10)
        self.wand_min_area.setToolTip("小于该像素数的选区被忽略（0 = 不过滤）")
        self.wand_fill_small = QCheckBox("填补小孔洞", self.wand_group)
        self.wand_fill_all = QCheckBox("填补全部孔洞", self.wand_group)
        wand_form.addRow("比较模式", self.wand_mode)
        wand_form.addRow("连通性", self.wand_connectivity)
        wand_form.addRow("容差", self.wand_tolerance)
        wand_form.addRow("最小面积", self.wand_min_area)
        wand_form.addRow("", self.wand_fill_small)
        wand_form.addRow("", self.wand_fill_all)

        self.selection_mode = QComboBox(self.wand_group)
        self.selection_mode.addItem(icon("single_selection"), "单次选区")
        self.selection_mode.addItem(icon("merge_selection"), "合并选取")
        self.selection_mode.setToolTip("单次选区：新点击替换当前预览；合并选取：多次点击累加预览")
        wand_form.addRow("预览方式", self.selection_mode)
        layout.addWidget(self.wand_group)

        # ---------------------------------------------------------- 预览确认
        self.preview_group = QGroupBox("预览", container)
        preview_layout = QVBoxLayout(self.preview_group)
        self.preview_label = QLabel("预览：无")
        self.preview_label.setWordWrap(True)
        preview_layout.addWidget(self.preview_label)
        self.only_new = QCheckBox("仅显示新增区域", self.preview_group)
        self.only_new.setChecked(True)
        self.only_new.toggled.connect(self.previewDisplayChanged.emit)
        preview_layout.addWidget(self.only_new)
        confirm_row = QHBoxLayout()
        self.confirm_button = QPushButton(icon("confirm"), "确认预览", self.preview_group)
        self.confirm_button.setToolTip("确认魔法棒预览，并将当前标签写入 Mask（回车，可撤销）")
        self.cancel_button = QPushButton(icon("cancel"), "取消预览", self.preview_group)
        self.cancel_button.setToolTip("取消魔法棒预览（Esc）")
        confirm_row.addWidget(self.confirm_button)
        confirm_row.addWidget(self.cancel_button)
        preview_layout.addLayout(confirm_row)
        layout.addWidget(self.preview_group)

        # ---------------------------------------------------------- 笔刷 / 橡皮擦
        self.brush_group = QGroupBox("笔刷", container)
        brush_form = QFormLayout(self.brush_group)
        self.brush_radius = QSpinBox(self.brush_group)
        self.brush_radius.setRange(1, 400)
        self.brush_radius.setSuffix(" px")
        self.brush_shape = QComboBox(self.brush_group)
        self.brush_shape.addItems(["圆形足迹", "矩形足迹"])
        brush_form.addRow("半径", self.brush_radius)
        brush_form.addRow("足迹", self.brush_shape)
        layout.addWidget(self.brush_group)

        self.eraser_group = QGroupBox("橡皮擦", container)
        eraser_form = QFormLayout(self.eraser_group)
        self.eraser_radius = QSpinBox(self.eraser_group)
        self.eraser_radius.setRange(1, 400)
        self.eraser_radius.setSuffix(" px")
        self.eraser_shape = QComboBox(self.eraser_group)
        self.eraser_shape.addItems(["圆形足迹", "矩形足迹"])
        eraser_form.addRow("半径", self.eraser_radius)
        eraser_form.addRow("足迹", self.eraser_shape)
        layout.addWidget(self.eraser_group)

        self.hint = QLabel(
            "Ctrl+滚轮：调当前工具的参数（魔法棒 = 容差，笔刷/橡皮擦 = 半径）；"
            "Ctrl+Shift+滚轮 每次 ±5"
        )
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        layout.addStretch(1)
        container.setMinimumWidth(230)
        # 放进滚动区：面板再高也不会把主窗口撑大（真机反馈：QGIS 窗口被撑得很高）
        from qgis.PyQt.QtWidgets import QScrollArea

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(container)
        self.setWidget(scroll)

        # ---------------------------------------------------------- 信号
        self.wand_mode.currentIndexChanged.connect(self._emit_wand)
        self.wand_connectivity.currentIndexChanged.connect(self._emit_wand)
        self.wand_tolerance.valueChanged.connect(self._emit_wand)
        self.wand_min_area.valueChanged.connect(self._emit_wand)
        self.wand_fill_small.toggled.connect(self._emit_wand)
        self.wand_fill_all.toggled.connect(self._emit_wand)
        self.selection_mode.currentIndexChanged.connect(self._emit_selection_mode)
        self.confirm_button.clicked.connect(self.confirmRequested.emit)
        self.cancel_button.clicked.connect(self.cancelRequested.emit)
        self.brush_radius.valueChanged.connect(self._emit_brush)
        self.brush_shape.currentIndexChanged.connect(self._emit_brush)
        self.eraser_radius.valueChanged.connect(self._emit_eraser)
        self.eraser_shape.currentIndexChanged.connect(self._emit_eraser)
        self.set_preview_state(None)
        from ..settings import load_settings
        config = load_settings()
        for name, widget in (("tolerance", self.wand_tolerance), ("brush", self.brush_radius), ("eraser", self.eraser_radius)):
            section = "range_" + name
            lo, hi = widget.minimum(), widget.maximum()
            if config.has_section(section):
                widget.setRange(max(lo, config.getint(section, "minimum", fallback=lo)), min(hi, config.getint(section, "maximum", fallback=hi)))
                widget.setSingleStep(config.getint(section, "step", fallback=1))
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            widget.customContextMenuRequested.connect(lambda _pos, w=widget, n=name, low=lo, high=hi: self._configure_range(w, n, low, high))

    def _configure_range(self, widget, name, lower, upper):
        """右键配置范围/默认值/步长，独立持久化。"""
        from qgis.PyQt.QtWidgets import QInputDialog
        from ..settings import update_section
        text, ok = QInputDialog.getText(self, "范围设置", "最小值,最大值,默认值,步长", text=f"{widget.minimum()},{widget.maximum()},{widget.value()},{widget.singleStep()}")
        if not ok:
            return
        try:
            lo, hi, default, step = [int(v.strip()) for v in text.split(",")]
            if not (lower <= lo <= default <= hi <= upper and step > 0):
                raise ValueError()
        except ValueError:
            from qgis.PyQt.QtWidgets import QMessageBox
            QMessageBox.warning(self, "无效范围", f"请输入 {lower}–{upper} 内的范围和默认值，步长须大于 0")
            return
        widget.setRange(lo, hi)
        widget.setSingleStep(step)
        widget.setValue(default)
        update_section("range_" + name, {"minimum": lo, "maximum": hi, "default": default, "step": step})

    # ------------------------------------------------------------------ 魔法棒
    def wand_params(self) -> MagicWandParams:
        return MagicWandParams(
            tolerance=int(self.wand_tolerance.value()),
            connectivity=8 if self.wand_connectivity.currentIndex() == 0 else 4,
            min_area=int(self.wand_min_area.value()),
            similarity_mode=MODE_LABELS[self.wand_mode.currentIndex()][1],
            fill_small_holes=bool(self.wand_fill_small.isChecked()),
            fill_all_holes=bool(self.wand_fill_all.isChecked()),
        )

    def set_wand_params(self, params: MagicWandParams) -> None:
        self._updating = True
        try:
            mode = str(params.similarity_mode or "rgba").lower()
            index = next(
                (i for i, (_text, value) in enumerate(MODE_LABELS) if value == mode), 0
            )
            self.wand_mode.setCurrentIndex(index)
            self.wand_connectivity.setCurrentIndex(0 if int(params.connectivity) == 8 else 1)
            self.wand_tolerance.setValue(int(params.tolerance))
            self.wand_min_area.setValue(int(params.min_area))
            self.wand_fill_small.setChecked(bool(params.fill_small_holes))
            self.wand_fill_all.setChecked(bool(params.fill_all_holes))
        finally:
            self._updating = False

    def selection_mode_value(self) -> str:
        return SELECTION_SINGLE if self.selection_mode.currentIndex() == 0 else SELECTION_MERGE

    def set_selection_mode(self, mode: str) -> None:
        self._updating = True
        try:
            self.selection_mode.setCurrentIndex(0 if mode == SELECTION_SINGLE else 1)
        finally:
            self._updating = False

    # ------------------------------------------------------------------ 笔刷/橡皮擦
    def brush_settings(self) -> tuple[int, bool]:
        return int(self.brush_radius.value()), self.brush_shape.currentIndex() == 1

    def eraser_settings(self) -> tuple[int, bool]:
        return int(self.eraser_radius.value()), self.eraser_shape.currentIndex() == 1

    def set_brush_settings(self, radius: int, rectangle: bool) -> None:
        self._updating = True
        try:
            self.brush_radius.setValue(int(radius))
            self.brush_shape.setCurrentIndex(1 if rectangle else 0)
        finally:
            self._updating = False

    def set_eraser_settings(self, radius: int, rectangle: bool) -> None:
        self._updating = True
        try:
            self.eraser_radius.setValue(int(radius))
            self.eraser_shape.setCurrentIndex(1 if rectangle else 0)
        finally:
            self._updating = False

    # ------------------------------------------------------------------ 状态
    def set_preview_state(self, pixels: int | None) -> None:
        """更新预览状态文字与按钮可用性（``None`` = 当前没有预览）。"""
        has_preview = pixels is not None and int(pixels) > 0
        if has_preview:
            self.preview_label.setText(f"预览：<b>{int(pixels)}</b> 像素待确认")
        else:
            self.preview_label.setText("预览：无（用魔法棒在地图上点击取种子）")
        self.confirm_button.setEnabled(has_preview)
        self.cancel_button.setEnabled(has_preview)

    def set_active_tool(self, tool_name: str | None) -> None:
        """高亮当前工具对应的参数组（Ctrl+滚轮改的就是这一组）。"""
        styles = {
            "magic_wand": (self.wand_group, "#1d4ed8"),
            "brush": (self.brush_group, "#15803d"),
            "eraser": (self.eraser_group, "#b91c1c"),
        }
        for name, (group, color) in styles.items():
            active = name == tool_name
            group.setStyleSheet(
                f"QGroupBox {{ border: 2px solid {color}; border-radius: 4px; margin-top: 6px; }}"
                f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; color: {color}; }}"
                if active
                else "QGroupBox { margin-top: 6px; }"
            )

    # ------------------------------------------------------------------ 内部
    def _emit_wand(self, *_args) -> None:
        if not self._updating:
            self.wandParamsChanged.emit()

    def _emit_brush(self, *_args) -> None:
        if not self._updating:
            self.brushParamsChanged.emit()

    def _emit_eraser(self, *_args) -> None:
        if not self._updating:
            self.eraserParamsChanged.emit()

    def _emit_selection_mode(self, *_args) -> None:
        if not self._updating:
            self.selectionModeChanged.emit(self.selection_mode_value())
