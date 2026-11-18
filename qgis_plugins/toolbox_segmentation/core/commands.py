"""统一撤销/重做命令（纯 Python，语义与桌面版 ``src/segmentation/commands.py`` 一致）。

在 QGIS 插件里，这些命令对象由 ``adapters/undo.py`` 包装成 ``QUndoCommand`` 推到
**标注图层的 undoStack()**，从而与 QGIS 原生矢量编辑共用一条历史。
"""

from __future__ import annotations

from typing import Protocol

import numpy as np

from .models import AnnotationRecord


class DocumentLike(Protocol):
    """命令作用的对象：一份 Mask 数组 + 一组标注记录。"""

    mask_data: np.ndarray | None
    annotations: list[AnnotationRecord]


class BaseCommand:
    """命令基类：只要求实现 redo/undo。"""

    text = ""

    def redo(self, document: DocumentLike) -> None:
        raise NotImplementedError

    def undo(self, document: DocumentLike) -> None:
        raise NotImplementedError


class AddAnnotationCommand(BaseCommand):
    text = "添加标注"

    def __init__(self, annotation: AnnotationRecord):
        self.annotation = annotation.clone()

    def redo(self, document: DocumentLike) -> None:
        document.annotations.append(self.annotation.clone())

    def undo(self, document: DocumentLike) -> None:
        document.annotations = [
            item for item in document.annotations if item.id != self.annotation.id
        ]


class DeleteAnnotationCommand(BaseCommand):
    text = "删除标注"

    def __init__(self, annotation: AnnotationRecord):
        self.annotation = annotation.clone()

    def redo(self, document: DocumentLike) -> None:
        document.annotations = [
            item for item in document.annotations if item.id != self.annotation.id
        ]

    def undo(self, document: DocumentLike) -> None:
        document.annotations.append(self.annotation.clone())


class UpdateGeometryCommand(BaseCommand):
    text = "更新几何"

    def __init__(
        self, annotation_id: str, before: AnnotationRecord, after: AnnotationRecord
    ):
        self.annotation_id = annotation_id
        self.before = before.clone()
        self.after = after.clone()

    def redo(self, document: DocumentLike) -> None:
        self._replace(document, self.after)

    def undo(self, document: DocumentLike) -> None:
        self._replace(document, self.before)

    def _replace(self, document: DocumentLike, value: AnnotationRecord) -> None:
        document.annotations = [
            value.clone() if item.id == self.annotation_id else item
            for item in document.annotations
        ]


class UpdateLabelAssignmentCommand(BaseCommand):
    text = "更新标签"

    def __init__(self, annotation_id: str, before_label_id: int, after_label_id: int):
        self.annotation_id = annotation_id
        self.before_label_id = int(before_label_id)
        self.after_label_id = int(after_label_id)

    def redo(self, document: DocumentLike) -> None:
        self._apply(document, self.after_label_id)

    def undo(self, document: DocumentLike) -> None:
        self._apply(document, self.before_label_id)

    def _apply(self, document: DocumentLike, label_id: int) -> None:
        updated = []
        for item in document.annotations:
            if item.id == self.annotation_id:
                clone = item.clone()
                clone.label_id = int(label_id)
                updated.append(clone)
            else:
                updated.append(item)
        document.annotations = updated


class BatchCommand(BaseCommand):
    """把多条命令合成一次撤销单元（undo 逆序执行）。"""

    text = "批量编辑"

    def __init__(self, commands: list[BaseCommand]):
        self.commands = list(commands)

    def redo(self, document: DocumentLike) -> None:
        for command in self.commands:
            command.redo(document)

    def undo(self, document: DocumentLike) -> None:
        for command in reversed(self.commands):
            command.undo(document)


class MaskPatchCommand(BaseCommand):
    """Mask 的一次局部补丁：``bbox=(x, y, w, h)`` + before/after 数组。"""

    text = "更新 Mask 补丁"

    def __init__(
        self,
        bbox: tuple[int, int, int, int],
        before_patch: np.ndarray | None,
        after_patch: np.ndarray | None,
    ):
        self.bbox = tuple(int(value) for value in bbox)
        self.before_patch = None if before_patch is None else before_patch.copy()
        self.after_patch = None if after_patch is None else after_patch.copy()

    def redo(self, document: DocumentLike) -> None:
        apply_mask_patch(document, self.bbox, self.after_patch)

    def undo(self, document: DocumentLike) -> None:
        apply_mask_patch(document, self.bbox, self.before_patch)


def apply_mask_patch(
    document: DocumentLike,
    bbox: tuple[int, int, int, int],
    patch: np.ndarray | None,
) -> None:
    """把补丁写回 ``document.mask_data``；必要时自动扩容（与桌面版语义一致）。"""
    x, y, width, height = (int(value) for value in bbox)
    if width <= 0 or height <= 0:
        return
    if document.mask_data is None:
        if patch is None:
            return
        document.mask_data = np.zeros((y + height, x + width), dtype=patch.dtype)
    mask = document.mask_data
    needed_height = max(mask.shape[0], y + height)
    needed_width = max(mask.shape[1], x + width)
    if needed_height != mask.shape[0] or needed_width != mask.shape[1]:
        expanded = np.zeros((needed_height, needed_width), dtype=mask.dtype)
        expanded[: mask.shape[0], : mask.shape[1]] = mask
        document.mask_data = expanded
        mask = document.mask_data
    if patch is None:
        mask[y:y + height, x:x + width] = 0
    else:
        mask[y:y + height, x:x + width] = patch.copy()


class CommandStack:
    """不依赖 Qt 的命令栈（核心层单测用；插件里实际使用 QUndoStack）。"""

    def __init__(self, document: DocumentLike):
        self.document = document
        self._undo: list[BaseCommand] = []
        self._redo: list[BaseCommand] = []

    def push(self, command: BaseCommand) -> None:
        command.redo(self.document)
        self._undo.append(command)
        self._redo.clear()

    def undo(self) -> bool:
        if not self._undo:
            return False
        command = self._undo.pop()
        command.undo(self.document)
        self._redo.append(command)
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        command = self._redo.pop()
        command.redo(self.document)
        self._undo.append(command)
        return True

    def can_undo(self) -> bool:
        return bool(self._undo)

    def can_redo(self) -> bool:
        return bool(self._redo)

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()

    def undo_depth(self) -> int:
        return len(self._undo)
