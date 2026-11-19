"""标注图层：普通 QGIS 面图层，用户用**原生数字化/顶点工具**编辑它。

角色（方案 §2.1）：**绘制输入 + 轮廓显示**。它的几何会被烧录进 Mask；
Mask 才是唯一权威数据，像素编辑不会反向改它（除非用户显式"从 Mask 刷新矢量"）。

字段：``label_id``、``label``、``source_tool``、``pixel_area``、``updated_at``、``burned_at``。
"""

from __future__ import annotations

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsDefaultValue,
    QgsEditorWidgetSetup,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFillSymbol,
    QgsRendererCategory,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QMetaType
from qgis.PyQt.QtGui import QColor

from ..core.models import AnnotationRecord, LabelClass, utc_now_iso
from .geometry_ops import geometry_to_pixel_rings

FIELD_DEFINITIONS: list[tuple[str, object]] = [
    ("label_id", QMetaType.Type.Int),
    ("label", QMetaType.Type.QString),
    ("source_tool", QMetaType.Type.QString),
    ("pixel_area", QMetaType.Type.Double),
    ("updated_at", QMetaType.Type.QString),
    ("burned_at", QMetaType.Type.QString),
]

DEFAULT_CRS_AUTHID = "EPSG:3857"


def _default_symbol(color: str) -> QgsFillSymbol:
    symbol = QgsFillSymbol.createSimple(
        {
            "color": "0,0,0,0",
            "outline_color": color,
            "outline_width": "0.4",
            "outline_style": "solid",
        }
    )
    return symbol


class AnnotationLayer:
    """封装"分割标注"面图层：建层、字段、分类渲染、默认标签值。"""

    def __init__(
        self,
        *,
        name: str = "分割标注",
        crs_authid: str = DEFAULT_CRS_AUTHID,
        path: str | None = None,
        layer_name: str = "annotations",
        existing_layer=None,
    ) -> None:
        self.name = name
        if existing_layer is not None and existing_layer.isValid():
            # 接管工程里已有的标注图层（插件重载后不重复建层）
            self.layer = existing_layer
        else:
            definition = "&".join(
                f"field={field_name}:{self._type_name(data_type)}"
                for field_name, data_type in FIELD_DEFINITIONS
                if field_name != "label_id"
            )
            uri = f"Polygon?crs={crs_authid}&field=label_id:integer&{definition}"
            self.layer = QgsVectorLayer(uri, name, "memory")
            if path:
                # 有 已保存的 GPKG 标注文件时优先用它（可被 QGIS 原生编辑/导出）
                candidate = QgsVectorLayer(f"{path}|layername={layer_name}", name, "ogr")
                if candidate.isValid():
                    self.layer = candidate
        if not self.layer.isValid():
            raise RuntimeError(f"无法创建标注图层: {name}")
        self.layer.setCustomProperty("toolbox_segmentation/role", "annotations")
        self._ensure_fields()
        self.set_labels([])

    # ------------------------------------------------------------------ 字段
    @staticmethod
    def _type_name(data_type) -> str:
        if data_type == QMetaType.Type.Double:
            return "double"
        return "string"

    def _ensure_fields(self) -> None:
        """补齐缺失字段（打开既有 GPKG 时可能缺列）。"""
        existing = {field.name() for field in self.layer.fields()}
        missing = [
            QgsField(field_name, data_type)
            for field_name, data_type in FIELD_DEFINITIONS
            if field_name not in existing
        ]
        if not missing:
            return
        provider = self.layer.dataProvider()
        provider.addAttributes(missing)
        self.layer.updateFields()

    def field_index(self, field_name: str) -> int:
        return self.layer.fields().indexOf(field_name)

    @property
    def label_field_index(self) -> int:
        return self.field_index("label_id")

    # ------------------------------------------------------------------ 渲染
    def set_labels(self, labels: list[LabelClass]) -> None:
        """按标签表刷新分类渲染（面要素按 ``label_id`` 上色）。"""
        categories: list[QgsRendererCategory] = []
        if not labels:
            categories.append(
                QgsRendererCategory(0, _default_symbol("#94a3b8"), "未分类")
            )
        for label in labels:
            color = QColor(str(label.color))
            if not color.isValid():
                color = QColor("#94a3b8")
            symbol = _default_symbol(color.name())
            symbol.setOpacity(0.35)
            categories.append(
                QgsRendererCategory(int(label.id), symbol, f"{label.name} ({label.id})")
            )
        renderer = QgsCategorizedSymbolRenderer("label_id", categories)
        self.layer.setRenderer(renderer)

    def set_value_map(self, labels: list[LabelClass]) -> None:
        """给 ``label_id`` 配值映射控件（属性表里直接按类别名选择）。"""
        index = self.label_field_index
        if index < 0:
            return
        mapping = [
            {label.name: int(label.id)} for label in labels if int(label.id) > 0
        ]
        try:
            self.layer.setEditorWidgetSetup(
                index, QgsEditorWidgetSetup("ValueMap", {"map": mapping})
            )
        except Exception:  # pragma: no cover - 值映射配置失败不影响主流程
            pass

    def refresh_labels(
        self, labels: list[LabelClass], active_label_id: int | None = None
    ) -> None:
        """标签表变化后一次性刷新：分类渲染 + 值映射 + 活动标签默认值。"""
        self.set_labels(labels)
        self.set_value_map(labels)
        if active_label_id is not None:
            self.set_active_label(active_label_id, labels)

    # ------------------------------------------------------------------ 交互
    def set_active_label(self, label_id: int | None, labels: list[LabelClass] | None = None) -> None:
        """让 QGIS 原生数字化工具画出的新要素自动带上活动标签。

        手段：给 ``label_id`` 设默认值表达式 + 值映射控件（属性表里直接选类别名）。
        """
        index = self.label_field_index
        if index < 0:
            return
        if label_id is None:
            self.layer.setDefaultValueDefinition(index, QgsDefaultValue())
        else:
            self.layer.setDefaultValueDefinition(index, QgsDefaultValue(str(int(label_id))))
        if labels:
            self.set_value_map(labels)

    # ------------------------------------------------------------------ 读取
    def feature(self, feature_id: int) -> QgsFeature | None:
        """按 fid 取要素（包含编辑缓冲里尚未提交的要素）。"""
        try:
            candidate = self.layer.getFeature(feature_id)  # QGIS 4.x：单参数、直接返回要素
            if candidate is not None and candidate.isValid():
                return candidate
        except TypeError:  # pragma: no cover - 老版本两参数写法
            feature = QgsFeature()
            if self.layer.getFeature(feature_id, feature):
                return feature
        request = QgsFeatureRequest().setFilterFid(feature_id)
        for candidate in self.layer.getFeatures(request):
            return candidate
        return None

    def wkt_and_label(self, feature_id: int) -> tuple[str, int, str] | None:
        """返回 ``(wkt, label_id, source_tool)``；取不到时返回 None。"""
        feature = self.feature(feature_id)
        if feature is None or not feature.hasGeometry():
            return None
        geometry = feature.geometry()
        if geometry is None or geometry.isEmpty():
            return None
        label_index = self.label_field_index
        label_id = int(feature.attributes()[label_index] or 0) if label_index >= 0 else 0
        source_index = self.field_index("source_tool")
        source_tool = (
            str(feature.attributes()[source_index] or "polygon")
            if source_index >= 0
            else "polygon"
        )
        return geometry.asWkt(), label_id, source_tool

    def records(self, geotransform) -> list[AnnotationRecord]:
        """把所有要素读成像素空间的标注记录（导出/刷新用）。"""
        records: list[AnnotationRecord] = []
        label_index = self.label_field_index
        source_index = self.field_index("source_tool")
        for feature in self.layer.getFeatures():
            if not feature.hasGeometry():
                continue
            geometry = feature.geometry()
            if geometry is None or geometry.isEmpty():
                continue
            exterior, holes = geometry_to_pixel_rings(geometry, geotransform)
            if len(exterior) < 3:
                continue
            attributes = feature.attributes()
            label_id = int(attributes[label_index] or 0) if label_index >= 0 else 0
            if label_id <= 0:
                continue
            source_tool = (
                str(attributes[source_index] or "polygon") if source_index >= 0 else "polygon"
            )
            record = AnnotationRecord.from_rings(
                label_id=label_id,
                exterior=exterior,
                holes=holes,
                source_tool=source_tool,
                record_id=str(feature.id()),
            )
            records.append(record)
        return records

    def update_burn_stamp(self, feature_id: int) -> None:
        """记录要素的烧录时间（不产生几何编辑会话，仅属性更新）。"""
        index = self.field_index("burned_at")
        if index < 0:
            return
        values = {index: utc_now_iso()}
        self.layer.dataProvider().changeAttributeValues({feature_id: values})
