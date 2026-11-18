"""坐标系换算工具：画布 CRS ↔ 栅格/矢量图层 CRS。

**为什么必须有它**（真机反馈 #2）：魔法棒的取像素与预览、笔刷盖章、矩形/多边形绘制
都发生在"画布坐标"里，而 Mask/标注图层有自己的 CRS。当 QGIS 工程 CRS 与影像 CRS
不一致（例如影像是 UTM、工程是 WGS84）时，把画布坐标直接当栅格坐标用会**整体错位**
——预览框与 Mask 差一大截，取到的像素也是错的位置。

统一约定：**像素运算一律在图层 CRS 里做**，只在"用户交互边界"换算一次。
"""

from __future__ import annotations

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
)


def _transform(source, target) -> QgsCoordinateTransform | None:
    """构造坐标变换；任一侧无效或相同则返回 None（表示无需变换）。"""
    if source is None or target is None:
        return None
    try:
        if not source.isValid() or not target.isValid():
            return None
        if source == target:
            return None
        return QgsCoordinateTransform(source, target, QgsProject.instance())
    except Exception:  # pragma: no cover - 极端情况
        return None


def transform_point(
    point: QgsPointXY,
    source: QgsCoordinateReferenceSystem | None,
    target: QgsCoordinateReferenceSystem | None,
) -> QgsPointXY:
    """点坐标换算（无效/相同时原样返回）。"""
    transform = _transform(source, target)
    if transform is None:
        return QgsPointXY(point)
    try:
        return transform.transform(QgsPointXY(point))
    except Exception:  # pragma: no cover - 变换失败时保持原值，避免崩溃
        return QgsPointXY(point)


def transform_geometry(
    geometry: QgsGeometry,
    source: QgsCoordinateReferenceSystem | None,
    target: QgsCoordinateReferenceSystem | None,
) -> QgsGeometry:
    """几何换算（无效/相同时原样返回；出错时返回原几何）。"""
    transform = _transform(source, target)
    if transform is None or geometry is None or geometry.isEmpty():
        return QgsGeometry(geometry) if geometry is not None else QgsGeometry()
    result = QgsGeometry(geometry)
    try:
        result.transform(transform)
    except Exception:  # pragma: no cover
        return QgsGeometry(geometry)
    return result


def transform_rect(
    rect: QgsRectangle,
    source: QgsCoordinateReferenceSystem | None,
    target: QgsCoordinateReferenceSystem | None,
) -> QgsRectangle:
    """范围换算（取变换后的外接矩形，够用且稳定）。"""
    transform = _transform(source, target)
    if transform is None or rect is None or rect.isEmpty():
        return QgsRectangle(rect) if rect is not None else QgsRectangle()
    try:
        return transform.transformBoundingBox(rect)
    except Exception:  # pragma: no cover
        return QgsRectangle(rect)
