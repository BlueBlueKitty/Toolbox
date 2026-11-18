"""把 Mask 编辑包装成 QGIS 原生撤销栈上的命令。

关键事实（Phase 0/1 实测）：

* ``QgsMapLayer.undoStack()`` 是公开 API，插件可以往同一个栈里 push 自定义 ``QUndoCommand``；
* Qt6 起 ``QUndoCommand`` 在 ``QtGui``（不是 ``QtWidgets``）；
* QGIS 的 ``beginEditCommand/endEditCommand`` 是一个 **macro**：编辑期间 push 的命令会成为
  该 macro 的子命令，所以**一次 Ctrl+Z 会同时回退像素与几何**；
* ``layer.commitChanges()`` 会清空整个撤销栈 —— 因此插件不主动 commit。
"""

from __future__ import annotations

import os
from typing import Iterable

import numpy as np
from qgis.PyQt.QtGui import QUndoCommand

from ..core.models import MaskPatch

_DEBUG = bool(os.environ.get("TOOLBOX_SEG_DEBUG"))

# ---------------------------------------------------------------------------
# 命令引用登记表（**必须**，否则命令会被 Python GC 回收）
#
# Phase 1 实测：把 Python 子类化的 QUndoCommand 交给 ``QUndoStack.push()`` 之后，
# PyQt 并不保留它的 Python 引用；一旦包装对象被回收，栈里那条命令的 ``undo()``
# 就再也不会被调用（现象：redo 生效、undo 静默失效），历史变得自相矛盾。
# 因此这里按图层 id 登记引用，直到栈被清空（commitChanges/clear）时释放。
# ---------------------------------------------------------------------------
_COMMAND_REFS: dict[str, list[QUndoCommand]] = {}


def _layer_key(layer) -> str:
    try:
        return str(layer.id())
    except Exception:  # pragma: no cover - 兜底
        return str(id(layer))


def keep_command(layer, command: QUndoCommand) -> None:
    """登记命令引用，防止被 GC 回收。"""
    _COMMAND_REFS.setdefault(_layer_key(layer), []).append(command)


def release_commands(layer) -> int:
    """释放某图层的命令引用（在 commitChanges / clear 之后调用）。"""
    refs = _COMMAND_REFS.pop(_layer_key(layer), [])
    return len(refs)


def command_ref_count(layer) -> int:
    return len(_COMMAND_REFS.get(_layer_key(layer), []))


def push_command(layer, command: QUndoCommand) -> bool:
    """把命令推到图层撤销栈并登记引用。"""
    stack = layer.undoStack() if layer is not None else None
    if stack is None:
        return False
    keep_command(layer, command)
    stack.push(command)
    return True


def _debug(message: str) -> None:
    if _DEBUG:
        print(f"[undo] {message}", flush=True)


class MaskPatchCommand(QUndoCommand):
    """一次纯粹的 Mask 像素修改（笔刷/橡皮擦/魔法棒确认等）。"""

    def __init__(
        self,
        cache,
        bbox: tuple[int, int, int, int],
        before: np.ndarray | None,
        after: np.ndarray | None,
        text: str = "Mask 编辑",
        parent: QUndoCommand | None = None,
    ) -> None:
        super().__init__(text, parent)
        self._cache = cache
        self._bbox = tuple(int(value) for value in bbox)
        self._before = None if before is None else np.array(before, copy=True)
        self._after = None if after is None else np.array(after, copy=True)

    @property
    def bbox(self) -> tuple[int, int, int, int]:
        return self._bbox

    def undo(self) -> None:  # noqa: D102 - Qt 接口
        self._cache.apply_patch(self._bbox, self._before)
        self._cache.flush()

    def redo(self) -> None:  # noqa: D102 - Qt 接口
        self._cache.apply_patch(self._bbox, self._after)
        self._cache.flush()


class PatchBatchCommand(QUndoCommand):
    """把多个补丁命令合成一次撤销单元（Qt 会按父子关系组织它们）。"""

    def __init__(self, text: str = "批量 Mask 编辑") -> None:
        super().__init__(text)
        self._children: list[MaskPatchCommand] = []

    def add(self, cache, bbox, before, after, text: str = "Mask 编辑") -> MaskPatchCommand:
        child = MaskPatchCommand(cache, bbox, before, after, text, parent=self)
        self._children.append(child)
        return child

    def count(self) -> int:
        return len(self._children)


class FeatureBurnCommand(QUndoCommand):
    """一条要素的"烧录状态"变化：像素补丁 + 控制器的烧录快照。

    把快照的更新放进命令的 redo/undo 里，撤销/重做时快照才会与像素、几何保持一致
    （否则撤销之后控制器会以为要素还处于已烧录状态）。
    """

    def __init__(
        self,
        controller,
        feature_id: int,
        old_state: tuple[str, int] | None,
        new_state: tuple[str, int] | None,
        patches: list[MaskPatch],
        text: str = "烧录标注",
    ) -> None:
        super().__init__(text)
        self._controller = controller
        self._cache = controller.cache
        self._feature_id = int(feature_id)
        self._old_state = old_state
        self._new_state = new_state
        self._patches = [
            MaskPatch(patch.bbox, patch.before, patch.after)
            for patch in patches
            if patch is not None and not patch.is_empty()
        ]

    @property
    def patch_count(self) -> int:
        return len(self._patches)

    def undo(self) -> None:  # noqa: D102 - Qt 接口
        _debug(
            f"FeatureBurnCommand.undo fid={self._feature_id} patches={len(self._patches)} "
            f"before_sum={sum(int(np.count_nonzero(p.before)) for p in self._patches if p.before is not None)}"
        )
        for patch in reversed(self._patches):
            self._cache.apply_patch(patch.bbox, patch.before)
        self._cache.flush()
        self._controller.set_burned_state(self._feature_id, self._old_state)

    def redo(self) -> None:  # noqa: D102 - Qt 接口
        _debug(
            f"FeatureBurnCommand.redo fid={self._feature_id} patches={len(self._patches)} "
            f"after_sum={sum(int(np.count_nonzero(p.after)) for p in self._patches if p.after is not None)}"
        )
        for patch in self._patches:
            self._cache.apply_patch(patch.bbox, patch.after)
        self._cache.flush()
        self._controller.set_burned_state(self._feature_id, self._new_state)


def push_patches(
    layer,
    cache,
    patches: Iterable[MaskPatch],
    text: str = "Mask 编辑",
    *,
    skip_empty: bool = True,
) -> int:
    """把一批补丁推到图层撤销栈；返回实际入栈的命令数。"""
    stack = layer.undoStack() if layer is not None else None
    if stack is None:
        return 0
    pending = [
        patch
        for patch in patches
        if patch is not None and not patch.is_empty() and not (skip_empty and patch.equal())
    ]
    if not pending:
        return 0
    if len(pending) == 1:
        patch = pending[0]
        push_command(layer, MaskPatchCommand(cache, patch.bbox, patch.before, patch.after, text))
        return 1
    batch = PatchBatchCommand(text)
    for patch in pending:
        batch.add(cache, patch.bbox, patch.before, patch.after, text)
    # 父子命令都要持有引用：Qt 会通过父命令调用子命令的 undo/redo
    for child in batch._children:  # noqa: SLF001 - 同一模块内的协作
        keep_command(layer, child)
    push_command(layer, batch)
    return len(pending)


def push_mask_patch(
    layer, cache, bbox: tuple[int, int, int, int], before, after, text: str = "Mask 编辑"
) -> bool:
    """单条补丁入栈的便捷入口。"""
    return bool(push_patches(layer, cache, [MaskPatch(bbox, before, after)], text))
