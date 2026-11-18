"""核心数据模型（像素坐标，纯标准库 + numpy）。"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field, fields as dataclass_fields, replace
from datetime import datetime, timezone
from typing import Any

import numpy as np


def utc_now_iso() -> str:
    """当前 UTC 时间（秒精度、ISO8601、带 Z 后缀）。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_id() -> str:
    """生成一个短随机 id（用于要素/记录标识）。"""
    return uuid.uuid4().hex


def round_image_coord(value: float) -> float:
    """像素坐标保留 3 位小数（与桌面版工程文件一致）。"""
    return round(float(value), 3)


def round_image_ring(points: list[list[float]]) -> list[list[float]]:
    """对环上的点逐个取整。"""
    return [[round_image_coord(x), round_image_coord(y)] for x, y in points]


def filter_dataclass_payload(dataclass_type, payload: dict[str, Any] | None) -> dict[str, Any]:
    """按数据类字段过滤字典，用于兼容性地反序列化。"""
    source = dict(payload or {})
    allowed = {item.name for item in dataclass_fields(dataclass_type)}
    return {key: value for key, value in source.items() if key in allowed}


@dataclass
class LabelClass:
    """一个标签类别；``id`` 同时是 Mask 中的像素值（1..65535）。"""

    id: int
    name: str
    color: str
    shortcut: str = ""
    visible: bool = True
    locked: bool = False

    def clone(self) -> "LabelClass":
        return replace(self)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "LabelClass":
        return cls(**filter_dataclass_payload(cls, payload))


@dataclass
class MagicWandParams:
    """魔法棒参数（与桌面版字段保持一致）。"""

    tolerance: int = 15
    connectivity: int = 8
    min_area: int = 16
    similarity_mode: str = "rgba"
    fill_small_holes: bool = False
    fill_all_holes: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MagicWandParams":
        return cls(**filter_dataclass_payload(cls, payload))


@dataclass
class AnnotationRecord:
    """一条矢量标注记录（像素坐标的环）。

    它是"绘制输入 + 轮廓显示"的载体：几何最终会被**烧录**进 Mask（Mask 才是权威数据）。
    """

    id: str
    label_id: int
    geom_type: str = "polygon"
    exterior: list[list[float]] = field(default_factory=list)
    holes: list[list[list[float]]] = field(default_factory=list)
    bbox: list[float] | None = None
    source_tool: str = "polygon"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    burned_at: str = ""

    def clone(self) -> "AnnotationRecord":
        return AnnotationRecord.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["exterior"] = round_image_ring(self.exterior)
        payload["holes"] = [round_image_ring(hole) for hole in self.holes]
        if self.bbox is not None:
            payload["bbox"] = [round_image_coord(value) for value in self.bbox]
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AnnotationRecord":
        return cls(**filter_dataclass_payload(cls, payload))

    @classmethod
    def from_rings(
        cls,
        label_id: int,
        exterior: list[list[float]],
        holes: list[list[list[float]]] | None = None,
        geom_type: str = "polygon",
        source_tool: str = "polygon",
        record_id: str | None = None,
    ) -> "AnnotationRecord":
        """由环构造记录并顺手算好 bbox。"""
        record = cls(
            id=record_id or new_id(),
            label_id=int(label_id),
            geom_type=geom_type,
            exterior=round_image_ring(exterior),
            holes=[round_image_ring(hole) for hole in (holes or [])],
            source_tool=source_tool,
        )
        # 就地算 bbox（不 import geometry.py，避免循环导入）
        if record.exterior:
            xs = [point[0] for point in record.exterior]
            ys = [point[1] for point in record.exterior]
            record.bbox = [
                round_image_coord(min(xs)),
                round_image_coord(min(ys)),
                round_image_coord(max(xs)),
                round_image_coord(max(ys)),
            ]
        return record

    @property
    def pixel_bbox(self) -> tuple[int, int, int, int] | None:
        """返回 (x, y, w, h) 整数包围盒；无几何时返回 None。"""
        if self.bbox is None:
            return None
        x0 = int(np.floor(self.bbox[0]))
        y0 = int(np.floor(self.bbox[1]))
        x1 = int(np.ceil(self.bbox[2]))
        y1 = int(np.ceil(self.bbox[3]))
        return x0, y0, max(1, x1 - x0 + 1), max(1, y1 - y0 + 1)


@dataclass
class MaskPatch:
    """Mask 的一次局部修改：bbox=(x, y, w, h)，before/after 是该窗口的数组（None 表示全 0）。"""

    bbox: tuple[int, int, int, int]
    before: np.ndarray | None = None
    after: np.ndarray | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"bbox": list(self.bbox), "height": self.height, "width": self.width}

    @property
    def width(self) -> int:
        return int(self.bbox[2])

    @property
    def height(self) -> int:
        return int(self.bbox[3])

    def is_empty(self) -> bool:
        return self.width <= 0 or self.height <= 0

    def equal(self) -> bool:
        """before 与 after 是否完全相同（用于跳过空操作）。"""
        if self.before is None and self.after is None:
            return True
        if self.before is None or self.after is None:
            return bool(np.count_nonzero(self.after if self.after is not None else self.before) == 0)
        return bool(np.array_equal(self.before, self.after))


@dataclass
class DocumentState:
    """随 QGIS 工程保存的插件状态（JSON 可序列化）。"""

    project_version: str = "2.0"
    active_label_id: int | None = None
    magic_panel_settings: dict[str, Any] = field(default_factory=dict)
    display_state: dict[str, Any] = field(default_factory=dict)
    layer_order: list[str] = field(default_factory=list)
    layer_window_visibility: dict[str, dict[str, bool]] = field(default_factory=dict)
    layer_opacity: dict[str, float] = field(default_factory=dict)
    layer_blend_mode: dict[str, str] = field(default_factory=dict)
    base_nodata_override: Any = None
    aux_layers: list[dict[str, Any]] = field(default_factory=list)
    canvas_view_state: dict[str, Any] = field(default_factory=dict)
    export_dialog: dict[str, Any] = field(default_factory=dict)
    primary_window_id: str = "viewer_1"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "DocumentState":
        return cls(**filter_dataclass_payload(cls, payload))

    @classmethod
    def from_json(cls, text: str | None) -> "DocumentState":
        if not text:
            return cls()
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return cls()
        return cls.from_dict(payload if isinstance(payload, dict) else {})
