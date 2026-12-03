"""Temporary QGIS raster layer over the current Mask selection."""

from __future__ import annotations

from uuid import uuid4

import numpy as np
from osgeo import gdal
from qgis.core import QgsPalettedRasterRenderer, QgsRasterLayer

from ..core.burn import window_geotransform
from .mask_cache import vsi_unlink
from .project_store import ROLE_PREVIEW, ROLE_PROPERTY
from .qt_utils import is_alive


class PreviewLayer:
    """Keep a stable legend entry and allocate only the current pixel window."""

    def __init__(self, cache, opacity: float = 1.0) -> None:
        self._opacity = opacity
        self._geotransform = cache.geotransform
        self._projection = cache.crs_wkt
        self._empty_path = self._write(np.zeros((1, 1), dtype=np.uint8), 0, 0)
        self._path = self._empty_path
        self.layer = QgsRasterLayer(self._path, "预览Mask", "gdal")
        self.layer.setCustomProperty(ROLE_PROPERTY, ROLE_PREVIEW)

    def _write(self, pixels: np.ndarray, x: int, y: int) -> str:
        path = f"/vsimem/toolbox_seg_preview_{uuid4().hex}.tif"
        height, width = pixels.shape
        dataset = gdal.GetDriverByName("GTiff").Create(path, width, height, 1, gdal.GDT_Byte)
        try:
            if dataset is None:
                raise RuntimeError("无法创建预览Mask")
            dataset.SetGeoTransform(window_geotransform(self._geotransform, x, y))
            dataset.SetProjection(self._projection)
            band = dataset.GetRasterBand(1)
            band.SetNoDataValue(0)
            # 让 QGIS 在加载空预览时也能直接创建调色板渲染器。
            palette = gdal.ColorTable()
            palette.SetColorEntry(0, (0, 0, 0, 255))
            palette.SetColorEntry(1, (255, 255, 255, 255))
            band.SetRasterColorTable(palette)
            if band.WriteArray(pixels) != 0:
                raise RuntimeError("无法写入预览Mask")
            dataset.FlushCache()
        except Exception:
            dataset = None
            vsi_unlink(path)
            raise
        return path

    def _set_source(self, path: str) -> None:
        previous = self._path
        self.layer.setDataSource(path, self.layer.name(), "gdal")
        self._path = path
        if previous != self._empty_path:
            vsi_unlink(previous)

    def show(self, pixels: np.ndarray, bbox: tuple[int, int, int, int], color) -> None:
        """Display a binary window with a transparent background."""
        if not np.any(pixels):
            self.clear()
            return
        self._set_source(self._write(np.asarray(pixels, dtype=np.uint8), bbox[0], bbox[1]))
        self.set_color(color)

    def set_color(self, color) -> None:
        if self._path == self._empty_path:
            return
        provider = self.layer.dataProvider()
        classes = [QgsPalettedRasterRenderer.Class(1, color, "预览选区")]
        renderer = QgsPalettedRasterRenderer(provider, 1, classes)
        renderer.setOpacity(self._opacity)
        self.layer.setRenderer(renderer)
        self.layer.triggerRepaint()

    def set_opacity(self, opacity: float) -> None:
        self._opacity = opacity
        renderer = self.layer.renderer()
        if renderer is not None:
            renderer.setOpacity(opacity)
            self.layer.triggerRepaint()

    def clear(self) -> None:
        if is_alive(self.layer) and self._path != self._empty_path:
            self._set_source(self._empty_path)
            self.layer.triggerRepaint()

    def dispose(self) -> None:
        vsi_unlink(self._path)
        if self._path != self._empty_path:
            vsi_unlink(self._empty_path)
