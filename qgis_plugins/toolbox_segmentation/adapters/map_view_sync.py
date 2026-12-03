"""Synchronization for segmentation comparison canvases."""

from __future__ import annotations

import math
from typing import NamedTuple

from qgis.core import QgsCoordinateReferenceSystem, QgsPointXY, QgsRectangle
from qgis.gui import QgsMapCanvas, QgsVertexMarker
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QEvent, QObject, QSize, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor


class _View(NamedTuple):
    size: QSize
    crs: QgsCoordinateReferenceSystem
    center: QgsPointXY
    resolution: float
    rotation: float


class CanvasSynchronizer(QObject):
    """Link canvases in the same CRS using QGIS map and scene coordinates."""

    canvasActivated = pyqtSignal(object)
    canvasHovered = pyqtSignal(object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._markers = {}
        self._views = {}
        self._viewports = {}
        self._syncing = False
        self._pan_source = None
        self._cursor = None
        self._pan_timer = QTimer(self, singleShot=True)
        self._pan_timer.timeout.connect(self._follow_pan)
        self._cursor_timer = QTimer(self, singleShot=True, interval=16)
        self._cursor_timer.timeout.connect(self._follow_cursor)

    def add_canvas(self, canvas: QgsMapCanvas) -> None:
        marker = QgsVertexMarker(canvas)
        marker.setIconType(QgsVertexMarker.ICON_CROSS)
        marker.setColor(QColor("#ff8c00"))
        marker.setIconSize(9)
        marker.setPenWidth(1)
        marker.hide()
        self._markers[canvas] = marker
        self._views[canvas] = self._read_view(canvas)
        viewport = canvas.viewport()
        self._viewports[viewport] = canvas
        viewport.installEventFilter(self)
        canvas.extentsChanged.connect(self._extent_changed)
        canvas.panDistanceBearingChanged.connect(self._pan_moved)
        canvas.xyCoordinates.connect(self._cursor_moved)

    def remove_canvas(self, canvas: QgsMapCanvas) -> None:
        marker = self._markers.pop(canvas)
        del self._views[canvas]
        viewport = next(widget for widget, owner in self._viewports.items() if owner is canvas)
        del self._viewports[viewport]
        self._reset_pan()
        if self._cursor is not None and self._cursor[0] is canvas:
            self._cursor_timer.stop()
            self._cursor = None
            for other_marker in self._markers.values():
                other_marker.hide()
        viewport.removeEventFilter(self)
        canvas.extentsChanged.disconnect(self._extent_changed)
        canvas.panDistanceBearingChanged.disconnect(self._pan_moved)
        canvas.xyCoordinates.disconnect(self._cursor_moved)
        sip.delete(marker)

    def eventFilter(self, watched, event):
        canvas = self._viewports.get(watched)
        if canvas is None:
            return False
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self.canvasActivated.emit(canvas)
        elif kind == QEvent.Type.Leave:
            self.canvasHovered.emit(canvas, None)
        elif kind == QEvent.Type.Enter or (
            kind == QEvent.Type.MouseMove and event.buttons() == Qt.MouseButton.NoButton
        ):
            self.canvasHovered.emit(canvas, event.position())
        return False

    def align(self, source: QgsMapCanvas, targets) -> None:
        """Copy center and map units per pixel, accounting for viewport size."""
        self._apply_view(self._read_view(source), targets)

    @staticmethod
    def _read_view(canvas: QgsMapCanvas) -> _View:
        settings = canvas.mapSettings()
        return _View(
            settings.outputSize(), settings.destinationCrs(), canvas.center(),
            canvas.mapUnitsPerPixel() if settings.hasValidSettings() else 0, canvas.rotation(),
        )

    def _apply_view(self, view: _View, targets, *, refresh: bool = True) -> None:
        if self._syncing or not math.isfinite(view.resolution) or view.resolution <= 0:
            return
        self._syncing = True
        try:
            for target in targets:
                current = self._read_view(target)
                if current.crs != view.crs or current.size.isEmpty():
                    continue
                rotation_changed = current.rotation != view.rotation
                if rotation_changed:
                    target.setRotation(view.rotation)
                extent_changed = (
                    not math.isclose(current.resolution, view.resolution, rel_tol=1e-8)
                    or current.center.distance(view.center) > view.resolution * 1e-6
                )
                if extent_changed:
                    x, y = view.center.x(), view.center.y()
                    half_width = view.resolution * current.size.width() / 2
                    half_height = view.resolution * current.size.height() / 2
                    target.setExtent(QgsRectangle(
                        x - half_width, y - half_height, x + half_width, y + half_height,
                    ))
                if refresh and (extent_changed or rotation_changed):
                    target.refresh()
        finally:
            self._syncing = False

    def _extent_changed(self) -> None:
        source = self.sender()
        previous = self._views[source]
        current = self._read_view(source)
        if current.resolution <= 0 or not math.isfinite(current.resolution):
            return
        self._views[source] = current
        if self._syncing:
            return
        self._reset_pan()
        if previous.size != current.size:
            # QGIS emits extentsChanged during resize and already schedules a render.
            # Keep the last camera and avoid rezooming the other views.
            self._apply_view(previous, (source,), refresh=False)
            return
        self._apply_view(current, (canvas for canvas in self._markers if canvas is not source))

    def _pan_moved(self, *_args) -> None:
        # QGIS emits this signal just before shifting the already rendered scene.
        source = self.sender()
        if self._pan_source is not source:
            self._reset_pan()
            self._pan_source = source
        if not self._pan_timer.isActive():
            self._pan_timer.start(0)

    def _follow_pan(self) -> None:
        source = self._pan_source
        if source is None:
            return
        offset = source.sceneRect().topLeft()
        for target in self._markers:
            if target is not source and target.mapSettings().destinationCrs() == source.mapSettings().destinationCrs():
                self._shift_scene(target, offset.x(), offset.y())

    @staticmethod
    def _shift_scene(canvas: QgsMapCanvas, x: float, y: float) -> None:
        viewport = canvas.viewport()
        # As in QgsMapCanvas::moveCanvasContents, this only shifts Qt scene items.
        canvas.setSceneRect(x, y, viewport.width(), viewport.height())

    def _reset_pan(self) -> None:
        self._pan_timer.stop()
        if self._pan_source is None:
            return
        for canvas in self._markers:
            if canvas is not self._pan_source:
                self._shift_scene(canvas, 0, 0)
        self._pan_source = None

    def _cursor_moved(self, point: QgsPointXY) -> None:
        self._cursor = (self.sender(), point)
        if not self._cursor_timer.isActive():
            self._cursor_timer.start()

    def _follow_cursor(self) -> None:
        source, point = self._cursor
        for canvas, marker in self._markers.items():
            visible = canvas is not source and canvas.mapSettings().destinationCrs() == source.mapSettings().destinationCrs()
            if visible:
                marker.setCenter(point)
            marker.setVisible(visible)
