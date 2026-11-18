"""数据集导出（纯 Python + numpy + osgeo，零 Qt）。

支持三种主流格式，语义与桌面版导出一致：

* **COCO**：``annotations.json``，类别 id 从 **1** 开始连续，每行一个实例（含 bbox 与多边形分割）；
* **YOLO**：每张图一个同名 ``.txt``（类别 + 多边形顶点，归一化到 0-1），类别索引从 **0** 开始连续，
  另写 ``classes.txt``；
* **VOC**：每张图一个 ``.xml``（``<object><name>/<bndbox>``），坐标为像素整数。

实例定义：**某个标签值下的一个连通域 = 一个实例**（与桌面版"逐连通域编号"一致）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape

import numpy as np

from .burn import PIXEL_GEOTRANSFORM
from .mask_ops import connected_components
from .vectorize import binary_window_to_records

SUPPORTED_FORMATS = ("coco", "yolo", "voc")


@dataclass
class Instance:
    """一个实例（某标签值下的一个连通域）。"""

    label_id: int
    bbox: tuple[int, int, int, int]  # 全局像素 (x, y, w, h)
    pixel_area: int
    binary: np.ndarray = field(repr=False)  # 局部二值窗口（bbox 大小）
    connectivity: int = 8

    def rings(self) -> tuple[list[list[float]], list[list[list[float]]]]:
        """像素空间的多边形环 ``(外环, 内环列表)``（全局像素坐标）。"""
        records = binary_window_to_records(
            self.binary,
            self.bbox,
            int(self.label_id),
            PIXEL_GEOTRANSFORM,
            connectivity=int(self.connectivity),
            source_tool="export",
        )
        if not records:
            return [], []
        # 一个实例可能被切成多个多边形（细腰），合并为多段外环
        exterior: list[list[float]] = []
        holes: list[list[list[float]]] = []
        for record in records:
            exterior.extend(record.exterior)
            holes.extend(record.holes)
        return exterior, holes

    def coco_segmentation(self):
        """孔洞使用 COCO 非压缩 RLE；多部件分别保留外环。"""
        records = binary_window_to_records(
            self.binary, self.bbox, self.label_id, PIXEL_GEOTRANSFORM,
            connectivity=self.connectivity, source_tool="export",
        )
        return [[v for point in record.exterior for v in point] for record in records]

    def coco_rle(self, width, height):
        """按列编码完整图像，准确保留孔洞与所有部件。"""
        full = np.zeros((height, width), dtype=np.uint8)
        x, y, w, h = self.bbox
        full[y:y+h, x:x+w] = self.binary
        flat = full.ravel(order="F")
        edges = np.flatnonzero(flat[1:] != flat[:-1]) + 1
        counts = np.diff(np.r_[0, edges, flat.size]).astype(int).tolist()
        if flat.size and flat[0]:
            counts.insert(0, 0)
        return {"size": [height, width], "counts": counts}


# --------------------------------------------------------------------------- #
# 标签映射
# --------------------------------------------------------------------------- #
def _label_id(label: Any) -> int:
    return int(label["id"] if isinstance(label, dict) else label.id)


def _label_name(label: Any) -> str:
    name = label["name"] if isinstance(label, dict) else label.name
    return str(name)


def class_names(labels: Iterable[Any]) -> dict[int, str]:
    """``{标签值: 名称}``。"""
    return {_label_id(label): _label_name(label) for label in labels}


def coco_category_map(labels: Iterable[Any]) -> dict[int, int]:
    """标签值 → COCO ``category_id``（从 1 开始连续）。"""
    return {_label_id(label): index + 1 for index, label in enumerate(labels)}


def yolo_class_map(labels: Iterable[Any]) -> dict[int, int]:
    """标签值 → YOLO 类别索引（从 0 开始连续）。"""
    return {_label_id(label): index for index, label in enumerate(labels)}


def sanitize_name(text: str, fallback: str = "class") -> str:
    """把类别名变成安全的文件名/类名（只保留字母数字与下划线）。"""
    cleaned = "".join(
        character if (character.isalnum() or character in "_-") else "_"
        for character in str(text or "").strip()
    )
    cleaned = cleaned.strip("_")
    return cleaned or fallback


# --------------------------------------------------------------------------- #
# 实例切分
# --------------------------------------------------------------------------- #
def mask_instances(
    mask: np.ndarray,
    *,
    connectivity: int = 8,
    min_area: int = 1,
    label_ids: Iterable[int] | None = None,
) -> list[Instance]:
    """把 Mask 切成实例：每个标签值的每个连通域一个实例（按标签值、再按位置排序）。"""
    array = np.asarray(mask)
    instances: list[Instance] = []
    values = sorted(int(value) for value in np.unique(array) if int(value) != 0)
    if label_ids is not None:
        wanted = {int(value) for value in label_ids}
        values = [value for value in values if value in wanted]
    for value in values:
        binary = array == value
        components, count = connected_components(binary, int(connectivity))
        for component in range(1, int(count) + 1):
            rows, cols = np.where(components == component)
            if rows.size == 0:
                continue
            area = int(rows.size)
            if area < int(min_area):
                continue
            y0, y1 = int(rows.min()), int(rows.max())
            x0, x1 = int(cols.min()), int(cols.max())
            window = (components[y0:y1 + 1, x0:x1 + 1] == component).astype(bool)
            instances.append(
                Instance(
                    label_id=value,
                    bbox=(x0, y0, x1 - x0 + 1, y1 - y0 + 1),
                    pixel_area=area,
                    binary=window,
                    connectivity=int(connectivity),
                )
            )
    instances.sort(key=lambda item: (item.label_id, item.bbox[1], item.bbox[0]))
    return instances


# --------------------------------------------------------------------------- #
# COCO
# --------------------------------------------------------------------------- #
def build_coco(
    instances: list[Instance],
    labels: Iterable[Any],
    *,
    image_name: str,
    width: int,
    height: int,
    image_id: int = 1,
    include_segmentation: bool = True,
) -> dict[str, Any]:
    """生成 COCO 标注字典。"""
    label_list = list(labels)
    category_map = coco_category_map(label_list)
    payload: dict[str, Any] = {
        "info": {"description": "Toolbox QGIS 图像分割导出", "version": "1.0"},
        "licenses": [],
        "images": [
            {"id": int(image_id), "file_name": image_name, "width": int(width), "height": int(height)}
        ],
        "categories": [
            {"id": category_map[_label_id(label)], "name": _label_name(label), "supercategory": "toolbox"}
            for label in label_list
        ],
        "annotations": [],
    }
    for index, instance in enumerate(instances, start=1):
        category_id = category_map.get(int(instance.label_id))
        if category_id is None:
            continue  # 未在标签表里定义的实例值：跳过（导出不污染类别表）
        annotation: dict[str, Any] = {
            "id": index,
            "image_id": int(image_id),
            "category_id": category_id,
            "bbox": [int(value) for value in instance.bbox],
            "area": float(instance.pixel_area),
            "iscrowd": 0,
        }
        if include_segmentation:
            records = binary_window_to_records(instance.binary, instance.bbox, instance.label_id,
                                               PIXEL_GEOTRANSFORM, connectivity=instance.connectivity)
            annotation["segmentation"] = (
                instance.coco_rle(width, height) if any(record.holes for record in records)
                else instance.coco_segmentation()
            )
        payload["annotations"].append(annotation)
    return payload


def write_json(path: str | Path, payload: Any) -> str:
    """写 UTF-8 JSON（非 ASCII 直接输出，便于人工查看）。"""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return str(destination)


# --------------------------------------------------------------------------- #
# YOLO
# --------------------------------------------------------------------------- #
def build_yolo_lines(
    instances: list[Instance],
    labels: Iterable[Any],
    *,
    width: int,
    height: int,
) -> list[str]:
    """生成 YOLO segmentation 标注行（类别 + 归一化多边形顶点）。"""
    class_map = yolo_class_map(labels)
    lines: list[str] = []
    for instance in instances:
        class_index = class_map.get(int(instance.label_id))
        if class_index is None:
            continue
        for ring in instance.coco_segmentation():
            if len(ring) < 6:
                continue
            values = [max(0.0, min(1.0, coordinate / (width if i % 2 == 0 else height)))
                      for i, coordinate in enumerate(ring)]
            lines.append(f"{class_index} " + " ".join(f"{value:.6f}" for value in values))
    return lines


def write_yolo(
    out_dir: str | Path,
    instances: list[Instance],
    labels: Iterable[Any],
    *,
    image_stem: str,
    width: int,
    height: int,
) -> dict[str, str]:
    """写 YOLO 标注：``<stem>.txt`` + ``classes.txt``。"""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    label_list = list(labels)
    lines = build_yolo_lines(instances, label_list, width=width, height=height)
    label_path = directory / f"{image_stem}.txt"
    label_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    names = [sanitize_name(_label_name(label), f"class{index}") for index, label in enumerate(label_list)]
    classes_path = directory / "classes.txt"
    classes_path.write_text("\n".join(names) + "\n", encoding="utf-8")
    return {"labels": str(label_path), "classes": str(classes_path)}


# --------------------------------------------------------------------------- #
# VOC
# --------------------------------------------------------------------------- #
def build_voc_xml(
    instances: list[Instance],
    labels: Iterable[Any],
    *,
    image_name: str,
    width: int,
    height: int,
    depth: int = 3,
) -> str:
    """生成 VOC 风格 XML（``<object><name>/<bndbox>``）。"""
    names = class_names(labels)
    lines = [
        "<annotation>",
        "  <folder>images</folder>",
        f"  <filename>{escape(str(image_name))}</filename>",
        "  <source><database>Toolbox QGIS 图像分割</database></source>",
        "  <size>",
        f"    <width>{int(width)}</width>",
        f"    <height>{int(height)}</height>",
        f"    <depth>{int(depth)}</depth>",
        "  </size>",
        "  <segmented>0</segmented>",
    ]
    for instance in instances:
        name = names.get(int(instance.label_id))
        if name is None:
            continue
        x, y, box_width, box_height = (int(value) for value in instance.bbox)
        lines.extend(
            [
                "  <object>",
                f"    <name>{escape(name)}</name>",
                "    <pose>Unspecified</pose>",
                "    <truncated>0</truncated>",
                "    <difficult>0</difficult>",
                "    <bndbox>",
                f"      <xmin>{x + 1}</xmin>",
                f"      <ymin>{y + 1}</ymin>",
                f"      <xmax>{x + box_width}</xmax>",
                f"      <ymax>{y + box_height}</ymax>",
                "    </bndbox>",
                "  </object>",
            ]
        )
    lines.append("</annotation>")
    return "\n".join(lines) + "\n"


def write_voc(
    out_dir: str | Path,
    instances: list[Instance],
    labels: Iterable[Any],
    *,
    image_name: str,
    image_stem: str,
    width: int,
    height: int,
) -> dict[str, str]:
    """写 VOC XML（``<stem>.xml``）。"""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    xml = build_voc_xml(
        instances, labels, image_name=image_name, width=width, height=height
    )
    path = directory / f"{image_stem}.xml"
    path.write_text(xml, encoding="utf-8")
    return {"annotation": str(path)}


# --------------------------------------------------------------------------- #
# 统一入口
# --------------------------------------------------------------------------- #
def export_dataset(
    fmt: str,
    out_dir: str | Path,
    mask: np.ndarray,
    labels: Iterable[Any],
    *,
    image_stem: str = "mask",
    image_name: str | None = None,
    connectivity: int = 8,
    min_area: int = 1,
    include_segmentation: bool = True,
) -> dict[str, Any]:
    """导出数据集，返回 ``{"format", "instances", "files": {...}}``。"""
    kind = str(fmt or "").strip().lower()
    if kind not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的数据集格式: {fmt}（可用 {SUPPORTED_FORMATS}）")
    array = np.asarray(mask)
    height, width = int(array.shape[0]), int(array.shape[1])
    label_list = list(labels)
    instances = mask_instances(
        array, connectivity=connectivity, min_area=min_area
    )
    stem = sanitize_name(image_stem, "mask")
    name = image_name or f"{stem}.tif"
    if kind == "coco":
        payload = build_coco(
            instances,
            label_list,
            image_name=name,
            width=width,
            height=height,
            include_segmentation=include_segmentation,
        )
        files = {"annotations": write_json(Path(out_dir) / "annotations.json", payload)}
    elif kind == "yolo":
        files = write_yolo(
            out_dir, instances, label_list, image_stem=stem, width=width, height=height
        )
    else:  # voc
        files = write_voc(
            out_dir,
            instances,
            label_list,
            image_name=name,
            image_stem=stem,
            width=width,
            height=height,
        )
    return {"format": kind, "instances": len(instances), "files": files}
