"""Static regression checks for the QGIS-only UI contract."""

import re
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "qgis_plugins" / "toolbox_gamma_converter"

# QGIS 4.x bundles PyQt6, which removed every Qt5-style enum shortcut: the
# members below now live inside a scoped enum class (``Qt.WidgetAttribute``,
# ``Qt.AlignmentFlag``, ...), so both ``Qt.WA_x`` and ``getattr(Qt, "WA_x")``
# are broken there.  A missing attribute silently falling back to a plain
# integer then raises TypeError inside the Qt call.
_SCOPED_MEMBER_NAMES = (
    r"WA_\w+",
    r"Align(?:Center|Left|Right|Top|Bottom|HCenter|VCenter|Justify|Absolute|Leading|Trailing)",
    r"transparent",
    r"(?:NoFocus|TabFocus|ClickFocus|StrongFocus|WheelFocus)",
    r"(?:Checked|Unchecked|PartiallyChecked)",
    r"(?:LeftButton|RightButton|MiddleButton|MidButton|NoButton)",
    r"(?:Horizontal|Vertical)",
    r"(?:UserRole|DisplayRole|DecorationRole|ToolTipRole|EditRole|CheckStateRole)",
    r"(?:Information|Warning|Critical|Question)",
    r"(?:Yes|No|Ok|Cancel|Apply|Close|Discard)",
)
_MEMBER = "|".join(f"(?:{name})" for name in _SCOPED_MEMBER_NAMES)

QT5_ONLY_ENUM_SHORTCUTS = (
    # Qt.<member> used directly.
    re.compile(rf"Qt\.(?:{_MEMBER})\b"),
    # getattr(Qt, "<member>") used as an attribute lookup.
    re.compile(rf"""getattr\(\s*Qt\s*,\s*["'](?:{_MEMBER})["']"""),
    # A numeric fallback for a Qt enum lookup is never a valid enum value.
    re.compile(r"""getattr\(\s*(?:Qt|Q[A-Z]\w+)\s*,\s*["'][^"']+["']\s*,\s*[-+]?\d"""),
    # Widget-class enum members.
    re.compile(
        r"QAbstractItemView\.(?:SingleSelection|MultiSelection|ExtendedSelection|NoSelection)\b"
    ),
    re.compile(r"QLineEdit\.(?:LeadingPosition|TrailingPosition)\b"),
    re.compile(r"QSizePolicy\.(?:Fixed|Minimum|Maximum|Preferred|Expanding|Ignored)\b"),
    re.compile(r"QMessageBox\.(?:Yes|No|Ok|Cancel|Information|Warning|Critical|Question)\b"),
)

# Lines which intentionally keep a Qt5 fallback branch are marked like this.
_QT5_FALLBACK_MARKER = "# Qt5 fallback"


def test_task_cleanup_uses_qgis_42_public_task_state_api():
    source = (PLUGIN_ROOT / "dock_widget.py").read_text(encoding="utf-8")

    assert "task.isFinished(" not in source
    assert "if task.isActive():" in source


def test_file_drop_targets_cover_repeated_vrt_and_par_drops():
    source = (PLUGIN_ROOT / "dock_widget.py").read_text(encoding="utf-8")

    assert "self.setDragDropMode(_drop_only_mode())" in source
    assert "class FileDropPage(LocalPathDropMixin, QWidget)" in source
    assert "class FileDropListWidget(LocalPathDropMixin, QListWidget)" in source
    assert "tab.paths_dropped.connect(self._handle_vrt_drop)" in source
    assert "tab.paths_dropped.connect(self._set_extent_par_from_paths)" in source


def test_tab_pages_are_wrapped_in_scroll_areas():
    """A short dock must scroll to the log instead of clipping it."""
    source = (PLUGIN_ROOT / "dock_widget.py").read_text(encoding="utf-8")

    assert "class ScrollablePage(QScrollArea)" in source
    assert "self.vrt_page = tab" in source
    assert "self.par_page = tab" in source
    assert source.count("return _scrollable_page(tab)") == 2


def test_plugin_avoids_scoped_only_qt_enum_shortcuts():
    """Every Qt enum member must be reached through its scoped enum class."""
    offenders: list[str] = []
    for path in sorted(PLUGIN_ROOT.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _QT5_FALLBACK_MARKER in line:
                continue
            for pattern in QT5_ONLY_ENUM_SHORTCUTS:
                match = pattern.search(line)
                if match:
                    offenders.append(f"{path.name}:{lineno}: {match.group(0)}")
    assert not offenders, "Qt5-only enum shortcuts: " + "; ".join(offenders)


def test_scoped_enum_helpers_use_the_enum_class_as_fallback():
    """A numeric fallback would be passed straight into a Qt call."""
    source = (PLUGIN_ROOT / "dock_widget.py").read_text(encoding="utf-8")

    assert 'getattr(Qt, "WidgetAttribute", Qt)' in source
    assert 'getattr(Qt, "AlignmentFlag", Qt)' in source
    assert 'getattr(Qt, "DockWidgetArea", Qt)' in source
    assert 'getattr(Qt, "WA_TransparentForMouseEvents", 1)' not in source
