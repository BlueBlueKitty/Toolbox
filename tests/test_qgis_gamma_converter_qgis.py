"""Smoke tests that run when the test process is QGIS' Python runtime."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


pytest.importorskip("qgis.core")

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "qgis_plugins"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


def test_qgis_plugin_modules_import_without_project_dependencies():
    from toolbox_gamma_converter import classFactory
    from toolbox_gamma_converter.core import GAMMA_FORMATS

    assert callable(classFactory)
    assert "cpxfloat32" in GAMMA_FORMATS


def test_dock_widget_builds_against_the_qgis_qt_binding():
    """Guard the scoped-enum helpers against QGIS' PyQt6 runtime.

    PyQt6 dropped the Qt5-style shortcuts (``Qt.WA_...``, ``Qt.Align...``), so
    this fails loudly when a helper falls back to a plain integer.
    """
    from qgis.PyQt.QtWidgets import QApplication

    from toolbox_gamma_converter.dock_widget import (
        FileDropListWidget,
        _align_center,
        _leading_position,
        _transparent_for_mouse,
    )

    application = QApplication.instance()
    created_application = application is None
    if application is None:
        application = QApplication([])
    try:
        for value in (_align_center(), _leading_position(), _transparent_for_mouse()):
            assert not isinstance(value, int)

        widget = FileDropListWidget()
        widget.resize(400, 160)
        widget.show()
        application.processEvents()
        assert widget._empty_hint.testAttribute(_transparent_for_mouse())
        assert widget._empty_hint.isVisible()

        widget.addItem("scene.int")
        application.processEvents()
        assert not widget._empty_hint.isVisible()
        widget.close()
    finally:
        if created_application:
            application.quit()
