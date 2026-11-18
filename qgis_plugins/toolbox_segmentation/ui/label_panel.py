"""标签面板（Dock）：标签类别的增删改、配色、快捷键与活动标签。

设计取舍：

* 用 ``QTableWidget`` 而不是 ``QAbstractTableModel``：行数是个位数~几十，简单直接更可靠；
* 面板**不直接改** Mask/图层，只发信号（``labelsChanged`` / ``activeLabelChanged``），
  由 ``plugin.py`` 统一刷新调色板、分类渲染、值映射与持久化——避免多处状态不同步；
* 快捷键只接受**单个字符**（数字/字母），空值表示不设快捷键（桌面版默认 ``1``-``9``）。
"""

from __future__ import annotations

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.gui import QgsDockWidget

from ..core.models import LabelClass

COLUMNS = ("值", "名称", "颜色", "快捷键", "可见")
COLUMN_ID, COLUMN_NAME, COLUMN_COLOR, COLUMN_SHORTCUT, COLUMN_VISIBLE = range(5)
UNKNOWN_COLOR = "#94a3b8"


def normalize_shortcut(text: str) -> str:
    """快捷键规范化：只保留单个字母/数字，其它一律清空。"""
    candidate = "".join(str(text or "").split())
    if len(candidate) != 1:
        return ""
    return candidate.upper() if candidate.isalpha() else candidate


class LabelPanel(QgsDockWidget):
    """标签管理面板。"""

    labelsChanged = pyqtSignal()
    valueChangeRequested = pyqtSignal(int, int)
    activeLabelChanged = pyqtSignal(int)
    brushRadiusChanged = pyqtSignal(int)
    brushFootprintChanged = pyqtSignal(bool)  # True = 矩形足迹

    def __init__(self, parent=None) -> None:
        super().__init__("图像分割 · 标签", parent)
        self.setObjectName("ToolboxSegmentationLabelPanel")
        self._active_id = 0
        self._rebuilding = False

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        self.hint = QLabel("双击单元格编辑；颜色列点击选色；快捷键为单个字符")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        # ---- 笔刷 / 橡皮擦 工具选项（Phase 7：以前只能靠 [ ] 键，太隐蔽）----
        tools_title = QLabel("<b>笔刷 / 橡皮擦</b>")
        layout.addWidget(tools_title)
        tools_row = QHBoxLayout()
        tools_row.addWidget(QLabel("半径"))
        self.radius_spin = QSpinBox(container)
        self.radius_spin.setRange(1, 400)
        self.radius_spin.setSingleStep(1)
        self.radius_spin.setSuffix(" px")
        self.radius_spin.setToolTip(
            "笔刷/橡皮擦足迹半径（图像像素，1-400）。\n"
            "工具激活时也可用 [ 与 ] 键快速增减。"
        )
        tools_row.addWidget(self.radius_spin)
        self.footprint_combo = QComboBox(container)
        self.footprint_combo.addItems(["圆形足迹", "矩形足迹"])
        self.footprint_combo.setToolTip("足迹形状：圆形（默认）或矩形（桌面版的「矩形样式」）")
        tools_row.addWidget(self.footprint_combo)
        tools_row.addStretch(1)
        layout.addLayout(tools_row)
        tools_hint = QLabel("激活笔刷/橡皮擦后拖动即可；Esc 取消本笔，[ / ] 调半径")
        tools_hint.setWordWrap(True)
        layout.addWidget(tools_hint)

        self.radius_spin.valueChanged.connect(self._on_radius_changed)
        self.footprint_combo.currentIndexChanged.connect(self._on_footprint_changed)

        self.table = QTableWidget(0, len(COLUMNS), container)
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COLUMN_NAME, QHeaderView.ResizeMode.Stretch)
        for column in (COLUMN_ID, COLUMN_COLOR, COLUMN_SHORTCUT, COLUMN_VISIBLE):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        layout.addWidget(self.table, 1)

        buttons = QHBoxLayout()
        self.add_button = QPushButton("新增类别", container)
        self.add_button.clicked.connect(self._on_add)
        self.value_button = QPushButton("修改类别值", container)
        self.value_button.clicked.connect(self._change_value)
        buttons.addWidget(self.value_button)
        self.remove_button = QPushButton("删除选中", container)
        self.remove_button.clicked.connect(self._on_remove)
        self.activate_button = QPushButton("设为活动", container)
        self.activate_button.clicked.connect(self._on_activate)
        for button in (self.add_button, self.remove_button, self.activate_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.setWidget(container)
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )

    # ------------------------------------------------------------------ 工具选项
    def set_brush_settings(self, radius_px: int, rectangle: bool) -> None:
        """外部（ini 载入 / [ ] 快捷键 / 工具切换）同步到控件，不反向发信号。"""
        self._rebuilding = True
        try:
            self.radius_spin.setValue(int(radius_px))
            self.footprint_combo.setCurrentIndex(1 if rectangle else 0)
        finally:
            self._rebuilding = False

    def brush_settings(self) -> tuple[int, bool]:
        return int(self.radius_spin.value()), self.footprint_combo.currentIndex() == 1

    def _on_radius_changed(self, value: int) -> None:
        if self._rebuilding:
            return
        self.brushRadiusChanged.emit(int(value))

    def _on_footprint_changed(self, index: int) -> None:
        if self._rebuilding:
            return
        self.brushFootprintChanged.emit(index == 1)

    # ------------------------------------------------------------------ 数据
    def set_labels(self, labels: list[LabelClass], active_id: int | None = None) -> None:
        """重建表格内容（活动标签高亮）。"""
        self._rebuilding = True
        try:
            self.table.setRowCount(0)
            for label in labels:
                self._append_row(label, active=label.id == active_id)
            if active_id is not None:
                self._active_id = int(active_id)
        finally:
            self._rebuilding = False
        self._update_buttons()

    def labels(self) -> list[LabelClass]:
        """从表格读回标签表（忽略非法行、去重）。"""
        result: list[LabelClass] = []
        seen: set[int] = set()
        for row in range(self.table.rowCount()):
            label_id = self._row_id(row)
            if label_id is None or label_id in seen:
                continue
            seen.add(label_id)
            result.append(
                LabelClass(
                    id=label_id,
                    name=self._text(row, COLUMN_NAME) or f"类别 {label_id}",
                    color=self._color(row),
                    shortcut=normalize_shortcut(self._text(row, COLUMN_SHORTCUT)),
                    visible=self._visible(row),
                )
            )
        return result

    def active_id(self) -> int:
        return int(self._active_id)

    def set_active_id(self, label_id: int) -> None:
        """外部（快捷键/工程加载）设置活动标签，只更新高亮不重发表格信号。"""
        self._active_id = int(label_id)
        self._rebuilding = True
        try:
            for row in range(self.table.rowCount()):
                self._mark_active(row, self._row_id(row) == self._active_id)
        finally:
            self._rebuilding = False
        self._update_buttons()

    def selected_id(self) -> int | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        return self._row_id(row)

    # ------------------------------------------------------------------ 行操作
    def _append_row(self, label: LabelClass, *, active: bool) -> int:
        row = self.table.rowCount()
        self.table.insertRow(row)

        id_item = QTableWidgetItem(str(int(label.id)))
        id_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable
        )
        self.table.setItem(row, COLUMN_ID, id_item)

        self.table.setItem(row, COLUMN_NAME, QTableWidgetItem(str(label.name)))

        color_item = QTableWidgetItem(str(label.color))
        color_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        self.table.setItem(row, COLUMN_COLOR, color_item)
        # 颜色用**单元格控件**画：QTableWidgetItem 的背景会被选中高亮覆盖，
        # 于是"选中标签后颜色变成背景色"（真机反馈的 bug）。按钮自己画底色就不受影响。
        swatch = QPushButton(self.table)
        swatch.setFixedSize(30, 20)
        swatch.setToolTip(f"当前颜色 {label.color}；点击选择颜色")
        swatch.setProperty("colorValue", str(label.color))
        self._paint_swatch(swatch, str(label.color))
        swatch.clicked.connect(lambda _checked=False, button=swatch: self._on_swatch_clicked(button))
        self.table.setCellWidget(row, COLUMN_COLOR, swatch)

        self.table.setItem(row, COLUMN_SHORTCUT, QTableWidgetItem(str(label.shortcut or "")))

        visible_item = QTableWidgetItem("")
        visible_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        visible_item.setCheckState(
            Qt.CheckState.Checked if label.visible else Qt.CheckState.Unchecked
        )
        self.table.setItem(row, COLUMN_VISIBLE, visible_item)

        self._mark_active(row, active)
        return row

    def _mark_active(self, row: int, active: bool) -> None:
        item = self.table.item(row, COLUMN_NAME)
        if item is None:
            return
        font = item.font()
        font.setBold(active)
        item.setFont(font)
        item.setToolTip("当前活动标签" if active else "")

    def _row_id(self, row: int) -> int | None:
        text = self._text(row, COLUMN_ID)
        try:
            value = int(text)
        except (TypeError, ValueError):
            return None
        return value if 0 <= value <= 65535 else None

    def _text(self, row: int, column: int) -> str:
        item = self.table.item(row, column)
        return item.text().strip() if item is not None else ""

    def _color(self, row: int) -> str:
        """读颜色：优先读单元格控件上的属性，回退到表格项文本。"""
        widget = self.table.cellWidget(row, COLUMN_COLOR)
        if widget is not None:
            stored = str(widget.property("colorValue") or "")
            color = QColor(stored)
            if color.isValid():
                return color.name()
        item = self.table.item(row, COLUMN_COLOR)
        if item is None:
            return UNKNOWN_COLOR
        stored = str(item.data(Qt.ItemDataRole.UserRole) or item.text() or "")
        color = QColor(stored)
        return color.name() if color.isValid() else UNKNOWN_COLOR

    def _visible(self, row: int) -> bool:
        item = self.table.item(row, COLUMN_VISIBLE)
        return bool(item is None or item.checkState() == Qt.CheckState.Checked)

    @staticmethod
    def _paint_swatch(button: QPushButton, color: str) -> None:
        """把按钮画成颜色块（自带边框，选中行也不会被覆盖）。"""
        valid = QColor(color)
        fill = valid.name() if valid.isValid() else UNKNOWN_COLOR
        text_color = "#ffffff" if QColor(fill).lightness() < 140 else "#1f2937"
        button.setStyleSheet(
            f"QPushButton {{ background-color: {fill}; border: 1px solid #64748b;"
            f" border-radius: 3px; color: {text_color}; font-size: 10px; }}"
        )
        button.setText("")

    def _set_color(self, row: int, color: QColor) -> None:
        """设置某行颜色（同时更新单元格控件与表格项文本）。"""
        item = self.table.item(row, COLUMN_COLOR)
        if item is not None:
            item.setData(Qt.ItemDataRole.UserRole, color.name())
            item.setText(color.name())
        widget = self.table.cellWidget(row, COLUMN_COLOR)
        if widget is not None:
            widget.setProperty("colorValue", color.name())
            widget.setToolTip(f"当前颜色 {color.name()}；点击选择颜色")
            self._paint_swatch(widget, color.name())

    def _on_swatch_clicked(self, button: QPushButton) -> None:
        """点击色块 → 选色对话框（行号由控件反查，避免行变动后错位）。"""
        row = next(
            (
                index
                for index in range(self.table.rowCount())
                if self.table.cellWidget(index, COLUMN_COLOR) is button
            ),
            -1,
        )
        if row < 0:
            return
        current = QColor(self._color(row))
        chosen = QColorDialog.getColor(
            current if current.isValid() else QColor(UNKNOWN_COLOR), self, "选择类别颜色"
        )
        if not chosen.isValid():
            return
        self._rebuilding = True
        try:
            self._set_color(row, chosen)
        finally:
            self._rebuilding = False
        self.labelsChanged.emit()

    # ------------------------------------------------------------------ 事件
    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._rebuilding:
            return
        self._update_buttons()
        self.labelsChanged.emit()

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        if column != COLUMN_COLOR:
            return
        current = QColor(self._color(row))
        chosen = QColorDialog.getColor(
            current if current.isValid() else QColor(UNKNOWN_COLOR), self, "选择类别颜色"
        )
        if not chosen.isValid():
            return
        self._rebuilding = True
        try:
            self._set_color(row, chosen)
        finally:
            self._rebuilding = False
        self.labelsChanged.emit()

    def _on_add(self) -> None:
        used = {label.id for label in self.labels()} | getattr(self, "reserved_ids", set())
        candidate = next((value for value in range(1, 65536) if value not in used), None)
        if candidate is None:
            return
        palette = ["#1d4ed8", "#dc2626", "#16a34a", "#f59e0b", "#7c3aed", "#0891b2"]
        label = LabelClass(
            id=candidate,
            name=f"类别 {candidate}",
            color=QColor.fromHsv((candidate * 137) % 360, 190, 220).name(),
            shortcut=str(candidate) if candidate <= 9 else "",
        )
        self._rebuilding = True
        try:
            row = self._append_row(label, active=False)
            self.table.setCurrentCell(row, COLUMN_NAME)
        finally:
            self._rebuilding = False
        self.labelsChanged.emit()

    def _change_value(self):
        from qgis.PyQt.QtWidgets import QInputDialog
        old = self.selected_id()
        if old is None:
            return
        new, ok = QInputDialog.getInt(self, "修改类别值", "新值（同步更新 Mask 和标注）：", old, 1, 65535)
        if ok and new != old:
            self.valueChangeRequested.emit(old, new)

    def _on_remove(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        removed_id = self._row_id(row)
        self._rebuilding = True
        try:
            self.table.removeRow(row)
        finally:
            self._rebuilding = False
        if removed_id == self._active_id:
            remaining = self.labels()
            self._active_id = remaining[0].id if remaining else 0
        self.labelsChanged.emit()

    def _on_activate(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        label_id = self._row_id(row)
        if label_id is None:
            return
        self.set_active_id(label_id)
        self.activeLabelChanged.emit(label_id)

    def _update_buttons(self) -> None:
        has_rows = self.table.rowCount() > 0
        has_selection = self.table.currentRow() >= 0
        self.remove_button.setEnabled(has_rows and has_selection)
        self.activate_button.setEnabled(has_selection)
