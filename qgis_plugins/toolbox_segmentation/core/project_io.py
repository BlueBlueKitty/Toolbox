"""工程持久化：Mask 文件（GeoTIFF）、标签表与状态 JSON。

QGIS 侧的插件状态存在 ``QgsProject`` 自定义属性里（adapters/project_store.py 负责），
本模块只处理**与 Qt 无关**的那部分：分割结果文件路径约定、Mask 的读写、状态 JSON 的原子写入。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from osgeo import gdal, osr

from .mask_io import label_rgba

SIDECAR_SUFFIX = "_segmentation"
MASK_FILE_NAME = "mask.tif"
LABELS_FILE_NAME = "labels.json"
AUTOSAVE_FILE_NAME = "state.autosave"
STATE_ENTRY_KEY = "toolbox_segmentation"


def sidecar_dir(project_home: str, project_name: str) -> str:
    """分割结果文件夹：``<工程目录>/<工程名>_segmentation/``。"""
    name = Path(project_name).stem or "toolbox"
    return str(Path(project_home) / f"{name}{SIDECAR_SUFFIX}")


def sidecar_paths(project_home: str, project_name: str) -> dict[str, str]:
    """一次性给出所有分割结果文件路径。"""
    base = Path(sidecar_dir(project_home, project_name))
    return {
        "dir": str(base),
        "mask": str(base / MASK_FILE_NAME),
        "labels": str(base / LABELS_FILE_NAME),
        "autosave": str(base / AUTOSAVE_FILE_NAME),
    }


def ensure_sidecar_dir(project_home: str, project_name: str) -> str:
    """创建分割结果文件夹并返回路径。"""
    path = Path(sidecar_dir(project_home, project_name))
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def write_mask_tif(
    path: str | os.PathLike[str],
    mask: np.ndarray,
    geotransform: tuple[float, float, float, float, float, float] | None = None,
    crs_wkt: str | None = None,
    *,
    compress: bool = True,
    labels=(),
) -> str:
    """把 Mask 写成单波段 uint16 GeoTIFF（tiled + DEFLATE，Nodata=0）。"""
    mask = np.asarray(mask, dtype=np.uint16)
    height, width = mask.shape
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Stage beside the destination so replacement stays on the same filesystem.
    with tempfile.TemporaryDirectory(prefix=".mask-export-", dir=destination.parent) as staging:
        temporary = Path(staging) / destination.name
        driver = gdal.GetDriverByName("GTiff")
        options = ["TILED=YES", "BIGTIFF=IF_SAFER", "NUM_THREADS=ALL_CPUS"]
        if compress:
            options += ["COMPRESS=DEFLATE", "PREDICTOR=2"]
        dataset = driver.Create(str(temporary), width, height, 1, gdal.GDT_UInt16, options=options)
        if dataset is None:
            raise RuntimeError(f"无法创建 Mask 文件: {temporary}")
        try:
            if geotransform is not None:
                dataset.SetGeoTransform([float(value) for value in geotransform])
            if crs_wkt:
                dataset.SetProjection(crs_wkt)
            band = dataset.GetRasterBand(1)
            band.SetNoDataValue(0)
            if labels:
                # TIFF 的调色板标签必须在首个瓦片写入前设置。
                palette = gdal.ColorTable()
                palette.SetColorEntry(0, (0, 0, 0, 0))
                colors = {label.id: label.color for label in labels if label.id}
                for value in np.unique(mask):
                    if value:
                        colors.setdefault(int(value), "#94a3b8")
                for value, color in colors.items():
                    palette.SetColorEntry(value, label_rgba(color))
                band.SetRasterColorTable(palette)
            band.WriteArray(mask)
            band.FlushCache()
            dataset.FlushCache()
        finally:
            band = None
            dataset = None
        os.replace(temporary, destination)
    return str(destination)


def read_mask_tif(path: str | os.PathLike[str]) -> tuple[np.ndarray, dict[str, Any]]:
    """读取 Mask GeoTIFF，返回 ``(mask, metadata)``。

    注意：QGIS 启动时会开启 GDAL 异常模式，``gdal.Open`` 可能**抛异常**而不是返回 None，
    因此这里统一转成 ``FileNotFoundError``，调用方只需处理一种失败形式。
    """
    try:
        dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
    except Exception as exc:  # pragma: no cover - 取决于 GDAL 异常模式
        raise FileNotFoundError(f"无法打开 Mask 文件: {path}（{exc}）") from exc
    if dataset is None:
        raise FileNotFoundError(f"无法打开 Mask 文件: {path}")
    try:
        band = dataset.GetRasterBand(1)
        mask = band.ReadAsArray().astype(np.uint16)
        metadata = {
            "width": dataset.RasterXSize,
            "height": dataset.RasterYSize,
            "geotransform": tuple(dataset.GetGeoTransform()),
            "crs_wkt": dataset.GetProjection() or None,
            "nodata": band.GetNoDataValue(),
            "source_nodata": band.GetNoDataValue(),
            "background_value": 0,
        }
        return mask, metadata
    finally:
        dataset = None


def write_state_json(path: str | os.PathLike[str], payload: dict[str, Any]) -> str:
    """原子写状态 JSON。"""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        prefix=f".{destination.stem}-", suffix=".tmp", dir=str(destination.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass
    return str(destination)


def read_state_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    """读状态 JSON；文件不存在或损坏时返回空字典。"""
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        with target.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_autosave(
    path: str | os.PathLike[str], state: dict[str, Any], mask: np.ndarray | None = None, mask_path: str | None = None
) -> dict[str, str]:
    """写自动保存副本：状态 JSON + （可选）Mask 快照路径。

    自动保存**不提交图层编辑**，只写副本，因此不会清空撤销历史。
    """
    payload = dict(state)
    if mask is not None:
        snapshot = str(Path(path).with_suffix(".mask.tif"))
        write_mask_tif(snapshot, mask, compress=True)
        payload["mask_snapshot"] = snapshot
    elif mask_path:
        payload["mask_snapshot"] = str(mask_path)
    write_state_json(path, payload)
    return {"state": str(path), "mask": payload.get("mask_snapshot", "")}


def load_autosave(path: str | os.PathLike[str]) -> tuple[dict[str, Any], np.ndarray | None]:
    """读取自动保存副本，返回 ``(state, mask 或 None)``。"""
    state = read_state_json(path)
    snapshot = state.get("mask_snapshot")
    mask = None
    if snapshot and Path(snapshot).is_file():
        try:
            mask, _ = read_mask_tif(snapshot)
        except (FileNotFoundError, RuntimeError):
            mask = None
    return state, mask


def pixel_geotransform(height: int) -> tuple[float, float, float, float, float, float]:
    """无地理参考图像的"像素即坐标"仿射变换（1 像素 = 1 单位，y 向下为 -1）。"""
    return (0.0, 1.0, 0.0, float(height), 0.0, -1.0)


def virtual_crs_wkt(authid: str = "EPSG:3857") -> str:
    """虚拟参考用的占位 CRS（避免 QGIS 弹"未定义坐标系"询问）。"""
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(int(authid.split(":")[1]))
    return srs.ExportToWkt()
