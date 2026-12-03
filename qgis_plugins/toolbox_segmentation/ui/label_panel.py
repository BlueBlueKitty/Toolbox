"""标签页：标签类别的增删改、配色、快捷键与活动标签。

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
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.models import LabelClass

COLUMNS = ("值", "名称", "颜色", "快捷键", "可见")
COLUMN_ID, COLUMN_NAME, COLUMN_COLOR, COLUMN_SHORTCUT, COLUMN_VISIBLE = range(5)
UNKNOWN_COLOR = "#94a3b8"


def normalize_shortcut(text: str) -> str:
    """快捷键规范化：只保留单个字母/数字，其它一律清空。"""
    candidate = "".join(str(text or "").split())
    if len(candidate) != 1 or not candidate.isascii() or not candidate.isalnum():
        return ""
    return candidate.upper() if candidate.isalpha() else candidate


class LabelPanel(QWidget):
    """标签管理面板。"""

    labelsChanged = pyqtSignal()
    valueChangeRequested = pyqtSignal(int, int)
    activeLabelChanged = pyqtSignal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ToolboxSegmentationLabelPanel")
        self._active_id = 0
        self._rebuilding = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        self.hint = QLabel("双击单元格编辑；颜色列点击选色；快捷键为单个字符")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        self.table = QTableWidget(0, len(COLUMNS), self)
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COLUMN_NAME, QHeaderView.ResizeMode.Stretch)
        for column in (COLUMN_ID, COLUMN_COLOR, COLUMN_SHORTCUT, COLUMN_VISIBLE):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.currentCellChanged.connect(self._on_current_cell_changed)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        layout.addWidget(self.table, 1)

        buttons = QHBoxLayout()
        self.add_button = QPushButton("新增", self)
        self.edit_button = QPushButton("编辑", self)
        self.remove_button = QPushButton("删除", self)
        self.add_button.clicked.connect(self._on_add)
        self.edit_button.clicked.connect(self._on_edit)
        self.remove_button.clicked.connect(self._on_remove)
        for button in (self.add_button, self.edit_button, self.remove_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self._update_buttons()

    # ------------------------------------------------------------------ 数据
    def set_labels(self, labels: list[LabelClass], active_id: int | None = None) -> None:
        """重建表格内容（活动标签高亮）。"""
        self._rebuilding = True
        try:
            self.table.setRowCount(0)
            for label in labels:
                self._append_row(label, active=label.id == active_id)
            self._active_id = int(active_id or 0)
            self._select_active_row()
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
                    locked=bool(self.table.item(row, COLUMN_ID).data(Qt.ItemDataRole.UserRole + 1)),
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
            self._select_active_row()
        finally:
            self._rebuilding = False
        self._update_buttons()

    def _select_active_row(self) -> None:
        for row in range(self.table.rowCount()):
            if self._row_id(row) == self._active_id:
                if self.table.currentRow() != row:
                    self.table.setCurrentCell(row, COLUMN_NAME)
                return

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
        id_item.setData(Qt.ItemDataRole.UserRole, int(label.id))
        id_item.setData(Qt.ItemDataRole.UserRole + 1, label.locked)
        id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        id_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        )
        self.table.setItem(row, COLUMN_ID, id_item)

        self.table.setItem(row, COLUMN_NAME, QTableWidgetItem(str(label.name)))

        color_item = QTableWidgetItem()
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
        id_item = self.table.item(row, COLUMN_ID)
        id_item.setFont(font)
        label_id = self._row_id(row)
        id_item.setText(f"▸ {label_id}" if active else str(label_id))

    def _row_id(self, row: int) -> int | None:
        item = self.table.item(row, COLUMN_ID) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def _text(self, row: int, column: int) -> str:
        item = self.table.item(row, column)
        return item.text().strip() if item is not None else ""

    def _color(self, row: int) -> str:
        """读颜色：优先读单元格控件上的属性，回退到表格项数据。"""
        widget = self.table.cellWidget(row, COLUMN_COLOR)
        if widget is not None:
            stored = str(widget.property("colorValue") or "")
            color = QColor(stored)
            if color.isValid():
                return color.name()
        item = self.table.item(row, COLUMN_COLOR)
        if item is None:
            return UNKNOWN_COLOR
        stored = str(item.data(Qt.ItemDataRole.UserRole) or "")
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
        button.setStyleSheet(
            f"QPushButton {{ background-color: {fill}; border: 1px solid #64748b;"
            f" border-radius: 3px; }}"
        )
        button.setText("")

    def _set_color(self, row: int, color: QColor) -> None:
        """设置某行颜色（同时更新颜色块与表格项数据）。"""
        item = self.table.item(row, COLUMN_COLOR)
        if item is not None:
            item.setData(Qt.ItemDataRole.UserRole, color.name())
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
        self.table.setCurrentCell(row, COLUMN_COLOR)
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
        if column == COLUMN_ID:
            self._on_edit()
            return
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

    def _on_current_cell_changed(self, row, _column, _previous_row, _previous_column):
        if self._rebuilding:
            return
        self._update_buttons()
        label_id = self._row_id(row)
        if label_id is not None and label_id != self._active_id:
            self.set_active_id(label_id)
            self.activeLabelChanged.emit(label_id)

    def _on_add(self) -> None:
        labels = self.labels()
        used = {label.id for label in labels} | getattr(self, "reserved_ids", set())
        candidate = next((value for value in range(1, 65536) if value not in used), None)
        if candidate is None:
            return
        shortcuts = {label.shortcut for label in labels}
        label = LabelClass(
            id=candidate,
            name=f"类别 {candidate}",
            color=QColor.fromHsv((candidate * 137) % 360, 190, 220).name(),
            shortcut=str(candidate) if candidate <= 9 and str(candidate) not in shortcuts else "",
        )
        created = self._edit_dialog(label, creating=True)
        if created is not None:
            self.set_labels([*labels, created], created.id)
            self.labelsChanged.emit()

    def _on_edit(self) -> None:
        selected = self.selected_id()
        old = next((label for label in self.labels() if label.id == selected), None)
        if old is None:
            return
        updated = self._edit_dialog(old)
        if updated is None:
            return
        if updated.id != old.id:
            self.valueChangeRequested.emit(old.id, updated.id)
            if self.selected_id() != updated.id:
                return
        labels = [updated if label.id == updated.id else label for label in self.labels()]
        self.set_labels(labels, updated.id)
        self.labelsChanged.emit()

    def _edit_dialog(self, label: LabelClass, *, creating: bool = False) -> LabelClass | None:
        dialog = QDialog(self)
        dialog.setWindowTitle("新增标签" if creating else "编辑标签")
        form = QFormLayout(dialog)
        value = QSpinBox(dialog)
        value.setRange(1, 65535)
        value.setValue(label.id)
        name = QLineEdit(label.name, dialog)
        shortcut = QLineEdit(label.shortcut, dialog)
        shortcut.setMaxLength(1)
        color = QColor(label.color)
        swatch = QPushButton(dialog)
        self._paint_swatch(swatch, color.name())

        def choose_color():
            nonlocal color
            chosen = QColorDialog.getColor(color, dialog, "选择标签颜色")
            if chosen.isValid():
                color = chosen
                self._paint_swatch(swatch, color.name())

        swatch.clicked.connect(choose_color)
        form.addRow("标签值", value)
        form.addRow("名称", name)
        form.addRow("颜色", swatch)
        form.addRow("快捷键", shortcut)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        form.addRow(buttons)
        others = [other for other in self.labels() if creating or other.id != label.id]
        used_ids = {other.id for other in others} | getattr(self, "reserved_ids", set())

        def validate():
            key = normalize_shortcut(shortcut.text())
            if (creating or value.value() != label.id) and value.value() in used_ids:
                message = "标签值已被标签或 Mask 使用"
            elif not name.text().strip() or any(other.name.casefold() == name.text().strip().casefold() for other in others):
                message = "请输入唯一的标签名称"
            elif any(other.color.casefold() == color.name() for other in others):
                message = "请选择唯一的标签颜色"
            elif (shortcut.text() and not key) or (key and any(other.shortcut == key for other in others)):
                message = "请输入唯一的单个字母或数字作为快捷键，或留空"
            else:
                dialog.accept()
                return
            QMessageBox.warning(dialog, "标签设置", message)

        buttons.accepted.connect(validate)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return LabelClass(
            value.value(), name.text().strip(), color.name(),
            normalize_shortcut(shortcut.text()), label.visible, label.locked,
        )

    def _on_remove(self) -> None:
        label_id = self.selected_id()
        labels = self.labels()
        if label_id is None:
            return
        label = next(label for label in labels if label.id == label_id)
        if QMessageBox.question(
            self, "删除标签",
            f"确定删除标签“{label.name}”（值 {label.id}）吗？\nMask 中该值的像素会保留。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return
        row = self.table.currentRow()
        labels = [other for other in labels if other.id != label_id]
        self.set_labels(labels, labels[min(row, len(labels) - 1)].id if labels else None)
        self.labelsChanged.emit()

    def _update_buttons(self) -> None:
        has_selection = self.selected_id() is not None
        self.edit_button.setEnabled(has_selection)
        self.remove_button.setEnabled(has_selection)
