"""工程集成：图层组、插件状态读写、分割结果文件夹与成果落盘/恢复。

方案 §2.8：**默认且唯一**的模式是"随 QGIS 工程保存"——

* 图层本来就在工程里，插件的非图层状态写成 ``QgsProject`` 的一个 JSON 条目；
* Mask / 标签表落在 ``<工程目录>/<工程名>_segmentation/`` 分割结果文件夹里；
* 未保存的工程（``project.fileName()`` 为空）回落到 ``~/.toolbox/segmentation/untitled/``，
  并在消息栏明确告知用户，避免"存到哪里了"的困惑。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from qgis.core import QgsProject

from ..core.models import DocumentState
from ..core.project_io import (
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
ROLE_PROPERTY = "toolbox_segmentation/role"
ROLE_MASK = "mask"
ROLE_PREVIEW = "preview"


def find_layers_by_role(project: QgsProject | None = None, role: str = ROLE_MASK) -> list:
    """找出工程里具有指定分割角色的图层。"""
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
    """把图层加入工程并挂到分割组下。"""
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
        f"（{MASK_FILE_NAME} / {LABELS_FILE_NAME} / {AUTOSAVE_FILE_NAME}）"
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


def read_labels_json(path: str) -> list[dict[str, Any]] | None:
    """读取标签列表，文件缺失或损坏时返回 None。"""
    payload = read_state_json(path)
    labels = payload.get("labels")
    return labels if isinstance(labels, list) else None
