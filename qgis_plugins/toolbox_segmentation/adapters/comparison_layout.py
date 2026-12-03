"""Central canvas splits, preserving the QGIS main canvas and its original host."""

from qgis.core import QgsProject
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QHBoxLayout, QSizePolicy, QSplitter, QStackedWidget, QWidget


class ComparisonLayout:
    def __init__(self, primary, window):
        self.primary = primary
        self.window = window
        self.root = primary
        self.host = primary.parentWidget()
        self.column = None

    def _replace_root(self, widget):
        old = self.root
        host = self.host
        if isinstance(host, QStackedWidget):
            index = host.indexOf(old)
            current = host.currentWidget() is old
            host.removeWidget(old)
            host.insertWidget(index, widget)
            if current:
                host.setCurrentWidget(widget)
        elif self.window.centralWidget() is old:
            self.window.takeCentralWidget()
            self.window.setCentralWidget(widget)
        else:
            host.layout().replaceWidget(old, widget)
        self.root = widget
        widget.show()

    def add(self, widget):
        if self.column is None:
            container = QWidget()
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            left = QWidget(container)
            left.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            left_layout = QHBoxLayout(left)
            left_layout.setContentsMargins(0, 0, 0, 0)
            self.column = QSplitter(Qt.Orientation.Vertical, container)
            self.column.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            self.column.setChildrenCollapsible(False)
            self.column.splitterMoved.connect(lambda *_: QgsProject.instance().setDirty(True))
            layout.addWidget(left, 1)
            layout.addWidget(self.column, 1)
            self._replace_root(container)
            left_layout.addWidget(self.primary)
            self.primary.show()
        self.column.addWidget(widget)
        widget.show()
        self.column.setSizes([1] * self.column.count())

    def remove(self, widget):
        if self.column is None or self.column.indexOf(widget) < 0:
            return
        widget.setParent(None)
        if self.column.count() == 0:
            container = self.root
            self.primary.setParent(None)
            self._replace_root(self.primary)
            self.column = None
            container.deleteLater()

    def snapshot(self, names):
        if self.column is None:
            return ""
        return {
            "orientation": "vertical",
            "sizes": self.column.sizes(),
            "children": [names[self.column.widget(i)] for i in range(self.column.count())],
        }

    def restore(self, tree, widgets):
        def names(node):
            if isinstance(node, str):
                yield node
            elif isinstance(node, dict):
                for child in node.get("children", []):
                    yield from names(child)

        ordered = dict.fromkeys([*names(tree), *widgets])
        for name in ordered:
            if name and name in widgets:
                self.add(widgets[name])
        if self.column is not None and isinstance(tree, dict):
            sizes = tree.get("sizes", [])
            if tree.get("orientation") == "vertical" and len(sizes) == self.column.count():
                self.column.setSizes(sizes)
