"""烧录控制器：把标注图层的**原生编辑**同步成 Mask 像素。

设计依据（QGIS 源码 + Phase 1 实测）：

* ``QgsVectorLayer::beginEditCommand()`` = ``undoStack()->beginMacro()``，
  ``endEditCommand()`` 先 ``endMacro()`` 再发 ``editCommandEnded``
  （``src/core/vector/qgsvectorlayer.cpp:4505/4518/4529``）。
  所以想做到"**一次 Ctrl+Z 同时回退像素与几何**"，烧录命令必须在编辑过程中入栈
  （即响应 ``featureAdded``/``geometryChanged``/``attributeValueChanged``/``featureDeleted``），
  而不是等 ``editCommandEnded``；
* 但**撤销/重做**时这些信号同样会发出（撤销"新增要素"会发 ``featureDeleted``）。
  判别方法：撤销/重做期间图层没有处于编辑命令中 —— 用 ``isEditCommandActive()``
  （``qgsvectorlayer.h:2428``）作为开关，只有 true 时才处理信号；
* 命令的 Python 引用必须由插件持有（``adapters/undo.py`` 的登记表），否则会被 GC 回收，
  ``undo()`` 静默失效。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from ..core.burn import compute_feature_patches
from ..core.models import MaskPatch
from .undo import FeatureBurnCommand, push_command, release_commands
from .qt_utils import is_alive


class BurnController:
    """把标注要素的增删改烧录进 Mask。"""

    def __init__(self, annotation_layer, mask_cache, *, enabled: bool = True) -> None:
        self.annotation = annotation_layer
        self.cache = mask_cache
        self.enabled = bool(enabled)
        self.layer = annotation_layer.layer
        self._snapshot: dict[int, tuple[str, int]] = {}
        self._suppress = 0
        self.layer.featureAdded.connect(self._on_feature_added)
        self.layer.geometryChanged.connect(self._on_geometry_changed)
        self.layer.featureDeleted.connect(self._on_feature_deleted)
        self.layer.attributeValueChanged.connect(self._on_attribute_changed)

    # ------------------------------------------------------------------ 控制
    def connect_signals(self) -> None:
        """重新连接信号（换图层时用）；图层已销毁时静默跳过。"""
        if not is_alive(self.layer):
            return
        for signal, slot in self._signal_pairs():
            try:
                signal.connect(slot)
            except (TypeError, RuntimeError):  # pragma: no cover - 已连接/已销毁
                pass

    def disconnect_signals(self) -> None:
        """断开信号；图层已销毁时也必须安全返回（真机踩过这个坑）。"""
        if not is_alive(self.layer):
            return
        for signal, slot in self._signal_pairs():
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):  # pragma: no cover - 未连接/已销毁
                pass

    def is_alive(self) -> bool:
        """标注图层是否仍然存在。"""
        return is_alive(self.layer)

    def _signal_pairs(self):
        if not is_alive(self.layer):
            return ()
        return (
            (self.layer.featureAdded, self._on_feature_added),
            (self.layer.geometryChanged, self._on_geometry_changed),
            (self.layer.featureDeleted, self._on_feature_deleted),
            (self.layer.attributeValueChanged, self._on_attribute_changed),
        )

    @contextmanager
    def suppressed(self) -> Iterator[None]:
        """插件自己改矢量（例如从 Mask 刷新矢量）时临时屏蔽烧录。"""
        self._suppress += 1
        try:
            yield
        finally:
            self._suppress -= 1

    def release_history_refs(self) -> int:
        """在 ``commitChanges()``（会清空撤销栈）之后释放命令引用。"""
        return release_commands(self.layer)

    def set_burned_state(self, feature_id: int, state: tuple[str, int] | None) -> None:
        """供 ``FeatureBurnCommand`` 在 redo/undo 时同步快照。"""
        if state is None:
            self._snapshot.pop(int(feature_id), None)
        else:
            self._snapshot[int(feature_id)] = state

    def burned_state(self, feature_id: int) -> tuple[str, int] | None:
        return self._snapshot.get(int(feature_id))

    def snapshot_size(self) -> int:
        return len(self._snapshot)

    def reset(self) -> None:
        """清空快照（换工程 / 换 Mask 时用）。"""
        self._snapshot.clear()

    # ------------------------------------------------------------------ 信号
    def _should_handle(self) -> bool:
        """只在"用户正在编辑"时处理信号，从而避开撤销/重做引发的信号。"""
        if not self.enabled or self._suppress:
            return False
        if not is_alive(self.layer):
            return False
        try:
            return bool(self.layer.isEditCommandActive())
        except RuntimeError:  # 图层在回调期间被销毁
            return False
        except Exception:  # pragma: no cover - 老版本 QGIS
            return True

    def _on_feature_added(self, feature_id: int) -> None:
        if not self._should_handle():
            return
        self._sync_feature(int(feature_id), "烧录标注")

    def _on_geometry_changed(self, feature_id: int, _geometry) -> None:
        if not self._should_handle():
            return
        self._sync_feature(int(feature_id))

    def _on_feature_deleted(self, feature_id: int) -> None:
        if not self._should_handle():
            return
        old_state = self._snapshot.get(int(feature_id))
        if old_state is None:
            return
        self._apply_change(int(feature_id), old_state, None, "删除标注（清除像素）")

    def _on_attribute_changed(self, feature_id: int, field_index: int, _value) -> None:
        if not self._should_handle():
            return
        if field_index != self.annotation.label_field_index:
            return
        self._sync_feature(int(feature_id))

    # ------------------------------------------------------------------ 核心
    def _current_state(self, feature_id: int) -> tuple[str, int] | None:
        """要素当前应烧录成什么样；标签 <= 0 或几何为空视为"不该有像素"。"""
        info = self.annotation.wkt_and_label(feature_id)
        if info is None:
            return None
        wkt, label_id, _source = info
        if label_id <= 0 or not wkt:
            return None
        return (wkt, label_id)

    def _sync_feature(self, feature_id: int, text: str | None = None) -> int:
        old_state = self._snapshot.get(feature_id)
        new_state = self._current_state(feature_id)
        if old_state == new_state:
            return 0
        if new_state is None:
            if old_state is None:
                return 0
            return self._apply_change(feature_id, old_state, None, "删除标注（清除像素）")
        label = text or ("烧录标注" if old_state is None else "重烧录标注")
        return self._apply_change(feature_id, old_state, new_state, label)

    def _apply_change(
        self,
        feature_id: int,
        old_state: tuple[str, int] | None,
        new_state: tuple[str, int] | None,
        text: str,
    ) -> int:
        patches = self._compute_patches(old_state, new_state)
        if not patches:
            # 没有像素变化（例如几何变了但仍落在同一批像素上）：也要让快照跟上
            self.set_burned_state(feature_id, new_state)
            return 0
        command = FeatureBurnCommand(self, feature_id, old_state, new_state, patches, text)
        if not push_command(self.layer, command):
            return 0
        return 1

    def _compute_patches(
        self, old_state: tuple[str, int] | None, new_state: tuple[str, int] | None
    ) -> list[MaskPatch]:
        old_wkt, old_label = old_state if old_state else (None, 0)
        new_wkt, new_label = new_state if new_state else (None, 0)
        return compute_feature_patches(
            self.cache.mask,
            old_wkt,
            old_label,
            new_wkt,
            new_label,
            self.cache.geotransform,
        )

    # ------------------------------------------------------------------ 工具
    def sync_with_layer(self, text: str = "烧录全部标注") -> int:
        """把图层当前状态与快照对齐（打开工程 / 导入后批量重建用）。

        这类批量操作发生在编辑命令之外，因此每条要素是一个独立的撤销步；
        这是刻意的（批量重建本来就不是"一次用户绘制"）。
        """
        if not is_alive(self.layer):
            return 0
        current: dict[int, tuple[str, int]] = {}
        for feature in self.annotation.layer.getFeatures():
            feature_id = int(feature.id())
            state = self._current_state(feature_id)
            if state is not None:
                current[feature_id] = state

        pushed = 0
        for feature_id, state in list(self._snapshot.items()):
            if feature_id not in current:
                pushed += self._apply_change(feature_id, state, None, "删除标注（清除像素）")
        for feature_id, state in current.items():
            previous = self._snapshot.get(feature_id)
            if previous == state:
                continue
            pushed += self._apply_change(
                feature_id, previous, state, text if previous is None else f"{text}（更新）"
            )
        return pushed

    def burn_all(self, text: str = "烧录全部标注") -> int:
        """把所有要素一次性烧录进 Mask（打开工程/导入后重建用）。"""
        return self.sync_with_layer(text)

    def adopt_current_state(self) -> int:
        """把图层当前状态直接记为"已烧录"，**不改动任何像素**。

        恢复分割结果（mask.tif + annotations.gpkg）时用：像素来自文件，
        只需把快照对齐，否则控制器会以为要素还没烧录而重复烧一遍。
        """
        adopted = 0
        for feature in self.annotation.layer.getFeatures():
            feature_id = int(feature.id())
            state = self._current_state(feature_id)
            if state is not None:
                self._snapshot[feature_id] = state
                adopted += 1
        return adopted

    def clear_feature_pixels(self, feature_id: int, text: str = "清除要素像素") -> int:
        """清除某条要素已烧录的像素（不删除要素本身）。"""
        state = self._snapshot.get(int(feature_id))
        if state is None:
            return 0
        return self._apply_change(int(feature_id), state, None, text)
