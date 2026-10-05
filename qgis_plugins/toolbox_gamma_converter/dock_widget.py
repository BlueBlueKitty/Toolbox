"""Dock widget for the Toolbox GAMMA converter plugin."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

try:  # Qt6 moved QAction from QtWidgets to QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:  # pragma: no cover - Qt5 compatibility
    from qgis.PyQt.QtWidgets import QAction

from qgis.core import QgsApplication

from .core import (
    AUTO_FORMAT,
    COMPLEX_PHASE_FORMATS,
    FORMAT_CHOICES,
    REAL_INTENSITY_FORMATS,
    find_valid_par_for_binary,
    get_dimensions_from_par,
    guess_format_and_dimensions,
    is_auto_format,
)
from .icons import material_icon, material_pixmap
from .qgis_io import (
    add_range_layers,
    add_raster_layer,
    apply_angle_pseudocolor_renderer,
    write_range_geopackage,
)
from .settings import load_settings, save_settings
from .tasks import OUTPUT_LABELS, BatchVrtTask, ParExtentTask


# Material Icons glyphs used by the drag-and-drop affordances.  Both were
# verified against resources/fonts/MaterialIcons-Regular.ttf.
GLYPH_DRAG_IN = "\ue2c6"  # file_upload: an arrow dropping into a tray
GLYPH_TOUCH = "\ue913"  # touch_app: a pointing hand


def _extended_selection_mode():
    enum = getattr(QAbstractItemView, "SelectionMode", QAbstractItemView)
    return getattr(enum, "ExtendedSelection")


def _drop_only_mode():
    """Return the Qt enum value for a view which only accepts external drops."""
    enum = getattr(QAbstractItemView, "DragDropMode", None)
    if enum is not None and hasattr(enum, "DropOnly"):
        return enum.DropOnly
    return QAbstractItemView.DropOnly  # Qt5 fallback


def _align_center():
    return getattr(getattr(Qt, "AlignmentFlag", Qt), "AlignCenter")


def _transparent_for_mouse():
    """Return ``WA_TransparentForMouseEvents`` for this Qt binding.

    PyQt6 (QGIS 4.x) only exposes the scoped ``Qt.WidgetAttribute`` enum, so
    the Qt5-style ``Qt.WA_...`` shortcut must not be used as a fallback.
    """
    return getattr(getattr(Qt, "WidgetAttribute", Qt), "WA_TransparentForMouseEvents")


def _leading_position():
    """Return ``QLineEdit``'s leading action position across Qt versions."""
    enum = getattr(QLineEdit, "ActionPosition", None)
    if enum is not None:
        return enum.LeadingPosition
    return QLineEdit.LeadingPosition  # Qt5 fallback


def _set_fixed_button_width(button: QPushButton, width: int) -> None:
    """Keep compact toolbar buttons usable when the dock is resized narrowly."""
    button.setMinimumWidth(width)
    policy = button.sizePolicy()
    enum = getattr(QSizePolicy, "Policy", QSizePolicy)
    policy.setHorizontalPolicy(getattr(enum, "Fixed"))
    policy.setVerticalPolicy(getattr(enum, "Preferred"))
    button.setSizePolicy(policy)


def _local_paths_from_mime(mime) -> list[str]:
    """Return local file-system paths from a Qt drag/drop payload."""
    if mime is None or not mime.hasUrls():
        return []
    return [url.toLocalFile() for url in mime.urls() if url.isLocalFile() and url.toLocalFile()]


def _list_drop_style(active: bool) -> str:
    """Return the list style for a drag which hovers the file list."""
    if not active:
        return ""
    return "QListWidget { border: 2px dashed #1976D2; background: #E3F2FD; }"


def _drop_zone_style(active: bool) -> str:
    """Return the dashed drop-zone style, highlighted while a drag hovers it."""
    border = "#1976D2" if active else "#B0BEC5"
    background = "#E3F2FD" if active else "#FAFAFA"
    return (
        f"QFrame#dropZone {{ border: 2px dashed {border}; border-radius: 8px;"
        f" background: {background}; }}"
        "QFrame#dropZone QLabel { border: none; background: transparent; }"
    )


def _drop_icon_label(glyph: str, size: int, color: str = "#90A4AE") -> QLabel:
    """Return a centered label which shows one Material Icons glyph."""
    label = QLabel()
    label.setPixmap(material_pixmap(glyph, size=size, color=color))
    label.setAlignment(_align_center())
    return label


def _hint_text_label(text: str, *, muted: bool = False) -> QLabel:
    """Return a centered, wrapping hint label."""
    label = QLabel(text)
    label.setAlignment(_align_center())
    label.setWordWrap(True)
    if muted:
        label.setStyleSheet("color: #78909C;")
    return label


def _add_line_edit_drop_icon(line_edit: QLineEdit, tooltip: str) -> QAction:
    """Show a pointing-hand glyph inside a line edit which accepts drops."""
    action = QAction(material_icon(GLYPH_TOUCH, color="#78909C"), "", line_edit)
    action.setToolTip(tooltip)
    line_edit.addAction(action, _leading_position())
    return action


class ScrollablePage(QScrollArea):
    """Scroll area which prefers the size of the page it holds.

    ``QScrollArea.sizeHint()`` is capped by Qt (24 text rows), which would make
    the dock open much shorter than its content.  Reporting the page size
    restores the natural height while ``minimumSizeHint()`` stays small, so a
    short dock shows a scrollbar instead of clipping the log.
    """

    def sizeHint(self):  # noqa: N802 - Qt naming
        page = self.widget()
        if page is not None:
            return page.sizeHint()
        return super().sizeHint()


def _scrollable_page(page: QWidget) -> ScrollablePage:
    """Wrap a tab page so a short dock scrolls instead of hiding its bottom.

    A ``QDockWidget`` cannot shrink below its layout minimum, so without this
    the log and the action buttons are clipped on a small screen or with a
    large UI font.  ``widgetResizable`` keeps the page filling the viewport
    when there is room, so the log still grows into the spare space.
    """
    area = ScrollablePage()
    area.setWidgetResizable(True)
    area.setFrameShape(getattr(getattr(QFrame, "Shape", QFrame), "NoFrame"))
    area.setWidget(page)
    return area


class LocalPathDropMixin:
    """Accept files dragged in from the file manager.

    ``QWidget`` and ``QAbstractItemView`` both *ignore* ``dragMoveEvent`` by
    default.  On Windows the ignored drag-move turns the OLE drop effect into
    ``DROPEFFECT_NONE``, so the cursor shows a "no drop" sign and ``dropEvent``
    never runs even though ``dragEnterEvent`` was accepted.  Every drop target
    therefore has to accept the drag-move events explicitly.

    Concrete classes declare ``paths_dropped = pyqtSignal(list)`` themselves,
    because signals only bind on a real qobject-derived class.
    """

    def _drag_has_local_paths(self, event) -> bool:
        return bool(_local_paths_from_mime(event.mimeData()))

    def _on_drag_active(self, active: bool) -> None:
        """Hook for subclasses which highlight themselves during a drag."""

    def dragEnterEvent(self, event) -> None:
        if self._drag_has_local_paths(event):
            self._on_drag_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        """Keep the drop accepted while the pointer moves inside the target."""
        if self._drag_has_local_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._on_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._on_drag_active(False)
        paths = _local_paths_from_mime(event.mimeData())
        if paths:
            self.paths_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class DropZonePanel(LocalPathDropMixin, QFrame):
    """Dashed "drag files here" panel which accepts paths dropped on it."""

    paths_dropped = pyqtSignal(list)

    def __init__(self, glyph: str, title: str, subtitle: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("dropZone")
        self.setAcceptDrops(True)
        self.setStyleSheet(_drop_zone_style(False))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(4)
        layout.addWidget(_drop_icon_label(glyph, 44, "#607D8B"))
        layout.addWidget(_hint_text_label(title))
        if subtitle:
            layout.addWidget(_hint_text_label(subtitle, muted=True))
        self.setToolTip(title)

    def _on_drag_active(self, active: bool) -> None:
        self.setStyleSheet(_drop_zone_style(active))


class FileDropListWidget(LocalPathDropMixin, QListWidget):
    """List widget which emits local paths dropped from Explorer.

    An empty list shows a centered "drag files here" hint drawn inside the
    viewport, so the drop target is visually obvious.  The hint is transparent
    for mouse and drag events, which keeps the viewport the real drop target.
    """

    # The list is only one part of a dense tab, so it must not claim a large
    # share of the dock height: it prefers LIST_HEIGHT pixels, never grows past
    # MAXIMUM_HEIGHT, and can shrink to MINIMUM_HEIGHT while still showing the
    # empty-state hint.  The log below absorbs all remaining space instead.
    MINIMUM_HEIGHT = 104
    PREFERRED_HEIGHT = 150
    MAXIMUM_HEIGHT = 220

    paths_dropped = pyqtSignal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        # QListWidget is a QAbstractItemView.  Explicitly selecting DropOnly
        # prevents a dropped file from putting the view into an internal item
        # drag state, which otherwise makes subsequent Explorer drops flaky.
        self.setDragDropMode(_drop_only_mode())
        self.setDragEnabled(False)
        self.setDropIndicatorShown(False)
        self.viewport().setAcceptDrops(True)
        self.setMinimumHeight(self.MINIMUM_HEIGHT)
        self.setMaximumHeight(self.MAXIMUM_HEIGHT)

        self._empty_hint = self._build_empty_hint()
        self._empty_hint.setAttribute(_transparent_for_mouse(), True)
        self.model().rowsInserted.connect(self._sync_empty_hint)
        self.model().rowsRemoved.connect(self._sync_empty_hint)
        self.model().modelReset.connect(self._sync_empty_hint)
        self._sync_empty_hint()

    def sizeHint(self):  # noqa: N802 - Qt naming
        """Prefer a compact list so the log below stays visible."""
        hint = super().sizeHint()
        return hint.__class__(hint.width(), self.PREFERRED_HEIGHT)

    def _build_empty_hint(self) -> QWidget:
        """Build the placeholder shown while no file is queued."""
        hint = QWidget(self.viewport())
        layout = QVBoxLayout(hint)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(_drop_icon_label(GLYPH_DRAG_IN, 38))
        layout.addWidget(_hint_text_label("将 GAMMA 原始文件拖到这里"))
        layout.addWidget(
            _hint_text_label("支持多选；拖入 .par 会自动填入下方“指定 PAR”", muted=True)
        )
        return hint

    def _sync_empty_hint(self, *args) -> None:
        """Keep the placeholder centered and visible only for an empty list."""
        hint = getattr(self, "_empty_hint", None)
        if hint is None:
            return
        hint.setGeometry(self.viewport().rect())
        hint.setVisible(self.count() == 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_empty_hint()

    def _on_drag_active(self, active: bool) -> None:
        self.setStyleSheet(_list_drop_style(active))


class FileDropPage(LocalPathDropMixin, QWidget):
    """A tab page which accepts files dropped on any unused page area."""

    paths_dropped = pyqtSignal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)


class FileDropLineEdit(LocalPathDropMixin, QLineEdit):
    """Line edit which accepts one or more dropped local paths."""

    paths_dropped = pyqtSignal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)


class GammaConverterDockWidget(QDockWidget):
    """Main two-tab UI for VRT creation and PAR extent export."""

    def __init__(self, iface, parent=None) -> None:
        super().__init__("Toolbox GAMMA 文件转换", parent or iface.mainWindow())
        self.iface = iface
        self.setObjectName("ToolboxGammaConverterDock")
        self.setAcceptDrops(True)
        self.setMinimumWidth(760)
        dock_areas = getattr(Qt, "DockWidgetArea", Qt)
        self.setAllowedAreas(dock_areas.LeftDockWidgetArea | dock_areas.RightDockWidgetArea)
        self._settings = load_settings()
        self._tasks: list[object] = []

        self.tabs = QTabWidget()
        self.vrt_tab = self._build_vrt_tab()
        self.par_tab = self._build_par_tab()
        self.tabs.addTab(self.vrt_tab, "二进制转 VRT")
        self.tabs.addTab(self.par_tab, "PAR 生成范围")
        self.tabs.setCurrentIndex(self._settings.getint("ui", "last_tab", fallback=0))
        self.tabs.currentChanged.connect(self._save_tab_index)
        self.setWidget(self.tabs)

    # ------------------------------------------------------------------
    # VRT tab
    # ------------------------------------------------------------------
    def _build_vrt_tab(self) -> QWidget:
        tab = FileDropPage()
        tab.paths_dropped.connect(self._handle_vrt_drop)
        layout = QVBoxLayout(tab)

        intro = QLabel(
            "选择 GAMMA 原始二进制文件；插件优先匹配同名 PAR，也可手动填写尺寸。VRT 生成在原始文件旁。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        files_group = QGroupBox("待转换文件")
        files_layout = QVBoxLayout(files_group)
        self.vrt_file_list = FileDropListWidget()
        self.vrt_file_list.setSelectionMode(_extended_selection_mode())
        self.vrt_file_list.itemSelectionChanged.connect(self._refresh_vrt_preview)
        self.vrt_file_list.paths_dropped.connect(self._handle_vrt_drop)
        self.vrt_file_list.setToolTip("把 GAMMA 原始二进制文件或目录拖到列表中的任意位置即可")
        files_layout.addWidget(self.vrt_file_list)
        drop_hint = QLabel(
            "提示：把文件拖到上方列表的任意位置即可（列表中央的“将 GAMMA 原始文件拖到此处”就是放置位置）；"
            "拖入 .par 文件会自动填入下方“指定 PAR”。"
        )
        drop_hint.setWordWrap(True)
        files_layout.addWidget(drop_hint)

        file_buttons = QHBoxLayout()
        add_files_button = QPushButton(material_icon("\ue2c8"), "添加文件")
        add_files_button.clicked.connect(self._add_vrt_files)
        add_folder_button = QPushButton(material_icon("\ue2c8"), "添加目录")
        add_folder_button.clicked.connect(self._add_vrt_directory)
        remove_button = QPushButton(material_icon("\ue872"), "移除选中")
        remove_button.clicked.connect(self._remove_vrt_files)
        clear_button = QPushButton("清空")
        clear_button.clicked.connect(self._clear_vrt_files)
        for button in (add_files_button, add_folder_button, remove_button):
            _set_fixed_button_width(button, 104)
            file_buttons.addWidget(button)
        _set_fixed_button_width(clear_button, 78)
        for button in (clear_button,):
            file_buttons.addWidget(button)
        file_buttons.addStretch(1)
        files_layout.addLayout(file_buttons)
        layout.addWidget(files_group)

        metadata_group = QGroupBox("GAMMA 参数")
        metadata_form = QFormLayout(metadata_group)
        metadata_form.setContentsMargins(9, 6, 9, 6)

        self.vrt_format_combo = QComboBox()
        for data_format, description in FORMAT_CHOICES.items():
            self.vrt_format_combo.addItem(f"{data_format} - {description}", data_format)
        last_format = self._settings.get("vrt", "last_format", fallback=AUTO_FORMAT)
        format_index = self.vrt_format_combo.findData(last_format)
        if format_index >= 0:
            self.vrt_format_combo.setCurrentIndex(format_index)
        self.vrt_format_combo.currentIndexChanged.connect(self._refresh_vrt_preview)
        self.vrt_format_combo.currentIndexChanged.connect(self._update_derived_display_control)
        self.vrt_format_combo.setToolTip(
            "“自动检测”会依据 PAR 元数据、产品文件名和原始文件大小推断数据格式；"
            "显式选择格式时将严格按所选格式校验文件大小。"
        )
        metadata_form.addRow("数据格式:", self.vrt_format_combo)

        par_row = QHBoxLayout()
        self.vrt_par_edit = FileDropLineEdit()
        self.vrt_par_edit.setPlaceholderText(
            "将 .par 文件拖到此处，或点击左侧图标 / 右侧“浏览”；留空则自动查找匹配 PAR"
        )
        self.vrt_par_edit.textChanged.connect(self._refresh_vrt_preview)
        self.vrt_par_edit.paths_dropped.connect(self._set_vrt_par_from_paths)
        par_button = QPushButton(material_icon("\ue2c8"), "浏览")
        _set_fixed_button_width(par_button, 84)
        par_button.clicked.connect(self._browse_vrt_par)
        par_hint = _add_line_edit_drop_icon(
            self.vrt_par_edit, "可将 .par 文件拖到本输入框；点击此图标可浏览选择"
        )
        par_hint.triggered.connect(self._browse_vrt_par)
        par_row.addWidget(self.vrt_par_edit, 1)
        par_row.addWidget(par_button)
        metadata_form.addRow("指定 PAR:", par_row)

        self.vrt_width_spin = QSpinBox()
        self.vrt_width_spin.setRange(0, 10_000_000)
        self.vrt_width_spin.setMinimumWidth(110)
        self.vrt_width_spin.setSpecialValueText("自动")
        self.vrt_height_spin = QSpinBox()
        self.vrt_height_spin.setRange(0, 10_000_000)
        self.vrt_height_spin.setMinimumWidth(110)
        self.vrt_height_spin.setSpecialValueText("自动")
        self.vrt_width_spin.valueChanged.connect(self._refresh_vrt_preview)
        self.vrt_height_spin.valueChanged.connect(self._refresh_vrt_preview)
        dimensions_row = QHBoxLayout()
        dimensions_row.addWidget(QLabel("宽度"))
        dimensions_row.addWidget(self.vrt_width_spin)
        dimensions_row.addWidget(QLabel("高度"))
        dimensions_row.addWidget(self.vrt_height_spin)
        dimensions_row.addStretch(1)
        metadata_form.addRow("图像尺寸:", dimensions_row)

        self.vrt_byte_order_combo = QComboBox()
        self.vrt_byte_order_combo.addItem("MSB（大端，GAMMA 默认）", "MSB")
        self.vrt_byte_order_combo.addItem("LSB（小端）", "LSB")
        saved_byte_order = self._settings.get("vrt", "default_byte_order", fallback="MSB")
        byte_order_index = self.vrt_byte_order_combo.findData(saved_byte_order)
        if byte_order_index >= 0:
            self.vrt_byte_order_combo.setCurrentIndex(byte_order_index)
        metadata_form.addRow("字节序:", self.vrt_byte_order_combo)

        self.vrt_header_offset_spin = QSpinBox()
        self.vrt_header_offset_spin.setRange(0, 2_147_483_647)
        self.vrt_header_offset_spin.setValue(self._settings.getint("vrt", "header_offset", fallback=0))
        self.vrt_header_offset_spin.valueChanged.connect(self._refresh_vrt_preview)
        metadata_form.addRow("文件头偏移（字节）:", self.vrt_header_offset_spin)
        layout.addWidget(metadata_group)

        options_row = QHBoxLayout()
        saved_overwrite = self._settings.getboolean("vrt", "overwrite", fallback=False)
        self.vrt_overwrite_check = QCheckBox("覆盖已有 VRT")
        self.vrt_overwrite_check.setChecked(saved_overwrite)
        self.vrt_overwrite_check.setToolTip(
            "未勾选时：如果转换结果已存在，只给出警告并直接打开原有文件，不会重新生成。\n"
            "勾选后：删除并重新生成同名 VRT（或 dB/angle 派生文件）。"
        )
        self.vrt_load_check = QCheckBox("生成后加载到 QGIS")
        self.vrt_load_check.setChecked(True)
        options_row.addWidget(self.vrt_overwrite_check)
        options_row.addWidget(self.vrt_load_check)
        options_row.addStretch(1)
        layout.addLayout(options_row)

        db_group = QGroupBox("派生显示")
        db_form = QFormLayout(db_group)
        db_form.setContentsMargins(9, 6, 9, 6)
        saved_derived_display = self._settings.getboolean("vrt", "derived_display", fallback=False)
        self.vrt_db_check = QCheckBox("生成派生显示图层（替代原始 VRT）")
        self.vrt_db_check.setChecked(saved_derived_display)
        # The explanation lives in the tooltip so the tab stays short enough
        # for a laptop screen; _update_derived_display_control refines it.
        self.vrt_db_check.setToolTip(
            "实数浮点数据输出 dB（10*log10(value)）；复数浮点数据输出 angle（弧度），"
            "并使用蓝—青—绿—橙—黄单波段伪彩色。勾选后不会生成原始 VRT。"
        )
        db_form.addRow("", self.vrt_db_check)
        self.vrt_db_check.toggled.connect(self._on_derived_display_toggled)
        layout.addWidget(db_group)
        self._update_derived_display_control()

        self.vrt_status_label = QLabel("尚未选择文件")
        self.vrt_status_label.setWordWrap(True)
        layout.addWidget(self.vrt_status_label)
        self.vrt_progress = self._make_progress_bar()
        layout.addWidget(self.vrt_progress)

        self.vrt_start_button = QPushButton(material_icon("\ue2c4"), "生成 VRT")
        self.vrt_start_button.setMinimumWidth(180)
        self.vrt_start_button.setMinimumHeight(32)
        self.vrt_start_button.clicked.connect(self._start_vrt_task)
        layout.addWidget(self.vrt_start_button)

        self.vrt_log = self._make_log()
        layout.addWidget(self.vrt_log, 1)
        # ``self.vrt_tab`` is the scroll area; the page itself is the drop target.
        self.vrt_page = tab
        return _scrollable_page(tab)

    def _add_vrt_files(self) -> None:
        start_dir = self._settings.get("vrt", "last_input_directory", fallback="")
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "选择 GAMMA 二进制文件",
            start_dir,
            "所有文件 (*.*)",
        )
        self._append_vrt_paths(paths)

    def _add_vrt_directory(self) -> None:
        start_dir = self._settings.get("vrt", "last_input_directory", fallback="")
        directory = QFileDialog.getExistingDirectory(self, "选择 GAMMA 文件目录", start_dir)
        if not directory:
            return
        paths = [
            str(path)
            for path in sorted(Path(directory).iterdir())
            if path.is_file()
            and not self._looks_like_par(path)
            and not self._is_derived_sidecar(path)
        ]
        self._append_vrt_paths(paths)

    @staticmethod
    def _looks_like_par(path: Path) -> bool:
        name = path.name.lower()
        return path.suffix.lower() == ".par" or name.endswith("par")

    @staticmethod
    def _is_derived_sidecar(path: Path) -> bool:
        name = path.name.lower()
        return path.suffix.lower() in {".vrt", ".ovr", ".db"} or name.endswith(".db.vrt")

    @classmethod
    def _expand_drop_paths(cls, paths: Iterable[str]) -> list[Path]:
        """Expand dropped directories by one level and keep existing paths."""
        expanded: list[Path] = []
        for raw_path in paths:
            path = Path(raw_path).expanduser()
            if path.is_dir():
                expanded.extend(
                    child
                    for child in sorted(path.iterdir())
                    if child.is_file()
                )
            elif path.is_file():
                expanded.append(path)
        return expanded

    def _handle_vrt_drop(self, paths: Iterable[str]) -> None:
        """Route dropped PAR files to the PAR field and other files to the list."""
        expanded = self._expand_drop_paths(paths)
        par_paths = [path for path in expanded if self._looks_like_par(path)]
        binary_paths = [
            path
            for path in expanded
            if not self._looks_like_par(path)
            and not self._is_derived_sidecar(path)
        ]
        if par_paths:
            self._set_vrt_par_from_paths([str(par_paths[0])])
        self._append_vrt_paths(str(path) for path in binary_paths)

    def _set_vrt_par_from_paths(self, paths: Iterable[str]) -> None:
        for path in self._expand_drop_paths(paths):
            if self._looks_like_par(path):
                self.vrt_par_edit.setText(str(path.resolve()))
                return

    def _set_extent_par_from_paths(self, paths: Iterable[str]) -> None:
        for path in self._expand_drop_paths(paths):
            if self._looks_like_par(path):
                self.extent_par_edit.setText(str(path.resolve()))
                return

    def _append_vrt_paths(self, paths: Iterable[str]) -> None:
        path_list = [
            Path(path).expanduser()
            for path in paths
            if Path(path).expanduser().is_file()
            and not self._looks_like_par(Path(path).expanduser())
            and not self._is_derived_sidecar(Path(path).expanduser())
        ]
        existing = {self.vrt_file_list.item(index).text() for index in range(self.vrt_file_list.count())}
        for path in path_list:
            resolved = str(path.resolve())
            if resolved not in existing:
                self.vrt_file_list.addItem(resolved)
                existing.add(resolved)
        if path_list:
            first_path = path_list[0]
            self._settings.set("vrt", "last_input_directory", str(first_path.parent))
            save_settings(self._settings)
        self._refresh_vrt_preview()

    def _on_derived_display_toggled(self, enabled: bool) -> None:
        if enabled and not self.vrt_load_check.isChecked():
            # A derived dB/angle VRT is the only output in this mode, so it
            # must be loaded when the user asks for derived display.
            self.vrt_load_check.setChecked(True)

    def _remove_vrt_files(self) -> None:
        rows = sorted({self.vrt_file_list.row(item) for item in self.vrt_file_list.selectedItems()}, reverse=True)
        for row in rows:
            self.vrt_file_list.takeItem(row)
        self._refresh_vrt_preview()

    def _clear_vrt_files(self) -> None:
        self.vrt_file_list.clear()
        self._refresh_vrt_preview()

    def _browse_vrt_par(self) -> None:
        if self.vrt_file_list.count():
            start_dir = str(Path(self.vrt_file_list.item(0).text()).parent)
        else:
            start_dir = self._settings.get("vrt", "last_input_directory", fallback="")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 GAMMA PAR 文件",
            start_dir,
            "PAR 文件 (*.par *par*);;所有文件 (*.*)",
        )
        if path:
            self.vrt_par_edit.setText(str(Path(path).resolve()))

    def _refresh_vrt_preview(self) -> None:
        if self.vrt_file_list.count() == 0:
            self.vrt_status_label.setText("尚未选择文件")
            return
        selected = self.vrt_file_list.selectedItems()
        paths = [item.text() for item in selected] if selected else [self.vrt_file_list.item(0).text()]
        data_format = self.vrt_format_combo.currentData()
        explicit_par = self.vrt_par_edit.text().strip()
        width = self.vrt_width_spin.value()
        height = self.vrt_height_spin.value()
        header_offset = getattr(self, "vrt_header_offset_spin", None)
        header_offset = header_offset.value() if header_offset is not None else 0

        if is_auto_format(data_format):
            self._preview_detected_format(paths, explicit_par, width, height, header_offset)
            return

        if explicit_par and Path(explicit_par).is_file():
            try:
                par_width, par_height = get_dimensions_from_par(explicit_par)
                self.vrt_status_label.setText(
                    f"已选择 {len(paths)} 个文件；PAR 尺寸: {par_width} × {par_height}"
                )
                return
            except Exception as exc:
                self.vrt_status_label.setText(f"PAR 读取失败: {exc}")
                return
        if width > 0 and height > 0:
            self.vrt_status_label.setText(
                f"已选择 {len(paths)} 个文件；手动尺寸: {width} × {height}"
            )
            return
        par_path, dimensions = find_valid_par_for_binary(paths[0], data_format)
        if par_path and dimensions:
            self.vrt_status_label.setText(
                f"已选择 {len(paths)} 个文件；自动匹配: {par_path.name}，"
                f"尺寸 {dimensions[0]} × {dimensions[1]}"
            )
        else:
            self.vrt_status_label.setText(
                f"已选择 {len(paths)} 个文件；未找到匹配 PAR，请填写尺寸或选择 PAR"
            )

    def _preview_detected_format(
        self,
        paths: list[str],
        explicit_par: str,
        width: int,
        height: int,
        header_offset: int,
    ) -> None:
        """Show the automatically detected format for the previewed file."""
        try:
            guess = guess_format_and_dimensions(
                paths[0],
                par_file=explicit_par or None,
                header_offset=header_offset,
            )
        except Exception as exc:
            self.vrt_status_label.setText(f"自动检测失败: {exc}")
            return
        if guess is None:
            self.vrt_status_label.setText(
                f"已选择 {len(paths)} 个文件；自动检测未找到能解释文件大小的 PAR，"
                "请填写尺寸并手动选择数据格式"
            )
            return
        par_name = guess.par_path.name if guess.par_path else "无"
        self.vrt_status_label.setText(
            f"已选择 {len(paths)} 个文件；自动检测: {guess.data_format}，"
            f"尺寸 {width or guess.width} × {height or guess.height}，PAR: {par_name}"
            f"（{guess.reason}）"
        )

    def _update_derived_display_control(self) -> None:
        """Enable dB/angle output only for the supported float families."""
        if not hasattr(self, "vrt_db_check"):
            return
        data_format = self.vrt_format_combo.currentData()
        if is_auto_format(data_format):
            supported = True
            text = "生成派生显示图层（按自动检测的格式）"
            tooltip = (
                "自动检测为 float32/float64 时生成 10*log10 的 dB VRT；"
                "检测为 cpxfloat32/cpxfloat64 时生成 atan2(imag, real) 的 angle VRT"
                "（弧度，蓝—青—绿—橙—黄伪彩色）。"
            )
        else:
            supported = data_format in REAL_INTENSITY_FORMATS or data_format in COMPLEX_PHASE_FORMATS
            if data_format in REAL_INTENSITY_FORMATS:
                text = "生成 dB 图层（替代原始 VRT）"
                tooltip = "仅生成 10*log10(value) 的强度 dB VRT，不生成原始 VRT。"
            elif data_format in COMPLEX_PHASE_FORMATS:
                text = "生成 angle 相位图层（替代原始 VRT）"
                tooltip = (
                    "仅生成 atan2(imag, real) 的弧度 angle VRT，并使用蓝—青—绿—橙—黄伪彩色；"
                    "不生成原始 VRT。"
                )
            else:
                text = "生成派生显示图层（当前格式不支持）"
                tooltip = "派生显示只支持 float32/float64 的 dB 和 cpxfloat32/cpxfloat64 的 angle。"
        self.vrt_db_check.setText(text)
        self.vrt_db_check.setToolTip(tooltip)
        self.vrt_db_check.setEnabled(supported)
        if not supported and self.vrt_db_check.isChecked():
            self.vrt_db_check.blockSignals(True)
            self.vrt_db_check.setChecked(False)
            self.vrt_db_check.blockSignals(False)

    def _start_vrt_task(self) -> None:
        paths = [self.vrt_file_list.item(index).text() for index in range(self.vrt_file_list.count())]
        if not paths:
            QMessageBox.warning(self, "无法转换", "请先选择至少一个 GAMMA 二进制文件。")
            return
        width = self.vrt_width_spin.value()
        height = self.vrt_height_spin.value()
        if (width == 0) != (height == 0):
            QMessageBox.warning(self, "尺寸不完整", "手动填写时必须同时填写宽度和高度。")
            return
        par_file = self.vrt_par_edit.text().strip() or None
        if par_file and not Path(par_file).is_file():
            QMessageBox.warning(self, "PAR 文件不存在", par_file)
            return

        self._settings.set("vrt", "last_format", str(self.vrt_format_combo.currentData()))
        self._settings.set("vrt", "default_byte_order", str(self.vrt_byte_order_combo.currentData()))
        self._settings.set("vrt", "header_offset", str(self.vrt_header_offset_spin.value()))
        self._settings.set("vrt", "overwrite", str(self.vrt_overwrite_check.isChecked()).lower())
        self._settings.set("vrt", "derived_display", str(self.vrt_db_check.isChecked()).lower())
        save_settings(self._settings)

        task = BatchVrtTask(
            paths,
            data_format=self.vrt_format_combo.currentData(),
            par_file=par_file,
            width=width or None,
            height=height or None,
            byte_order=self.vrt_byte_order_combo.currentData(),
            header_offset=self.vrt_header_offset_spin.value(),
            overwrite=self.vrt_overwrite_check.isChecked(),
            derived_display=self.vrt_db_check.isChecked(),
            on_finished=self._on_vrt_task_finished,
        )
        self._tasks.append(task)
        self.vrt_start_button.setEnabled(False)
        self.vrt_progress.setValue(0)
        self.vrt_log.clear()
        self.vrt_log.appendPlainText("开始生成 VRT 或派生显示图层...")
        QgsApplication.taskManager().addTask(task)

    def _on_vrt_task_finished(self, results: list[dict], completed: bool, error: str | None) -> None:
        self.vrt_start_button.setEnabled(True)
        successful = [item for item in results if item.get("status") == "success"]
        reused = [item for item in results if item.get("status") == "existing"]
        failed = [item for item in results if item.get("status") == "failed"]
        successful_count = len(successful)
        if completed:
            self.vrt_progress.setValue(100)
        for item in successful + reused:
            is_reused = item.get("status") == "existing"
            display_kind = item.get("display_kind", "raw")
            if display_kind == "dB":
                output_label = "dB VRT"
                layer_name = f"{Path(item['binary']).name} [dB]"
            elif display_kind == "angle":
                output_label = "angle VRT"
                layer_name = f"{Path(item['binary']).name} [angle]"
            else:
                output_label = OUTPUT_LABELS.get(display_kind, "原始 VRT")
                layer_name = Path(item["vrt"]).name
            par_suffix = f"，PAR: {Path(item['par']).name}" if item.get("par") else ""
            marker = "⚠" if is_reused else "✓"
            self.vrt_log.appendPlainText(
                f"{marker} {item['binary']} -> {output_label}: {item['vrt']} "
                f"({item['width']} × {item['height']}, {item['format']}{par_suffix})"
            )
            if is_reused:
                self.vrt_log.appendPlainText(
                    f"  {item.get('message', '转换结果已存在，未重新生成')}"
                )
            if item.get("detection"):
                self.vrt_log.appendPlainText(f"  格式识别依据: {item['detection']}")
            if self.vrt_load_check.isChecked():
                try:
                    layer = add_raster_layer(item["vrt"], layer_name)
                    if display_kind == "angle":
                        apply_angle_pseudocolor_renderer(layer)
                        self.vrt_log.appendPlainText("  已加载 angle VRT，并应用蓝—黄伪彩色")
                    else:
                        self.vrt_log.appendPlainText(f"  已加载 {output_label} 到当前 QGIS 项目")
                except Exception as exc:
                    if is_reused:
                        reused.remove(item)
                    else:
                        successful_count -= 1
                    failed.append({"binary": item["binary"], "error": f"加载失败: {exc}"})
        for item in failed:
            self.vrt_log.appendPlainText(f"✗ {item.get('binary', '')}: {item.get('error', '未知错误')}")
        if error:
            self.vrt_log.appendPlainText(f"任务错误: {error}")
        status_word = "完成" if completed else "已取消"
        summary = f"成功 {successful_count} 个"
        if reused:
            summary += f"，已存在并直接打开 {len(reused)} 个"
        summary += f"，失败 {len(failed)} 个"
        self.vrt_status_label.setText(f"{status_word}：{summary}")
        self._remove_finished_tasks()
        if completed and reused:
            self._warn_about_reused_outputs(reused)

    def _warn_about_reused_outputs(self, reused: list[dict]) -> None:
        """Warn once when the batch reused existing conversion results."""
        listed = "\n".join(f"• {Path(item['vrt']).name}" for item in reused[:10])
        if len(reused) > 10:
            listed += f"\n… 其余 {len(reused) - 10} 个"
        QMessageBox.warning(
            self,
            "转换结果已存在",
            f"以下 {len(reused)} 个文件已存在转换结果，本次未重新生成，"
            f"已直接打开原有文件：\n\n{listed}\n\n"
            "如需重新生成，请勾选“覆盖已有 VRT”后再执行。",
        )

    # ------------------------------------------------------------------
    # PAR extent tab
    # ------------------------------------------------------------------
    def _build_par_tab(self) -> QWidget:
        tab = FileDropPage()
        tab.paths_dropped.connect(self._set_extent_par_from_paths)
        layout = QVBoxLayout(tab)
        intro = QLabel(
            "从 GAMMA PAR 计算基于参考高程的 SLC 四角范围，并生成向四周扩展的 DEM 下载范围。"
            "输出 GeoPackage 后，可在 OpenTopography QGIS 插件中选择 dem_download_extent。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.extent_drop_zone = DropZonePanel(
            GLYPH_DRAG_IN,
            "将 GAMMA .par 文件拖到此处",
            "松开鼠标即可自动填入下方输入框；也可以直接拖到输入框上",
        )
        self.extent_drop_zone.paths_dropped.connect(self._set_extent_par_from_paths)
        layout.addWidget(self.extent_drop_zone)

        input_group = QGroupBox("PAR 输入")
        input_form = QFormLayout(input_group)
        par_row = QHBoxLayout()
        self.extent_par_edit = FileDropLineEdit()
        self.extent_par_edit.setPlaceholderText(
            "将 .par 文件拖到此处，或点击左侧图标 / 右侧“浏览”"
        )
        self.extent_par_edit.textChanged.connect(self._refresh_extent_output)
        self.extent_par_edit.paths_dropped.connect(self._set_extent_par_from_paths)
        par_button = QPushButton(material_icon("\ue2c8"), "浏览")
        _set_fixed_button_width(par_button, 84)
        par_button.clicked.connect(self._browse_extent_par)
        extent_hint = _add_line_edit_drop_icon(
            self.extent_par_edit, "可将 .par 文件拖到本输入框；点击此图标可浏览选择"
        )
        extent_hint.triggered.connect(self._browse_extent_par)
        par_row.addWidget(self.extent_par_edit, 1)
        par_row.addWidget(par_button)
        input_form.addRow("GAMMA PAR:", par_row)

        self.reference_height_spin = QDoubleSpinBox()
        self.reference_height_spin.setRange(-10_000.0, 100_000.0)
        self.reference_height_spin.setDecimals(2)
        self.reference_height_spin.setValue(self._settings.getfloat("par_extent", "reference_height_m", fallback=300.0))
        self.reference_height_spin.setSuffix(" m")
        input_form.addRow("参考地形高程:", self.reference_height_spin)

        self.margin_spin = QDoubleSpinBox()
        self.margin_spin.setRange(0.0, 1_000_000.0)
        self.margin_spin.setDecimals(2)
        self.margin_spin.setValue(self._settings.getfloat("par_extent", "margin_m", fallback=1000.0))
        self.margin_spin.setSuffix(" m")
        input_form.addRow("DEM 范围扩展:", self.margin_spin)
        layout.addWidget(input_group)

        output_group = QGroupBox("输出")
        output_form = QFormLayout(output_group)
        self.extent_output_label = QLabel("选择 PAR 后自动确定")
        self.extent_output_label.setWordWrap(True)
        output_form.addRow("GeoPackage:", self.extent_output_label)
        self.extent_overwrite_check = QCheckBox("覆盖已有 GeoPackage")
        self.extent_overwrite_check.setToolTip(
            "未勾选时：如果范围文件已存在，只给出警告并直接打开原有图层。\n"
            "勾选后：删除并重新计算范围。"
        )
        self.extent_overwrite_check.setChecked(
            self._settings.getboolean("par_extent", "overwrite", fallback=False)
        )
        output_form.addRow("", self.extent_overwrite_check)
        layout.addWidget(output_group)

        self.extent_status_label = QLabel("尚未选择 PAR 文件")
        self.extent_status_label.setWordWrap(True)
        layout.addWidget(self.extent_status_label)
        self.extent_progress = self._make_progress_bar()
        layout.addWidget(self.extent_progress)

        self.extent_start_button = QPushButton(material_icon("\ue55b"), "生成范围图层")
        self.extent_start_button.setMinimumWidth(180)
        self.extent_start_button.setMinimumHeight(32)
        self.extent_start_button.clicked.connect(self._start_extent_task)
        layout.addWidget(self.extent_start_button)

        self.extent_log = self._make_log()
        layout.addWidget(self.extent_log, 1)
        # ``self.par_tab`` is the scroll area; the page itself is the drop target.
        self.par_page = tab
        return _scrollable_page(tab)

    def _browse_extent_par(self) -> None:
        start_dir = self._settings.get("par_extent", "last_input_directory", fallback="")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 GAMMA PAR 文件",
            start_dir,
            "PAR 文件 (*.par *par*);;所有文件 (*.*)",
        )
        if path:
            self.extent_par_edit.setText(str(Path(path).resolve()))

    def _refresh_extent_output(self) -> None:
        path = self.extent_par_edit.text().strip()
        if not path:
            self.extent_output_label.setText("选择 PAR 后自动确定")
            self.extent_status_label.setText("尚未选择 PAR 文件")
            return
        par_path = Path(path)
        output = par_path.with_name(f"{par_path.stem}_ranges.gpkg")
        self.extent_output_label.setText(str(output))
        if not par_path.is_file():
            self.extent_status_label.setText("PAR 文件不存在")
            return
        try:
            width, height = get_dimensions_from_par(par_path)
            self.extent_status_label.setText(f"已读取尺寸: {width} × {height}；等待生成范围")
        except Exception as exc:
            self.extent_status_label.setText(f"PAR 读取失败: {exc}")

    def _start_extent_task(self) -> None:
        path = self.extent_par_edit.text().strip()
        if not path or not Path(path).is_file():
            QMessageBox.warning(self, "无法计算范围", "请选择有效的 GAMMA PAR 文件。")
            return
        output = Path(path).with_name(f"{Path(path).stem}_ranges.gpkg")
        if output.exists() and not self.extent_overwrite_check.isChecked():
            QMessageBox.warning(
                self,
                "范围文件已存在",
                f"已存在范围文件：\n{output}\n\n"
                "本次不会重新计算，直接打开原有图层；"
                "如需重新生成，请勾选“覆盖已有 GeoPackage”。",
            )
            self._open_existing_range_layers(output)
            return

        self._settings.set("par_extent", "reference_height_m", str(self.reference_height_spin.value()))
        self._settings.set("par_extent", "margin_m", str(self.margin_spin.value()))
        self._settings.set("par_extent", "overwrite", str(self.extent_overwrite_check.isChecked()).lower())
        self._settings.set("par_extent", "last_input_directory", str(Path(path).parent))
        save_settings(self._settings)

        task = ParExtentTask(
            path,
            reference_height_m=self.reference_height_spin.value(),
            margin_m=self.margin_spin.value(),
            on_finished=lambda footprint, margin, completed, error: self._on_extent_task_finished(
                footprint, margin, completed, error, output
            ),
        )
        self._tasks.append(task)
        self.extent_start_button.setEnabled(False)
        self.extent_progress.setValue(0)
        self.extent_log.clear()
        self.extent_log.appendPlainText("开始计算 SLC 范围...")
        QgsApplication.taskManager().addTask(task)

    def _open_existing_range_layers(self, gpkg_path: Path) -> None:
        """Load the two extent layers of an already generated GeoPackage."""
        self.extent_log.clear()
        try:
            add_range_layers(gpkg_path)
        except Exception as exc:
            self.extent_status_label.setText(f"打开已存在的范围文件失败: {exc}")
            self.extent_log.appendPlainText(f"✗ {exc}")
            return
        self.extent_progress.setValue(100)
        self.extent_status_label.setText("范围文件已存在，已直接打开原有图层")
        self.extent_log.appendPlainText(f"⚠ 已存在: {gpkg_path}|layername=slc_footprint")
        self.extent_log.appendPlainText(f"⚠ 已存在: {gpkg_path}|layername=dem_download_extent")
        self.extent_log.appendPlainText(
            "如需重新计算，请勾选“覆盖已有 GeoPackage”后再执行。"
        )

    def _on_extent_task_finished(
        self,
        footprint,
        margin: float,
        completed: bool,
        error: str | None,
        output: Path,
    ) -> None:
        self.extent_start_button.setEnabled(True)
        if not completed or footprint is None:
            self.extent_status_label.setText(f"范围计算失败: {error or '任务被取消'}")
            self.extent_log.appendPlainText(f"✗ {error or '任务被取消'}")
            self._remove_finished_tasks()
            return
        try:
            gpkg_path, dem_corners = write_range_geopackage(
                footprint,
                margin,
                output,
                overwrite=self.extent_overwrite_check.isChecked(),
            )
            add_range_layers(gpkg_path)
            self.extent_progress.setValue(100)
            self.extent_status_label.setText("范围图层已生成并加载")
            self.extent_log.appendPlainText(f"✓ SLC 实际范围: {gpkg_path}|layername=slc_footprint")
            self.extent_log.appendPlainText(
                f"✓ DEM 下载范围: {gpkg_path}|layername=dem_download_extent"
            )
            self.extent_log.appendPlainText(
                "请在 OpenTopography QGIS 插件中使用 dem_download_extent 图层的范围。"
            )
        except Exception as exc:
            self.extent_status_label.setText(f"GeoPackage 写入失败: {exc}")
            self.extent_log.appendPlainText(f"✗ {exc}")
        self._remove_finished_tasks()

    # ------------------------------------------------------------------
    # Shared UI helpers/lifecycle
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        if _local_paths_from_mime(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = _local_paths_from_mime(event.mimeData())
        if not paths:
            event.ignore()
            return
        if self.tabs.currentWidget() is self.par_tab:
            self._set_extent_par_from_paths(paths)
        else:
            self._handle_vrt_drop(paths)
        event.acceptProposedAction()

    @staticmethod
    def _make_progress_bar():
        from qgis.PyQt.QtWidgets import QProgressBar

        progress = QProgressBar()
        progress.setRange(0, 100)
        progress.setValue(0)
        return progress

    @staticmethod
    def _make_log() -> QPlainTextEdit:
        log = QPlainTextEdit()
        log.setReadOnly(True)
        # Keep the log's minimum small so a short dock never pushes it out of
        # view; it still grows into every spare pixel of the tab.
        log.setMinimumHeight(80)
        return log

    def _save_tab_index(self, index: int) -> None:
        self._settings.set("ui", "last_tab", str(index))
        save_settings(self._settings)

    def _remove_finished_tasks(self) -> None:
        remaining = []
        for task in self._tasks:
            try:
                # QGIS 4.2 exposes isActive()/status() on QgsTask, but not
                # isFinished().  The finished() callback is invoked after the
                # task leaves the active state, so this also removes the task
                # which just called the callback.
                if task.isActive():
                    remaining.append(task)
            except RuntimeError:
                # QgsTaskManager may already have deleted the C++ task object.
                continue
        self._tasks = remaining

    def cancel_tasks(self) -> None:
        for task in list(self._tasks):
            try:
                task.cancel()
            except Exception:
                pass

    def closeEvent(self, event) -> None:
        self._save_tab_index(self.tabs.currentIndex())
        super().closeEvent(event)
