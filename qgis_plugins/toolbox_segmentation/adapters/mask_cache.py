"""Mask 图层：内存 numpy 数组 ↔ ``/vsimem`` GeoTIFF 上的 ``QgsRasterLayer``。

设计（方案 §2.1 / §2.4）：

* ``mask``（``uint16[H, W]``）是**唯一权威数据**，所有算法只改它；
* ``QgsRasterLayer`` 只是它的"表现层"：调色板渲染、可被 QGIS 正常绘制/导出；
* 交互期间按**脏矩形**批量 ``writeBlock``（节流），抬起/确认/保存时强制 flush；
* 保存工程或自动保存时用 GDAL 把数据集写入分割结果文件夹中的 ``mask.tif``（**不 commit 图层编辑**，
  因此不会清空撤销历史）。
"""

from __future__ import annotations

import itertools
from typing import Iterable

import numpy as np
from osgeo import gdal, osr
from qgis.core import (
    QgsPalettedRasterRenderer,
    QgsRasterBlock,
    QgsRasterLayer,
)
from qgis.PyQt.QtGui import QColor

from ..core.mask_ops import ensure_mask_shape
from ..core.models import LabelClass, MaskPatch
from ..core.project_io import pixel_geotransform
from .qt_utils import is_alive

_VSIMEM_COUNTER = itertools.count(1)


def _transparent() -> QColor:
    return QColor(0, 0, 0, 0)


def _layer_geotransform(layer) -> tuple[float, float, float, float, float, float]:
    """从已有栅格图层推出仿射变换（用于接管）。"""
    extent = layer.dataProvider().extent()
    res_x = float(layer.rasterUnitsPerPixelX() or 1.0)
    res_y = float(layer.rasterUnitsPerPixelY() or 1.0)
    return (extent.xMinimum(), res_x, 0.0, extent.yMaximum(), 0.0, -res_y)


def _read_layer_mask(layer, width: int, height: int) -> np.ndarray:
    """读回已有 Mask 图层的像素（接管时用）。"""
    provider = layer.dataProvider()
    block = provider.block(1, layer.extent(), int(width), int(height))
    if block is None or not block.isValid():
        raise RuntimeError("读取已有分割Mask像素失败")
    array = np.frombuffer(block.data(), dtype=np.uint16).copy()
    return array.reshape(int(height), int(width))


def vsi_unlink(path: str) -> None:
    """删除虚拟文件系统里的文件；不存在时静默通过。

    **必须**先判断存在性：真实 QGIS 启动时会调用 ``gdal.UseExceptions()``，
    此后 ``gdal.Unlink()`` 对不存在的路径会抛 ``RuntimeError: unknown error occurred``，
    而不是像默认模式那样只返回错误码。
    """
    try:
        if gdal.VSIStatL(path) is None:
            return
    except Exception:  # pragma: no cover - 老版本 GDAL
        pass
    try:
        gdal.Unlink(path)
    except Exception:  # pragma: no cover - 文件已被删/无权限
        pass


class MaskCache:
    """Mask 的内存权威副本 + 对应的 QGIS 栅格图层。"""

    def __init__(
        self,
        width: int,
        height: int,
        geotransform: tuple[float, float, float, float, float, float] | None = None,
        crs_wkt: str | None = None,
        *,
        name: str = "分割Mask",
        mask: np.ndarray | None = None,
        dataset_path: str | None = None,
    ) -> None:
        self.width = int(width)
        self.height = int(height)
        self.geotransform = tuple(geotransform or pixel_geotransform(self.height))
        self.crs_wkt = crs_wkt or self._default_crs_wkt()
        self._mask = ensure_mask_shape(mask, self.height, self.width)
        self._dirty: list[tuple[int, int, int, int]] = []
        self._labels: list[LabelClass] = []
        self._path = dataset_path or f"/vsimem/toolbox_seg_mask_{next(_VSIMEM_COUNTER)}.tif"
        self._dataset = self._create_dataset()
        self.layer = QgsRasterLayer(self._path, name, "gdal")
        if not self.layer.isValid():
            raise RuntimeError(f"无法创建 Mask 图层: {self._path}")
        self.layer.setCustomProperty("toolbox_segmentation/role", "mask")
        self.set_labels([])

    # ------------------------------------------------------------------ 构造
    @classmethod
    def adopt(cls, layer) -> "MaskCache":
        """接管工程里已存在的「分割Mask」图层（插件重载/重开工程时不会重复建层）。

        复用原图层与其 ``/vsimem`` 数据集（同一进程内重载后数据源仍然有效）；
        数据源不可写时抛 ``RuntimeError``，由调用方删掉该图层后重建。
        """
        if layer is None or not layer.isValid():
            raise RuntimeError("已有的分割Mask图层无效")
        width = int(layer.width())
        height = int(layer.height())
        if width <= 0 or height <= 0:
            raise RuntimeError("已有的分割Mask图层尺寸异常")
        source = str(layer.source())
        try:
            dataset = gdal.Open(source, gdal.GA_Update)
        except Exception as exc:
            raise RuntimeError(f"打开已有分割Mask数据源失败：{exc}") from exc
        if dataset is None:
            raise RuntimeError("已有分割Mask数据源不可写（可能已重启 QGIS）")

        instance = cls.__new__(cls)
        instance.width = width
        instance.height = height
        instance.geotransform = _layer_geotransform(layer)
        crs = layer.crs()
        instance.crs_wkt = crs.toWkt() if crs.isValid() else None
        instance._mask = _read_layer_mask(layer, width, height)
        instance._dirty = []
        instance._labels = []
        instance._path = source
        instance._dataset = dataset
        instance.layer = layer
        layer.setCustomProperty("toolbox_segmentation/role", "mask")
        instance.set_labels([])
        return instance

    @staticmethod
    def _default_crs_wkt() -> str:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(3857)
        return srs.ExportToWkt()

    def _create_dataset(self):
        """创建"可编辑"的内存 Mask 数据集。

        **不能加 TILED=YES**：Phase 1 实测发现 QGIS 的 GDAL provider 对 tiled GeoTIFF
        会直接让 ``setEditable(True)`` / ``writeBlock()`` 返回 False（写入静默丢弃）。
        已保存的 ``mask.tif`` 仍然可以用 tiled+压缩（那份只读，见 project_io.write_mask_tif）。
        """
        vsi_unlink(self._path)
        dataset = gdal.GetDriverByName("GTiff").Create(
            self._path,
            self.width,
            self.height,
            1,
            gdal.GDT_UInt16,
            options=["COMPRESS=NONE", "BIGTIFF=IF_SAFER"],
        )
        if dataset is None:
            raise RuntimeError(f"无法创建内存 Mask 数据集: {self._path}")
        dataset.SetGeoTransform([float(value) for value in self.geotransform])
        dataset.SetProjection(self.crs_wkt)
        band = dataset.GetRasterBand(1)
        band.SetNoDataValue(0)
        band.WriteArray(self._mask)
        band.FlushCache()
        dataset.FlushCache()
        return dataset

    # ------------------------------------------------------------------ 属性
    @property
    def mask(self) -> np.ndarray:
        """权威 Mask 数组（不要直接改，请用 :meth:`apply_patch`）。"""
        return self._mask

    @property
    def provider(self):
        return self.layer.dataProvider()

    def is_alive(self) -> bool:
        """图层是否仍然存在（工程被清空/图层被删后会失效）。"""
        return is_alive(self.layer)

    def layer_id(self) -> str:
        """图层 id；图层已销毁时返回空串。"""
        if not self.is_alive():
            return ""
        try:
            return self.layer.id()
        except RuntimeError:
            return ""

    # ------------------------------------------------------------------ 数据
    def set_mask(self, mask: np.ndarray) -> None:
        """整幅替换（加载工程/导入 Mask 时用），并立即写回图层。"""
        self._mask = ensure_mask_shape(mask, self.height, self.width)
        self.mark_all_dirty()
        self.flush()

    def apply_patch(self, bbox: tuple[int, int, int, int], patch: np.ndarray | None) -> None:
        """写一小块像素进内存 Mask 并标脏（不立即写图层）。"""
        x, y, width, height = (int(value) for value in bbox)
        if width <= 0 or height <= 0:
            return
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + width)
        y1 = min(self.height, y + height)
        if x1 <= x0 or y1 <= y0:
            return
        if patch is None:
            self._mask[y0:y1, x0:x1] = 0
        else:
            source = np.asarray(patch)
            # 补丁可能比可见范围大（几何超出图像），按交集裁剪
            dx0 = x0 - x
            dy0 = y0 - y
            self._mask[y0:y1, x0:x1] = source[dy0:dy0 + (y1 - y0), dx0:dx0 + (x1 - x0)]
        self._dirty.append((x0, y0, x1 - x0, y1 - y0))

    def apply_patches(self, patches: Iterable[MaskPatch]) -> None:
        for patch in patches:
            if patch is None or patch.is_empty():
                continue
            self.apply_patch(patch.bbox, patch.after)

    def mark_all_dirty(self) -> None:
        self._dirty.append((0, 0, self.width, self.height))

    # ------------------------------------------------------------------ 刷新
    def _merged_dirty(self, limit: int = 24) -> list[tuple[int, int, int, int]]:
        """把脏矩形合并成少量大矩形（相交的合并，超过 limit 时并入公共包围盒）。"""
        rectangles = [rect for rect in self._dirty if rect[2] > 0 and rect[3] > 0]
        self._dirty.clear()
        if not rectangles:
            return []
        merged: list[tuple[int, int, int, int]] = []
        for rect in rectangles:
            x, y, w, h = rect
            placed = False
            for index, (mx, my, mw, mh) in enumerate(merged):
                if not (x + w <= mx or mx + mw <= x or y + h <= my or my + mh <= y):
                    new_x, new_y = min(x, mx), min(y, my)
                    new_x1 = max(x + w, mx + mw)
                    new_y1 = max(y + h, my + mh)
                    merged[index] = (new_x, new_y, new_x1 - new_x, new_y1 - new_y)
                    placed = True
                    break
            if not placed:
                merged.append(rect)
        if len(merged) > limit:  # 合并过多时退回一个公共包围盒
            x0 = min(rect[0] for rect in merged)
            y0 = min(rect[1] for rect in merged)
            x1 = max(rect[0] + rect[2] for rect in merged)
            y1 = max(rect[1] + rect[3] for rect in merged)
            merged = [(x0, y0, x1 - x0, y1 - y0)]
        return merged

    def flush(self, *, repaint: bool = True) -> int:
        """把脏矩形写进栅格数据集并触发重绘；返回写入的矩形数。"""
        rectangles = self._merged_dirty()
        if not rectangles or not self.is_alive():
            return 0
        provider = self.provider
        if provider is None:
            return 0
        provider.setEditable(True)
        try:
            for x, y, width, height in rectangles:
                block = QgsRasterBlock(provider.dataType(1), width, height)
                window = np.ascontiguousarray(self._mask[y:y + height, x:x + width])
                block.setData(window.tobytes())
                provider.writeBlock(block, 1, x, y)
        finally:
            provider.setEditable(False)
        if repaint:
            self.layer.triggerRepaint()
        return len(rectangles)

    # ------------------------------------------------------------------ 渲染
    def set_labels(self, labels: list[LabelClass]) -> None:
        """按标签表刷新调色板渲染器。

        两个刻意的选择（Phase 1 实测）：

        * **不调用** ``renderer.setNodataColor()``：Mask 的 Nodata 就是背景值 0，
          一旦设置 nodata 颜色，背景会变成不透明色，挡住底图；
        * Mask 中已存在但标签表里没有的值（删过标签）单独加入调色板并显示为中性灰，
          与桌面版行为一致。
        """
        self._labels = list(labels)
        if not self.is_alive():
            return
        classes = [QgsPalettedRasterRenderer.Class(0, _transparent(), "背景")]
        known: set[int] = set()
        for label in labels:
            color = QColor(str(label.color))
            if not color.isValid():
                continue
            known.add(int(label.id))
            if not getattr(label, "visible", True):
                color = _transparent()
            classes.append(
                QgsPalettedRasterRenderer.Class(int(label.id), color, str(label.name))
            )
        unknown_color = QColor("#94a3b8")
        for value in self._unknown_values(known):
            classes.append(
                QgsPalettedRasterRenderer.Class(int(value), unknown_color, f"未定义 {value}")
            )
        renderer = QgsPalettedRasterRenderer(self.provider, 1, classes)
        self.layer.setRenderer(renderer)
        self.layer.triggerRepaint()

    def unknown_values(self) -> list[int]:
        """Mask 里存在、但标签表里没有定义的值（删过标签后会出现）。

        这些值在调色板里显示为中性灰，**不会被悄悄改写**——像素是权威数据。
        """
        present = {int(value) for value in np.unique(self._mask)}
        present.discard(0)
        return sorted(present - {label.id for label in self._labels})

    def _unknown_values(self, known: set[int]) -> list[int]:
        """Mask 中出现、但给定集合里没有的像素值（排除背景 0）。"""
        if self._mask.size == 0:
            return []
        present = {int(value) for value in np.unique(self._mask)}
        present.discard(0)
        return sorted(present - known)

    def set_opacity(self, opacity: float) -> None:
        if not self.is_alive():
            return
        self.layer.setOpacity(max(0.0, min(1.0, float(opacity))))

    # ------------------------------------------------------------------ 持久化
    def save_to(self, path: str) -> str:
        """把当前 Mask 落盘为GeoTIFF 文件（原子写）。"""
        from ..core.project_io import write_mask_tif

        return write_mask_tif(
            path, self._mask, self.geotransform, self.crs_wkt, compress=True
        )

    def dispose(self) -> None:
        """释放内存数据集（插件卸载/关闭工程时调用，避免 ``/vsimem`` 残留）。"""
        try:
            self._dataset = None
        except Exception:  # pragma: no cover
            pass
        vsi_unlink(self._path)

    def reload_from_disk(self, path: str) -> None:
        """从磁盘读取 Mask 覆盖当前内容（打开工程用）。"""
        from ..core.project_io import read_mask_tif

        mask, metadata = read_mask_tif(path)
        geotransform = metadata.get("geotransform")
        self._mask = ensure_mask_shape(mask, self.height, self.width)
        if geotransform:
            self.geotransform = tuple(geotransform)
            self._dataset.SetGeoTransform([float(value) for value in self.geotransform])
        self.mark_all_dirty()
        self.flush()
