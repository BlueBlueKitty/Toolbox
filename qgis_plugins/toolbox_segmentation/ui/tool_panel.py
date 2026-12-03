"""工具参数页：魔法棒参数、选区预览、笔刷和橡皮擦设置。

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
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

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


class ToolPanel(QScrollArea):
    """魔法棒 / 笔刷 / 橡皮擦 的参数面板。"""

    wandParamsChanged = pyqtSignal()
    brushParamsChanged = pyqtSignal()
    selectionModeChanged = pyqtSignal(str)
    confirmRequested = pyqtSignal()
    cancelRequested = pyqtSignal()
    previewOpacityChanged = pyqtSignal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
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
        selection_row = QHBoxLayout()
        self.selection_mode = self._button_group(
            selection_row, ("单次选区", "合并选取"), ("single_selection", "merge_selection")
        )
        wand_form.addRow("预览方式", selection_row)
        self.wand_mode = QComboBox(self.wand_group)
        for text, _value in MODE_LABELS:
            self.wand_mode.addItem(text)
        self.wand_connectivity = QComboBox(self.wand_group)
        self.wand_connectivity.addItems(["8 连通", "4 连通"])
        self.wand_tolerance = QSpinBox(self.wand_group)
        self.wand_tolerance.setRange(0, 255)
        self.wand_tolerance.setToolTip("颜色容差：0 = 完全相同；越大选取范围越大（Ctrl+滚轮可调）")
        self.wand_min_area = QSpinBox(self.wand_group)
        self.wand_min_area.setRange(0, 1_000_000)
        self.wand_min_area.setSingleStep(10)
        self.wand_min_area.setAccessibleName("最小面积")
        self.wand_min_area.setToolTip("最小面积（px）：小于该像素数的选区被忽略（0 = 不过滤）")
        self.wand_min_area.setSuffix(" px")
        self.wand_fill_none = QRadioButton("不填补")
        self.wand_fill_small = QRadioButton("填补小孔洞")
        self.wand_fill_all = QRadioButton("填补全部孔洞")
        self.fill_mode = QButtonGroup(self)
        for button in (self.wand_fill_none, self.wand_fill_small, self.wand_fill_all):
            self.fill_mode.addButton(button)
        self.wand_fill_none.setChecked(True)
        comparisons = QHBoxLayout()
        for name, widget in (("比较模式", self.wand_mode), ("连通性", self.wand_connectivity)):
            comparisons.addWidget(QLabel(name))
            comparisons.addWidget(widget, 1)
        self.wand_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.wand_mode.setMinimumContentsLength(5)
        wand_form.addRow(comparisons)
        tolerance_row = QHBoxLayout()
        self.wand_tolerance_slider = self._slider(tolerance_row, self.wand_tolerance)
        wand_form.addRow("容差", tolerance_row)
        holes = QHBoxLayout()
        holes.addWidget(self.wand_fill_small)
        holes.addWidget(self.wand_min_area)
        holes.addWidget(self.wand_fill_all)
        wand_form.addRow(holes)
        wand_form.addRow(self.wand_fill_none)
        layout.addWidget(self.wand_group)

        # ---------------------------------------------------------- 预览确认
        self.preview_group = QGroupBox("预览", container)
        preview_layout = QVBoxLayout(self.preview_group)
        opacity_row = QHBoxLayout()
        opacity_row.addWidget(QLabel("预览透明度"))
        self.preview_transparency = QSlider(Qt.Orientation.Horizontal, self.preview_group)
        self.preview_transparency.setRange(0, 100)
        self.preview_transparency.setAccessibleName("预览透明度百分比")
        opacity_row.addWidget(self.preview_transparency, 1)
        opacity_value = QLabel("0%")
        opacity_row.addWidget(opacity_value)
        self.preview_transparency.valueChanged.connect(lambda value: opacity_value.setText(f"{value}%"))
        self.preview_transparency.valueChanged.connect(self.previewOpacityChanged.emit)
        preview_layout.addLayout(opacity_row)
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
        self.brush_group = QGroupBox("笔刷 / 橡皮擦", container)
        brush_form = QFormLayout(self.brush_group)
        brush_row = QHBoxLayout()
        brush_form.addRow(brush_row)
        brush_row.addWidget(QLabel("足迹"))
        self.brush_shape = self._button_group(brush_row, ("圆形", "矩形"))
        self.brush_radius = QSpinBox(self.brush_group)
        self.brush_radius.setRange(1, 400)
        self.brush_radius.setSuffix(" px")
        brush_row.addWidget(QLabel("半径"))
        self.brush_radius_slider = self._slider(brush_row, self.brush_radius)
        layout.addWidget(self.brush_group)

        layout.addStretch(1)
        container.setMinimumWidth(230)
        # 放进滚动区：面板再高也不会把主窗口撑大（真机反馈：QGIS 窗口被撑得很高）
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setWidget(container)

        # ---------------------------------------------------------- 信号
        self.wand_mode.currentIndexChanged.connect(self._emit_wand)
        self.wand_connectivity.currentIndexChanged.connect(self._emit_wand)
        self.wand_tolerance.valueChanged.connect(self._emit_wand)
        self.wand_min_area.valueChanged.connect(self._emit_wand)
        self.fill_mode.idClicked.connect(self._emit_wand)
        self.selection_mode.idClicked.connect(self._emit_selection_mode)
        self.confirm_button.clicked.connect(self.confirmRequested.emit)
        self.cancel_button.clicked.connect(self.cancelRequested.emit)
        self.brush_radius.valueChanged.connect(self._emit_brush)
        self.brush_shape.idClicked.connect(self._emit_brush)
        self.set_preview_state(None)
        from ..settings import load_settings
        config = load_settings()
        for name, widget, slider in (
            ("tolerance", self.wand_tolerance, self.wand_tolerance_slider),
            ("brush", self.brush_radius, self.brush_radius_slider),
        ):
            section = "range_" + name
            lo, hi = widget.minimum(), widget.maximum()
            if config.has_section(section):
                widget.setRange(max(lo, config.getint(section, "minimum", fallback=lo)), min(hi, config.getint(section, "maximum", fallback=hi)))
                widget.setSingleStep(config.getint(section, "step", fallback=1))
            slider.setRange(widget.minimum(), widget.maximum())
            slider.setSingleStep(widget.singleStep())
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            widget.customContextMenuRequested.connect(lambda _pos, w=widget, s=slider, n=name, low=lo, high=hi: self._configure_range(w, s, n, low, high))

    def _button_group(self, row, choices, icons=()):
        group = QButtonGroup(self)
        for index, text in enumerate(choices):
            button = QPushButton(text)
            if icons:
                button.setIcon(icon(icons[index]))
            button.setCheckable(True)
            group.addButton(button, index)
            row.addWidget(button)
        group.button(0).setChecked(True)
        return group

    @staticmethod
    def _slider(row, spin):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(spin.minimum(), spin.maximum())
        slider.setValue(spin.value())
        slider.valueChanged.connect(spin.setValue)
        spin.valueChanged.connect(slider.setValue)
        row.addWidget(slider, 1)
        row.addWidget(spin)
        return slider

    def _configure_range(self, widget, slider, name, lower, upper):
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
        slider.setRange(lo, hi)
        slider.setSingleStep(step)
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
            if params.fill_all_holes:
                self.wand_fill_all.setChecked(True)
            elif params.fill_small_holes:
                self.wand_fill_small.setChecked(True)
            else:
                self.wand_fill_none.setChecked(True)
        finally:
            self._updating = False

    def selection_mode_value(self) -> str:
        return SELECTION_SINGLE if self.selection_mode.checkedId() == 0 else SELECTION_MERGE

    def set_selection_mode(self, mode: str) -> None:
        self._updating = True
        try:
            self.selection_mode.button(0 if mode == SELECTION_SINGLE else 1).setChecked(True)
        finally:
            self._updating = False

    # ------------------------------------------------------------------ 笔刷/橡皮擦
    def brush_settings(self) -> tuple[int, bool]:
        return int(self.brush_radius.value()), self.brush_shape.checkedId() == 1

    def set_brush_settings(self, radius: int, rectangle: bool) -> None:
        self._updating = True
        try:
            self.brush_radius.setValue(int(radius))
            self.brush_shape.button(int(rectangle)).setChecked(True)
        finally:
            self._updating = False

    # ------------------------------------------------------------------ 状态
    def set_preview_state(self, pixels: int | None) -> None:
        """根据魔法棒是否有待写入的像素启用操作按钮。"""
        has_preview = pixels is not None and pixels > 0
        self.confirm_button.setEnabled(has_preview)
        self.cancel_button.setEnabled(has_preview)

    def set_active_tool(self, tool_name: str | None) -> None:
        color = {"brush": "#15803d", "eraser": "#b91c1c"}.get(tool_name)
        self.brush_group.setStyleSheet(
            f"QGroupBox {{ border: 2px solid {color}; border-radius: 4px; margin-top: 6px; }}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; color: {color}; }}"
            if color else ""
        )

    # ------------------------------------------------------------------ 内部
    def _emit_wand(self, *_args) -> None:
        if not self._updating:
            self.wandParamsChanged.emit()

    def _emit_brush(self, *_args) -> None:
        if not self._updating:
            self.brushParamsChanged.emit()

    def _emit_selection_mode(self, *_args) -> None:
        if not self._updating:
            self.selectionModeChanged.emit(self.selection_mode_value())
