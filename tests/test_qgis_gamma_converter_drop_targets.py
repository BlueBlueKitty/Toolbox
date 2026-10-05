"""Functional drag-and-drop tests for the GAMMA converter dock widget.

The dock is built with whichever Qt binding is available: the real
``qgis.PyQt`` when the suite runs inside QGIS, otherwise a thin shim over
PySide6 with a stub ``qgis.core``.  This covers the Windows behaviour that
``QWidget``/``QAbstractItemView`` ignore ``dragMoveEvent`` by default, which
turns the OLE drop effect into ``DROPEFFECT_NONE`` and stops ``dropEvent``
from ever running.
"""

from __future__ import annotations

import importlib
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest


PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "qgis_plugins"
_SHIM_NAMES = (
    "qgis",
    "qgis.PyQt",
    "qgis.core",
    "qgis.PyQt.QtCore",
    "qgis.PyQt.QtGui",
    "qgis.PyQt.QtWidgets",
)

# Widgets are built without a display; the drop logic does not need one.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _real_qgis_available() -> bool:
    try:
        importlib.import_module("qgis.PyQt.QtWidgets")
    except Exception:
        return False
    return True


def _pyside_available() -> bool:
    try:
        importlib.import_module("PySide6.QtWidgets")
    except Exception:
        return False
    return True


if not _real_qgis_available() and not _pyside_available():
    pytest.skip("neither qgis.PyQt nor PySide6 is available", allow_module_level=True)


def _install_pyside_shim() -> None:
    """Expose PySide6 as ``qgis.PyQt`` with a stub ``qgis.core``."""

    class _StubModule(types.ModuleType):
        def __getattr__(self, name):
            value = MagicMock(name=name)
            setattr(self, name, value)
            return value

    class _StubQgsTask:
        """Real stand-in: ``tasks.py`` subclasses it, so it cannot be a mock."""

        CanCancel = 1

        def __init__(self, name: str = "", flags: int = 0) -> None:
            self.name = name
            self.flags = flags

        def isCanceled(self) -> bool:
            return False

        def setProgress(self, value: float) -> None:
            pass

    class _QtCoreShim(types.ModuleType):
        def __getattr__(self, name):
            if name == "pyqtSignal":
                return _qtCore.Signal
            if name == "pyqtSlot":
                return _qtCore.Slot
            return getattr(_qtCore, name)

    _qtCore = importlib.import_module("PySide6.QtCore")
    _qtGui = importlib.import_module("PySide6.QtGui")
    _qtWidgets = importlib.import_module("PySide6.QtWidgets")

    qgis_package = types.ModuleType("qgis")
    qgis_package.__path__ = []
    pyqt_package = types.ModuleType("qgis.PyQt")
    pyqt_package.__path__ = []
    core_module = _StubModule("qgis.core")
    core_module.QgsTask = _StubQgsTask
    qtcore_module = _QtCoreShim("qgis.PyQt.QtCore")
    qgis_package.PyQt = pyqt_package
    qgis_package.core = core_module
    pyqt_package.QtCore = qtcore_module
    pyqt_package.QtGui = _qtGui
    pyqt_package.QtWidgets = _qtWidgets
    sys.modules.update(
        {
            "qgis": qgis_package,
            "qgis.PyQt": pyqt_package,
            "qgis.core": core_module,
            "qgis.PyQt.QtCore": qtcore_module,
            "qgis.PyQt.QtGui": _qtGui,
            "qgis.PyQt.QtWidgets": _qtWidgets,
        }
    )


@pytest.fixture(scope="module")
def dock_module():
    """Import the dock widget module against an available Qt binding."""
    saved = {name: sys.modules.get(name) for name in _SHIM_NAMES}
    shimmed = not _real_qgis_available()
    if shimmed:
        _install_pyside_shim()
    if str(PLUGIN_ROOT) not in sys.path:
        sys.path.insert(0, str(PLUGIN_ROOT))
    module = importlib.import_module("toolbox_gamma_converter.dock_widget")
    try:
        yield module
    finally:
        if shimmed:
            for name, value in saved.items():
                if value is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = value


@pytest.fixture(scope="module")
def drag_context(dock_module):
    """Build the dock plus the Qt helpers used to synthesise drag events."""
    from qgis.PyQt.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
    from qgis.PyQt.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
    from qgis.PyQt.QtWidgets import QApplication

    # The real writer targets ~/.toolbox, which tests must not touch.
    dock_module.save_settings = lambda *args, **kwargs: None

    application = QApplication.instance()
    created = application is None
    if application is None:
        application = QApplication([])

    iface = MagicMock()
    iface.mainWindow.return_value = None
    dock = dock_module.GammaConverterDockWidget(iface)
    dock.resize(880, 1320)
    dock.show()
    application.processEvents()

    sample = PLUGIN_ROOT.parent / "test" / "gamma" / "时序复数文件" / "20170712-20170805.int.flt"
    file_mime = QMimeData()
    file_mime.setUrls([QUrl.fromLocalFile(str(sample))])
    text_mime = QMimeData()
    text_mime.setText("not a file")

    class Context:
        pass

    context = Context()
    context.dock = dock
    context.application = application
    context.file_mime = file_mime
    context.text_mime = text_mime
    context.point = QPoint(10, 10)
    context.pointf = QPointF(10, 10)
    context.copy_action = Qt.DropAction.CopyAction
    context.left_button = Qt.MouseButton.LeftButton
    context.no_modifier = Qt.KeyboardModifier.NoModifier
    context.drag_enter = QDragEnterEvent
    context.drag_move = QDragMoveEvent
    context.drop = QDropEvent
    yield context
    dock.close()
    if created:
        application.quit()


def _drag_sequence(context, target, mime, *, with_drop=True):
    """Send drag-enter, drag-move and (optionally) drop to one widget."""
    events = [
        context.drag_enter(
            context.point, context.copy_action, mime, context.left_button, context.no_modifier
        ),
        context.drag_move(
            context.point, context.copy_action, mime, context.left_button, context.no_modifier
        ),
    ]
    if with_drop:
        events.append(
            context.drop(
                context.pointf,
                context.copy_action,
                mime,
                context.left_button,
                context.no_modifier,
            )
        )
    for event in events:
        context.application.sendEvent(target, event)
    return events


def _drop_targets(context):
    """Return ``(label, event_target, signal_owner, fallback_owner)`` tuples."""
    dock = context.dock
    return (
        ("list viewport (empty)", dock.vrt_file_list.viewport(), dock.vrt_file_list, None),
        ("vrt tab page", dock.vrt_page, dock.vrt_page, None),
        ("par tab page", dock.par_page, dock.par_page, None),
        ("par drop zone panel", dock.extent_drop_zone, dock.extent_drop_zone, None),
        ("vrt PAR line edit", dock.vrt_par_edit, dock.vrt_par_edit, None),
        ("par extent line edit", dock.extent_par_edit, dock.extent_par_edit, None),
    )


def test_every_drop_target_accepts_a_file_drag(drag_context):
    """A file drag must survive drag-enter, drag-move and drop."""
    for label, target, owner, fallback in _drop_targets(drag_context):
        received: list[list[str]] = []
        owners = [owner] + ([fallback] if fallback is not None else [])
        connections = [
            candidate.paths_dropped.connect(lambda paths: received.append(list(paths)))
            for candidate in owners
        ]
        try:
            enter, move, drop = _drag_sequence(drag_context, target, drag_context.file_mime)
        finally:
            for candidate, connection in zip(owners, connections):
                candidate.paths_dropped.disconnect(connection)

        assert enter.isAccepted(), f"{label}: dragEnterEvent was not accepted"
        assert move.isAccepted(), f"{label}: dragMoveEvent was not accepted"
        assert drop.isAccepted(), f"{label}: dropEvent was not accepted"
        assert received, f"{label}: no paths_dropped signal"


def test_file_drag_also_works_when_the_list_already_has_items(drag_context):
    """The empty-state hint must not be what makes the list accept drops."""
    dock = drag_context.dock
    dock.vrt_file_list.addItem("scene.int")
    drag_context.application.processEvents()
    try:
        assert dock.vrt_file_list._empty_hint.isVisible() is False
        enter, move, drop = _drag_sequence(
            drag_context, dock.vrt_file_list.viewport(), drag_context.file_mime
        )
        assert enter.isAccepted() and move.isAccepted() and drop.isAccepted()
    finally:
        dock.vrt_file_list.clear()
        drag_context.application.processEvents()


def test_drop_targets_refuse_a_drag_without_local_files(drag_context):
    """Plain text drags must not be treated as file drops."""
    for label, target, _owner, _fallback in _drop_targets(drag_context):
        enter, move = _drag_sequence(
            drag_context, target, drag_context.text_mime, with_drop=False
        )
        assert not enter.isAccepted(), f"{label}: accepted a text-only drag"
        assert not move.isAccepted(), f"{label}: accepted a text-only drag-move"


def test_empty_list_hint_is_transparent_to_mouse_and_drag_events(drag_context, dock_module):
    """The centred hint must never steal the drop from the viewport."""
    hint = drag_context.dock.vrt_file_list._empty_hint
    assert hint.testAttribute(dock_module._transparent_for_mouse())
    assert drag_context.dock.vrt_file_list.viewport().childAt(drag_context.point) is None


def test_tabs_scroll_instead_of_clipping_the_log(drag_context, dock_module):
    """A dock shorter than the page must scroll, not hide its lower half."""
    dock = drag_context.dock
    application = drag_context.application
    try:
        assert isinstance(dock.vrt_tab, dock_module.ScrollablePage)
        assert isinstance(dock.par_tab, dock_module.ScrollablePage)
        assert dock.vrt_tab.widget() is dock.vrt_page
        assert dock.par_tab.widget() is dock.par_page
        # The dock can shrink far below the page's natural height.
        assert dock.minimumSizeHint().height() < 300

        dock.resize(880, 1000)
        application.processEvents()
        assert not dock.vrt_tab.verticalScrollBar().isVisible()

        dock.resize(880, 480)
        application.processEvents()
        assert dock.vrt_tab.verticalScrollBar().isVisible()
        page = dock.vrt_page
        log = dock.vrt_log
        assert log.geometry().y() + log.geometry().height() <= page.height() + 1
        start_button = dock.vrt_start_button
        assert start_button.geometry().y() + start_button.geometry().height() <= page.height() + 1
    finally:
        dock.resize(880, 1000)
        application.processEvents()


def test_file_list_keeps_a_compact_height(drag_context, dock_module):
    """The drop list must not dominate the tab and push the log out of view."""
    dock = drag_context.dock
    application = drag_context.application
    try:
        dock.resize(880, 1400)
        application.processEvents()
        assert dock.vrt_file_list.height() <= dock_module.FileDropListWidget.MAXIMUM_HEIGHT
        assert dock.vrt_file_list.height() >= dock_module.FileDropListWidget.MINIMUM_HEIGHT
        # Spare height belongs to the log, not to the drop list.
        assert dock.vrt_log.height() > dock.vrt_file_list.height()
    finally:
        dock.resize(880, 1000)
        application.processEvents()
