"""Phase 6：双窗并排对照 + 同步（方案 §0.3 的"上限 2 窗"）。

实现方式：把**第二个** ``QgsMapCanvas`` 放进一个右侧 ``QgsDockWidget``，
与 QGIS 主画布左右并排；两个画布各自独立渲染（Phase 0 已实测：按窗口设置图层集与
样式覆盖可行），用 :class:`CanvasSynchronizer` 同步**平移/缩放/光标**。

同步要点（Phase 0 实测结论）：

* 只连 ``extentsChanged``，并在回调里加**重入保护**——否则两个画布会互相触发成死循环；
* 光标同步用 ``QgsVertexMarker``，各自画在自己的画布上（不用共享对象）；
* 断开时必须成对断开，否则画布销毁后再触发信号会报"对象已删除"。
"""

from __future__ import annotations

from qgis.core import QgsPointXY
from qgis.gui import QgsMapCanvas, QgsVertexMarker
from qgis.PyQt.QtCore import QObject, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QDialog, QVBoxLayout, QWidget, QCheckBox, QListWidget, QListWidgetItem

MARKER_COLOR = "#ff8c00"
MAX_WINDOWS = 2  # 方案锁定：多窗口上限 2


def _cross_icon_type() -> int:
    """取 ``QgsVertexMarker.ICON_CROSS``（不同版本暴露位置不同，做兼容）。"""
    for candidate in (
        getattr(getattr(QgsVertexMarker, "IconType", None), "ICON_CROSS", None),
        getattr(QgsVertexMarker, "ICON_CROSS", None),
    ):
        if candidate is not None:
            try:
                return int(candidate)
            except (TypeError, ValueError):
                continue
    return 1  # 兜底：ICON_CROSS 在枚举里的固定值


class CanvasSynchronizer(QObject):
    """两个画布的平移/缩放/光标同步（带重入保护与调用计数，便于测试）。"""

    def __init__(self, primary: QgsMapCanvas, secondary: QgsMapCanvas) -> None:
        super().__init__()
        self.primary = primary
        self.secondary = secondary
        self._syncing = False
        self.sync_extent = True
        self.sync_cursor = True
        self.extent_syncs = 0
        self.cursor_syncs = 0
        self._primary_marker = QgsVertexMarker(primary)
        self._secondary_marker = QgsVertexMarker(secondary)
        for marker in (self._primary_marker, self._secondary_marker):
            marker.setColor(QColor(MARKER_COLOR))  # 注意：要 QColor，不能传字符串
            marker.setIconSize(9)
            marker.setIconType(_cross_icon_type())
            try:
                marker.setPenWidth(1)
            except (AttributeError, TypeError):  # pragma: no cover - 版本差异
                pass
            marker.setVisible(False)
        primary.extentsChanged.connect(self._on_primary_extent)
        secondary.extentsChanged.connect(self._on_secondary_extent)
        primary.xyCoordinates.connect(self._on_primary_cursor)
        secondary.xyCoordinates.connect(self._on_secondary_cursor)

    # ------------------------------------------------------------------ 平移/缩放
    def _copy_extent(self, source: QgsMapCanvas, target: QgsMapCanvas) -> None:
        if self._syncing or not self.sync_extent:
            return
        self._syncing = True
        try:
            extent = source.extent()
            if target.extent() != extent:
                # 不要传 magnified=True：那会按控件长宽比放大范围，导致两个画布尺度不一致
                target.setExtent(extent)
            self.extent_syncs += 1
        finally:
            self._syncing = False

    def _on_primary_extent(self) -> None:
        self._copy_extent(self.primary, self.secondary)

    def _on_secondary_extent(self) -> None:
        self._copy_extent(self.secondary, self.primary)

    # ------------------------------------------------------------------ 光标
    def _move_marker(self, marker: QgsVertexMarker, point: QgsPointXY) -> None:
        try:
            marker.setCenter(point)
            marker.setVisible(True)
        except RuntimeError:  # pragma: no cover - 画布已销毁
            pass

    def _on_primary_cursor(self, point: QgsPointXY) -> None:
        if not self.sync_cursor:
            return
        self.cursor_syncs += 1
        self._move_marker(self._secondary_marker, point)

    def _on_secondary_cursor(self, point: QgsPointXY) -> None:
        if not self.sync_cursor:
            return
        self.cursor_syncs += 1
        self._move_marker(self._primary_marker, point)

    # ------------------------------------------------------------------ 生命周期
    def detach(self) -> None:
        """成对断开连接（画布销毁前必须调用）。"""
        for signal, slot in (
            (self.primary.extentsChanged, self._on_primary_extent),
            (self.secondary.extentsChanged, self._on_secondary_extent),
            (self.primary.xyCoordinates, self._on_primary_cursor),
            (self.secondary.xyCoordinates, self._on_secondary_cursor),
        ):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):  # pragma: no cover - 已断开/已销毁
                pass
        for marker in (self._primary_marker, self._secondary_marker):
            try:
                marker.setVisible(False)
            except RuntimeError:  # pragma: no cover
                pass


class DualViewWindow(QDialog):
    """**独立窗口**里的第二个画布（与主画布图层集/CRS 一致，并同步平移/缩放/光标）。

    与桌面版一致：并排对照是**弹出一个单独窗口**，而不是在侧边栏里塞一个 Dock
    （真机反馈：Dock 太窄，对照不实用）。
    """

    closed = pyqtSignal()
    canvasActivated = pyqtSignal(object)

    def __init__(self, primary: QgsMapCanvas, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ToolboxSegmentationDualView")
        self.setWindowTitle("图像分割 · 并排对照")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.resize(760, 580)
        self.primary = primary
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.canvas = QgsMapCanvas(container)
        self.canvas.setObjectName("ToolboxSegmentationSecondaryCanvas")
        layout.addWidget(self.canvas)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)
        self.synchronizer = CanvasSynchronizer(primary, self.canvas)
        self.canvas.installEventFilter(self)
        self.sync_view = QCheckBox("同步视图范围", self)
        self.sync_view.setChecked(True)
        self.sync_view.toggled.connect(lambda value: setattr(self.synchronizer, "sync_extent", value))
        self.sync_cursor = QCheckBox("同步光标", self)
        self.sync_cursor.setChecked(True)
        self.sync_cursor.toggled.connect(lambda value: setattr(self.synchronizer, "sync_cursor", value))
        outer.insertWidget(0, self.sync_view)
        outer.insertWidget(1, self.sync_cursor)
        self.independent_layers = QCheckBox("独立选择图层（包括主窗口隐藏图层）", self)
        self.independent_layers.toggled.connect(lambda _: self.mirror_layers())
        outer.insertWidget(2, self.independent_layers)
        self.layer_list = QListWidget(self)
        self.layer_list.setMaximumHeight(130)
        self.layer_list.itemChanged.connect(self._apply_layers)
        outer.insertWidget(3, self.layer_list)
        self.hidden_layers = set()
        self.mirror_layers()
        self._layers_hook_connected = False
        self._connect_primary_layers()

    def show_window(self) -> None:
        """显示并置前（"自动弹出一个窗口"）。"""
        self.show()
        self.raise_()
        self.activateWindow()
        self.mirror_layers()

    # ------------------------------------------------------------------ 图层镜像
    def eventFilter(self, watched, event):
        from qgis.PyQt.QtCore import QEvent
        if watched in (self.canvas, self.primary) and event.type() == QEvent.Type.MouseButtonPress:
            self.canvasActivated.emit(watched)
        return False

    def _source_layers(self):
        if self.independent_layers.isChecked():
            from qgis.core import QgsProject
            return list(QgsProject.instance().layerTreeRoot().layerOrder())
        return list(self.primary.layers())

    def _apply_layers(self):
        self.hidden_layers = {self.layer_list.item(i).data(Qt.ItemDataRole.UserRole)
                              for i in range(self.layer_list.count())
                              if self.layer_list.item(i).checkState() != Qt.CheckState.Checked}
        self.canvas.setLayers([layer for layer in self._source_layers() if layer.id() not in self.hidden_layers])
        self.canvas.refresh()

    def mirror_layers(self):
        """保留第二窗独立的可见性选择。"""
        self.canvas.setDestinationCrs(self.primary.mapSettings().destinationCrs())
        self.layer_list.blockSignals(True)
        self.layer_list.clear()
        for layer in self._source_layers():
            item = QListWidgetItem(layer.name(), self.layer_list)
            item.setData(Qt.ItemDataRole.UserRole, layer.id())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked if layer.id() in self.hidden_layers else Qt.CheckState.Checked)
        self.layer_list.blockSignals(False)
        self.canvas.setLayerStyleOverrides(dict(self.primary.layerStyleOverrides()))
        self._apply_layers()
        if self.synchronizer.sync_extent:
            self.canvas.setExtent(self.primary.extent())

    def _connect_primary_layers(self) -> None:
        if self._layers_hook_connected:
            return
        try:
            self.primary.layersChanged.connect(self.mirror_layers)
            self._layers_hook_connected = True
        except (AttributeError, TypeError):  # pragma: no cover - 老版本
            pass

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        self.detach()
        self.closed.emit()
        super().closeEvent(event)

    def detach(self) -> None:
        """断开同步与图层镜像（窗口关闭/插件卸载时调用）。"""
        self.synchronizer.detach()
        if self._layers_hook_connected:
            try:
                self.primary.layersChanged.disconnect(self.mirror_layers)
            except (TypeError, RuntimeError):  # pragma: no cover
                pass
            self._layers_hook_connected = False


#: 兼容旧名字（Phase 6 时它是 Dock，Phase 7 改成独立窗口）
DualView = DualViewWindow
