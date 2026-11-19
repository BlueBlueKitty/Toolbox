"""工程集成：图层组、插件状态读写、分割结果文件夹与成果落盘/恢复。

方案 §2.8：**默认且唯一**的模式是"随 QGIS 工程保存"——

* 图层本来就在工程里，插件的非图层状态写成 ``QgsProject`` 的一个 JSON 条目；
* Mask / 标注 / 标签表落在 ``<工程目录>/<工程名>_segmentation/`` 分割结果文件夹里；
* 未保存的工程（``project.fileName()`` 为空）回落到 ``~/.toolbox/segmentation/untitled/``，
  并在消息栏明确告知用户，避免"存到哪里了"的困惑。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from qgis.core import (
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
)

from ..core.models import DocumentState
from ..core.project_io import (
    ANNOTATIONS_FILE_NAME,
    AUTOSAVE_FILE_NAME,
    LABELS_FILE_NAME,
    MASK_FILE_NAME,
    SIDECAR_SUFFIX,
    STATE_ENTRY_KEY,
    read_state_json,
    sidecar_paths,
    write_state_json,
)

GROUP_NAME = "Toolbox 分割"
ANNOTATION_LAYER_NAME = "annotations"
ROLE_PROPERTY = "toolbox_segmentation/role"
ROLE_MASK = "mask"
ROLE_ANNOTATIONS = "annotations"


def find_layers_by_role(project: QgsProject | None = None, role: str = ROLE_MASK) -> list:
    """找出工程里所有扮演指定角色的图层（Mask / 标注）。

    用途：**插件重载后接管已有图层**，而不是再建一对新的（真机反馈：
    重启插件后 ``分割Mask``/``分割标注`` 越积越多）。
    """
    project = project or QgsProject.instance()
    found = []
    for layer in project.mapLayers().values():
        try:
            if str(layer.customProperty(ROLE_PROPERTY) or "") == str(role):
                found.append(layer)
        except Exception:  # pragma: no cover - 已销毁的图层
            continue
    return found


# --------------------------------------------------------------------------- #
# 图层组
# --------------------------------------------------------------------------- #
def ensure_group(project: QgsProject | None = None, name: str = GROUP_NAME):
    """在图层树里取（或建）"Toolbox 分割"组。"""
    project = project or QgsProject.instance()
    root = project.layerTreeRoot()
    existing = root.findGroup(name)
    if existing is not None:
        return existing
    return root.insertGroup(0, name)


def add_layer(project: QgsProject, layer, group=None):
    """把图层加入工程并挂到分割组下（组内顺序：Mask 在下、标注在上）。"""
    project.addMapLayer(layer, False)
    group = group or ensure_group(project)
    return group.addLayer(layer)


def remove_layer(project: QgsProject, layer) -> None:
    """从工程移除图层（不存在时忽略）。

    用**图层对象**重载而不是只按 id：数据源丢失后 ``layer.id()`` 可能抛
    ``RuntimeError``（"对象已删除"），只按 id 的写法会被 try/except 吞掉、图层留在工程里
    —— 那正是"每次重载图层变多"的直接原因。
    """
    if layer is None:
        return
    try:
        project.removeMapLayer(layer)
        return
    except Exception:  # pragma: no cover - 退回到按 id 移除
        pass
    try:
        project.removeMapLayer(layer.id())
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 工程目录与分割结果文件夹
# --------------------------------------------------------------------------- #
def project_home_and_name(project: QgsProject | None = None) -> tuple[str, str]:
    """取工程目录与工程名；未保存的工程回落到 ``~/.toolbox/segmentation``。"""
    project = project or QgsProject.instance()
    file_name = project.fileName()
    if file_name:
        path = Path(file_name)
        return str(path.parent), path.name
    return str(Path.home() / ".toolbox" / "segmentation"), "untitled.qgz"


def is_project_saved(project: QgsProject | None = None) -> bool:
    project = project or QgsProject.instance()
    return bool(project.fileName())


def project_sidecar_paths(project: QgsProject | None = None) -> dict[str, str]:
    """当前工程的分割结果文件路径集合。"""
    home, name = project_home_and_name(project)
    return sidecar_paths(home, name)


def ensure_project_sidecars(project: QgsProject | None = None) -> dict[str, str]:
    """创建分割结果文件夹并返回路径集合。"""
    paths = project_sidecar_paths(project)
    Path(paths["dir"]).mkdir(parents=True, exist_ok=True)
    return paths


def autosave_path(project: QgsProject | None = None) -> str:
    """自动保存文件路径（先确保目录存在）。"""
    return ensure_project_sidecars(project)["autosave"]


def sidecar_summary(project: QgsProject | None = None) -> str:
    """给消息栏用的一句话摘要。"""
    paths = project_sidecar_paths(project)
    saved = "已保存工程" if is_project_saved(project) else "未保存工程（临时目录）"
    return (
        f"{saved}；分割结果文件夹 {paths['dir']}"
        f"（{MASK_FILE_NAME} / {ANNOTATIONS_FILE_NAME} / {LABELS_FILE_NAME} / {AUTOSAVE_FILE_NAME}）"
    )


# --------------------------------------------------------------------------- #
# 状态（QgsProject 自定义条目）
# --------------------------------------------------------------------------- #
def save_state(project: QgsProject, state: DocumentState) -> None:
    """把插件状态写进工程（单个 JSON 条目，键为 STATE_ENTRY_KEY）。"""
    project.writeEntry(STATE_ENTRY_KEY, "state", state.to_json())


def load_state(project: QgsProject) -> DocumentState:
    """读回插件状态；没有则返回默认值。"""
    value, ok = project.readEntry(STATE_ENTRY_KEY, "state", "")
    if not ok or not value:
        return DocumentState()
    return DocumentState.from_json(str(value))


def save_labels_json(path: str, state: DocumentState, labels: list[Any]) -> str:
    """把标签表另存为 JSON（便于外部工具读取）。"""
    payload: dict[str, Any] = {
        "labels": [
            label.to_dict() if hasattr(label, "to_dict") else dict(label) for label in labels
        ],
        "active_label_id": state.active_label_id,
    }
    return write_state_json(path, payload)


def read_labels_json(path: str) -> list[dict[str, Any]]:
    """读标签表 JSON（缺失/损坏时返回空列表）。"""
    payload = read_state_json(path)
    labels = payload.get("labels")
    return labels if isinstance(labels, list) else []


# --------------------------------------------------------------------------- #
# 标注矢量：写/读 GeoPackage
# --------------------------------------------------------------------------- #
def _enum_as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raw = getattr(value, "value", value)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0


def _writer_action(name: str, fallback: Any = 0) -> Any:
    """兼容 QGIS 各版本的枚举写法（QgsVectorFileWriter.ActionOnExistingFile）。"""
    direct = getattr(QgsVectorFileWriter, name, None)
    if direct is not None:
        return direct
    enum = getattr(QgsVectorFileWriter, "ActionOnExistingFile", None)
    return getattr(enum, name, fallback) if enum is not None else fallback


def _writer_no_error() -> int:
    direct = getattr(QgsVectorFileWriter, "NoError", None)
    if direct is not None:
        return _enum_as_int(direct)
    enum = getattr(QgsVectorFileWriter, "WriterError", None)
    return _enum_as_int(getattr(enum, "NoError", 0)) if enum is not None else 0


def write_annotations(layer, path: str, layer_name: str = ANNOTATION_LAYER_NAME) -> str:
    """把标注图层写入 GeoPackage（原子：先写临时文件再替换）。

    注意：**不提交图层编辑**（``commitChanges`` 会清空撤销历史）；
    ``QgsVectorFileWriter`` 会包含编辑缓冲里尚未提交的要素。
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.stem}-{os.getpid()}.tmp.gpkg")
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        pass

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = layer_name
    options.fileEncoding = "UTF-8"
    options.actionOnExistingFile = _writer_action("CreateOrOverwriteFile")
    writer = getattr(QgsVectorFileWriter, "writeAsVectorFormatV3", None)
    if writer is None:  # pragma: no cover - 老版本
        writer = QgsVectorFileWriter.writeAsVectorFormatV2
    result = writer(
        layer, str(temporary), QgsProject.instance().transformContext(), options
    )
    error_code = result[0] if isinstance(result, tuple) else result
    if _enum_as_int(error_code) != _writer_no_error():
        message = result[1] if isinstance(result, tuple) and len(result) > 1 else "未知写入错误"
        raise RuntimeError(f"写入标注 GeoPackage 失败: {message}")
    if destination.exists():
        # 在同一 GeoPackage 的事务内更新要素，保留 QGIS 连接池已打开的表结构。
        from osgeo import ogr
        target_ds = ogr.Open(str(destination), 1)
        source_ds = ogr.Open(str(temporary))
        if target_ds is None or source_ds is None:
            raise RuntimeError("无法更新标注 GeoPackage")
        target_layer = target_ds.GetLayerByName(layer_name)
        source_layer = source_ds.GetLayerByName(layer_name)
        if target_layer is None or source_layer is None:
            raise RuntimeError("标注 GeoPackage 缺少目标图层")
        target_ds.StartTransaction()
        try:
            ids = [feature.GetFID() for feature in target_layer]
            for fid in ids:
                if target_layer.DeleteFeature(fid) != 0:
                    raise RuntimeError("无法删除旧标注")
            for original in source_layer:
                feature = ogr.Feature(target_layer.GetLayerDefn())
                feature.SetFrom(original)
                feature.SetFID(-1)
                if target_layer.CreateFeature(feature) != 0:
                    raise RuntimeError("无法写入标注")
                feature = None
            if target_ds.CommitTransaction() != 0:
                raise RuntimeError("无法提交标注事务")
        except Exception:
            target_ds.RollbackTransaction()
            raise
        finally:
            original = None
            source_layer = target_layer = None
            source_ds = target_ds = None
        temporary.unlink()
    else:
        os.replace(temporary, destination)
    return str(destination)


def open_annotations(
    path: str,
    name: str = "分割标注",
    layer_name: str = ANNOTATION_LAYER_NAME,
) -> QgsVectorLayer | None:
    """打开已保存的 GeoPackage 里的标注图层；不存在或无效时返回 None。"""
    if not Path(path).is_file():
        return None
    candidate = QgsVectorLayer(f"{path}|layername={layer_name}", name, "ogr")
    if not candidate.isValid():
        return None
    candidate.setCustomProperty("toolbox_segmentation/role", "annotations")
    return candidate


__all__ = [
    "ANNOTATIONS_FILE_NAME",
    "ANNOTATION_LAYER_NAME",
    "AUTOSAVE_FILE_NAME",
    "GROUP_NAME",
    "LABELS_FILE_NAME",
    "MASK_FILE_NAME",
    "SIDECAR_SUFFIX",
    "add_layer",
    "autosave_path",
    "ensure_group",
    "ensure_project_sidecars",
    "is_project_saved",
    "load_state",
    "open_annotations",
    "project_home_and_name",
    "project_sidecar_paths",
    "read_labels_json",
    "remove_layer",
    "save_labels_json",
    "save_state",
    "sidecar_summary",
    "write_annotations",
]
