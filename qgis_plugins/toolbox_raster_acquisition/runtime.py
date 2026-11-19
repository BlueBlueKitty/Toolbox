"""QGIS task, settings and map capture adapters owned by this plugin."""
from pathlib import Path
from qgis.PyQt.QtCore import QSettings, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QMessageBox
from qgis.core import (QgsTask, QgsApplication, QgsGeometry, QgsPointXY,
                       QgsRectangle, QgsWkbTypes)
from qgis.gui import QgsMapTool, QgsRubberBand


def settings(name):
    folder = Path.home()/".toolbox"
    folder.mkdir(exist_ok=True)
    return QSettings(str(folder/f"qgis_{name}.ini"), QSettings.Format.IniFormat)


class Task(QgsTask):
    """Only immutable inputs and worker-owned GDAL handles cross thread boundaries."""
    progressDetail = pyqtSignal(float,str)

    def report_progress(self,value,message=""):
        """Negative progress means the server has not supplied a total size."""
        if value>=0:self.setProgress(value)
        self.progressDetail.emit(value,message)

    def __init__(self, title, work, callback, cleanup=None):
        super().__init__(title, QgsTask.Flag.CanCancel)
        self.work, self.callback, self.result, self.error = work, callback, None, None
        self.cleanup=cleanup

    def run(self):
        try:
            self.result = self.work(self.isCanceled, self.report_progress)
            return not self.isCanceled()
        except Exception as exc:
            self.error = str(exc)
            return False

    def finished(self, success):
        try:
            if self.callback is not None:
                self.callback(self.result if success else None,
                              "已取消" if self.isCanceled() else self.error)
        finally:
            if self.cleanup is not None:self.cleanup()


class Capture(QgsMapTool):
    """Rectangle by drag; polyline by left clicks and right-click completion."""
    captured = pyqtSignal(object)

    def __init__(self, canvas, line=False):
        super().__init__(canvas)
        self.line, self.points = line, []
        self.band = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.LineGeometry if line
                                  else QgsWkbTypes.GeometryType.PolygonGeometry)
        self.band.setColor(QColor(240, 90, 30, 100)); self.band.setWidth(2)

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            if self.line and len(self.points) >= 2:
                self.captured.emit(QgsGeometry.fromPolylineXY(self.points))
            self.reset()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            point = self.toMapCoordinates(event.pos())
            self.points.append(point) if self.line else setattr(self, "points", [point])

    def canvasMoveEvent(self, event):
        if not self.points:
            return
        point = self.toMapCoordinates(event.pos())
        geometry = (QgsGeometry.fromPolylineXY(self.points+[point]) if self.line else
                    QgsGeometry.fromRect(QgsRectangle(self.points[0], point)))
        self.band.setToGeometry(geometry)

    def canvasReleaseEvent(self, event):
        if not self.line and self.points and event.button() == Qt.MouseButton.LeftButton:
            rect = QgsRectangle(self.points[0], self.toMapCoordinates(event.pos()))
            if rect.width() > 0 and rect.height() > 0:
                self.captured.emit(QgsGeometry.fromRect(rect))
            self.reset()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.reset()

    def reset(self):
        self.points = []
        self.band.reset(QgsWkbTypes.GeometryType.LineGeometry if self.line else
                        QgsWkbTypes.GeometryType.PolygonGeometry)

    def deactivate(self):
        self.reset()
        super().deactivate()

    def dispose(self):
        self.reset()
        self.canvas().scene().removeItem(self.band)
