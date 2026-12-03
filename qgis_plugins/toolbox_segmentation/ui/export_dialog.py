"""Settings for exporting the confirmed segmentation Mask."""

from pathlib import Path

from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLineEdit, QMessageBox, QPushButton,
)


class ExportDialog(QDialog):
    def __init__(self, parent, stem, vector_formats, directory, settings=None, *, label_count=0):
        super().__init__(parent)
        settings = settings or {}
        self.label_count = label_count
        self.setWindowTitle("导出分割结果")
        form = QFormLayout(self)
        self.folder = QLineEdit(settings.get("directory") or directory)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        location = QHBoxLayout()
        location.addWidget(self.folder)
        location.addWidget(browse)
        form.addRow("输出目录", location)
        self.name = QLineEdit(settings.get("stem") or stem)
        form.addRow("文件名", self.name)

        self.raster_enabled = QCheckBox("栅格 Mask")
        self.raster_enabled.setChecked(settings.get("raster_enabled", True))
        self.raster_format = QComboBox()
        for name, suffix in (("GeoTIFF", ".tif"), ("PNG", ".png"), ("BMP", ".bmp")):
            self.raster_format.addItem(name, suffix)
        form.addRow(self.raster_enabled, self.raster_format)
        self.raster_enabled.toggled.connect(self.raster_format.setEnabled)
        self.raster_format.setEnabled(self.raster_enabled.isChecked())
        raster_index = self.raster_format.findData(settings.get("raster_format"))
        if raster_index >= 0:
            self.raster_format.setCurrentIndex(raster_index)

        self.split_masks = QCheckBox("另按标签分别导出 Mask")
        self.split_masks.setToolTip("按标签顺序在文件名末尾添加 1、2、3…，每张 Mask 的像素值为 0 或 1")
        self.split_masks.setChecked(settings.get("split_masks", False))
        self.split_masks.setEnabled(self.raster_enabled.isChecked() and self.label_count > 0)
        self.raster_enabled.toggled.connect(
            lambda enabled: self.split_masks.setEnabled(enabled and self.label_count > 0)
        )
        form.addRow(self.split_masks)

        self.vector_enabled = QCheckBox("矢量 / 数据集" if vector_formats else "训练数据集")
        self.vector_format = QComboBox()
        for name, data in vector_formats.items():
            self.vector_format.addItem(name, data)
        for fmt in ("COCO", "YOLO", "VOC"):
            self.vector_format.addItem(fmt, (fmt.lower(), None))
        self.vector_enabled.setChecked(settings.get("vector_enabled", False))
        for index in range(self.vector_format.count()):
            if self.vector_format.itemData(index)[0] == settings.get("vector_format"):
                self.vector_format.setCurrentIndex(index)
                break
        form.addRow(self.vector_enabled, self.vector_format)
        self.tolerance = QDoubleSpinBox()
        self.tolerance.setRange(0, 20)
        self.tolerance.setDecimals(2)
        self.tolerance.setSuffix(" 像素")
        self.tolerance.setValue(settings.get("tolerance", 0.0))
        form.addRow("矢量简化容差", self.tolerance)
        form.setRowVisible(self.tolerance, bool(vector_formats))
        self.vector_enabled.toggled.connect(self._sync_vector)
        self.vector_format.currentIndexChanged.connect(self._sync_vector)
        self._sync_vector()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("导出")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    @property
    def directory(self):
        return Path(self.folder.text().strip()).expanduser()

    @property
    def stem(self):
        return self.name.text().strip()

    def _browse(self):
        directory = QFileDialog.getExistingDirectory(self, "选择输出目录", str(self.directory))
        if directory:
            self.folder.setText(directory)

    def _sync_vector(self):
        enabled = self.vector_enabled.isChecked()
        self.vector_format.setEnabled(enabled)
        self.tolerance.setEnabled(enabled and self.vector_format.currentData()[1] is not None)

    def outputs(self):
        raster = self.directory / (self.stem + self.raster_format.currentData()) if self.raster_enabled.isChecked() else None
        driver, suffix = self.vector_format.currentData()
        vector = self.directory / (self.stem + suffix) if self.vector_enabled.isChecked() and suffix else None
        dataset = driver if self.vector_enabled.isChecked() and not suffix else None
        return raster, vector, driver, self.tolerance.value(), dataset

    def split_mask_paths(self):
        if not self.raster_enabled.isChecked() or not self.split_masks.isChecked():
            return []
        suffix = self.raster_format.currentData()
        return [self.directory / f"{self.stem}{i}{suffix}" for i in range(1, self.label_count + 1)]

    def settings(self):
        return {
            "directory": str(self.directory.absolute()),
            "stem": self.stem,
            "raster_enabled": self.raster_enabled.isChecked(),
            "raster_format": self.raster_format.currentData(),
            "split_masks": self.split_masks.isChecked(),
            "vector_enabled": self.vector_enabled.isChecked(),
            "vector_format": self.vector_format.currentData()[0],
            "tolerance": self.tolerance.value(),
        }

    def accept(self):
        if not self.folder.text().strip() or not self.stem or self.stem in (".", "..") or any(
            character in self.stem for character in '<>:"/\\|?*'
        ):
            QMessageBox.warning(self, "导出分割结果", "请输入输出目录和有效的文件名。")
            return
        raster, vector, _, _, dataset = self.outputs()
        masks = [raster, *self.split_mask_paths()] if raster else []
        paths = masks + ([vector] if vector else [])
        if dataset:
            paths.append(self.directory / f"{self.stem}_{dataset}")
        if not paths:
            QMessageBox.warning(self, "导出分割结果", "请至少选择一项导出内容。")
            return
        paths.extend(path.with_name(path.name + ".labels.json") for path in masks if path.suffix in (".png", ".bmp"))
        if any(path.exists() for path in paths):
            if QMessageBox.question(self, "覆盖导出结果", "输出位置已有同名成果，是否继续？") != QMessageBox.StandardButton.Yes:
                return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "导出分割结果", f"无法创建输出目录：{exc}")
            return
        super().accept()
