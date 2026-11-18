"""标签类别管理（由桌面版 ``src/segmentation/label_store.py`` 迁移，原样语义）。"""

from __future__ import annotations

from .models import LabelClass

DEFAULT_LABELS: list[tuple[str, str, str]] = [
    ("类别 1", "#1d4ed8", "1"),
]

# 删除标签后像素仍是分类数据，用中性灰显示（与桌面版一致）。
UNKNOWN_LABEL_COLOR = "#94a3b8"


class LabelStore:
    """内存中的标签表；持久化由 adapters/project_store.py 负责。"""

    def __init__(self, labels: list[LabelClass] | None = None):
        self._labels: list[LabelClass] = (
            [replace_label(label) for label in labels]
            if labels
            else [
                LabelClass(id=index + 1, name=name, color=color, shortcut=shortcut)
                for index, (name, color, shortcut) in enumerate(DEFAULT_LABELS)
            ]
        )

    def labels(self) -> list[LabelClass]:
        """返回标签副本（调用方修改不会影响内部状态）。"""
        return [replace_label(label) for label in self._labels]

    def get(self, label_id: int | None) -> LabelClass | None:
        if label_id is None:
            return None
        for label in self._labels:
            if label.id == int(label_id):
                return label
        return None

    def set_labels(self, labels: list[LabelClass]) -> None:
        self._labels = [replace_label(label) for label in labels]

    def add_label(self, label: LabelClass) -> None:
        self._labels.append(replace_label(label))

    def update_label(self, label: LabelClass) -> None:
        for index, item in enumerate(self._labels):
            if item.id == label.id:
                self._labels[index] = replace_label(label)
                return
        self._labels.append(replace_label(label))

    def remove_label(self, label_id: int) -> None:
        self._labels = [label for label in self._labels if label.id != int(label_id)]

    def used_ids(self) -> set[int]:
        return {label.id for label in self._labels}

    def next_available_id(self) -> int:
        """取最小的未用标签值（1..65535），避开 Mask 中已存在但未定义的类别值。"""
        used = self.used_ids()
        for candidate in range(1, 65536):
            if candidate not in used:
                return candidate
        raise ValueError("标签值已用尽")

    def rename_value(self, old_value: int, new_value: int) -> None:
        """修改标签值（Mask 像素重写由上层命令负责）。"""
        for label in self._labels:
            if label.id == int(old_value):
                label.id = int(new_value)
                return

    def color_lookup(self) -> dict[int, str]:
        return {label.id: label.color for label in self._labels}

    def visible_lookup(self) -> dict[int, bool]:
        return {label.id: bool(label.visible) for label in self._labels}


def replace_label(label: LabelClass) -> LabelClass:
    """轻量复制（避免直接依赖 dataclasses.replace 的导入面）。"""
    return LabelClass(
        id=int(label.id),
        name=str(label.name),
        color=str(label.color),
        shortcut=str(label.shortcut),
        visible=bool(label.visible),
        locked=bool(label.locked),
    )
