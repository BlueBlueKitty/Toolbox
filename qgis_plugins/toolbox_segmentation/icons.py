"""Material Icons 图标渲染（与 GAMMA 插件同源实现，各插件各自持有一份，互不 import）。

**用图标名而不是码位**：这套字体是按名字连字渲染的（桌面版也是 ``drawText(..., "auto_fix_high")``），
码位会随版本漂移 —— 之前用 ``\\ue3b1`` 渲染出来的根本不是魔法棒（是相机），
所以这里统一走 :data:`ICONS` 里的名字，且每个名字都用 ``spikes/probe_icons.py`` 渲染核对过。
"""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import QPointF, Qt
from qgis.PyQt.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
)

#: 图标名 → Material Icons 连字名（全部经渲染核对，见 spikes/probe_icons.py）
ICONS: dict[str, str] = {
    "sidebar": "view_sidebar",
    "undo": "undo",
    "redo": "redo",
    "select": "ads_click",
    "magic_wand": "auto_fix_high",       # 带星魔法棒
    "brush": "brush",                    # 笔刷
    "eraser": "ink_eraser",              # 橡皮擦
    "rectangle": "crop_square",          # 矩形
    "polygon": "gesture",                # 多边形
    "freehand": "gesture",               # 连续绘制
    "save": "save",                      # 保存工程
    "open_project": "folder_open",
    "save_results": "save_alt",          # 保存分割成果
    "import_mask": "grid_on",             # 导入 Mask
    "export": "ios_share",                # 导出
    "import_export": "ios_share",        # 导入 / 导出菜单
    "import_image": "image",             # 导入底图/图像
    "export_vector": "polyline",         # 导出矢量
    "export_dataset": "dataset",         # 导出数据集
    "restore": "restore",                # 恢复分割结果
    "compare": "open_in_new",            # 独立并排窗口
    "confirm": "check",                  # 确认预览
    "cancel": "close",                   # 取消预览
    "single_selection": "radio_button_checked",
    "merge_selection": "playlist_add",   # 合并选取
    "layers": "layers",
    "cat_brush": "brush",
    "cat_eraser": "ink_eraser",
    "pixel_info": "category",            # 像素信息
    "visibility": "visibility",
    "clear_mask": "delete_sweep",
    "add": "add",
}

_MATERIAL_FONT_ID: int | None = None


def _material_font(pixel_size: int = 22) -> QFont | None:
    global _MATERIAL_FONT_ID
    plugin_font = (
        Path(__file__).resolve().parent / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
    )
    repository_font = (
        Path(__file__).resolve().parents[2] / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
    )
    font_path = plugin_font if plugin_font.is_file() else repository_font
    if not font_path.is_file():
        return None
    if _MATERIAL_FONT_ID is None:
        _MATERIAL_FONT_ID = QFontDatabase.addApplicationFont(str(font_path))
    if _MATERIAL_FONT_ID < 0:
        return None
    families = QFontDatabase.applicationFontFamilies(_MATERIAL_FONT_ID)
    if not families:
        return None
    font = QFont(families[0])
    font.setPixelSize(int(pixel_size))
    return font


def _transparent_color():
    """PyQt6 只暴露作用域枚举 ``Qt.GlobalColor``。"""
    global_color = getattr(Qt, "GlobalColor", Qt)
    color = getattr(global_color, "transparent", None)
    if color is None:
        return QColor(0, 0, 0, 0)
    return color


def _center_alignment():
    return getattr(getattr(Qt, "AlignmentFlag", Qt), "AlignCenter")


def is_ligature(glyph: str) -> bool:
    """判断这个字形名在字体里是否是**真连字**。

    判定依据是字宽：连字命中时整串名字只占一个字形宽度（≈ pixelSize）；
    没命中时 Qt 按字母排版，宽度是各字母之和（``ink_eraser`` 实测 240 = 10×24）。
    这套字体里只有 ``ink_eraser`` 不是连字，所以橡皮擦改成手绘（与桌面版一致）。
    """
    font = _material_font(24)
    if font is None:
        return False
    try:
        return QFontMetrics(font).horizontalAdvance(glyph) <= 24 * 1.6
    except Exception:  # pragma: no cover
        return False


def _eraser_pixmap(size: int, color: str) -> QPixmap:
    """手绘橡皮擦图标（桌面版同样手绘，因为字体里没有 ``ink_eraser`` 连字）。"""
    pixmap = QPixmap(size, size)
    pixmap.fill(_transparent_color())
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 20.0
    painter.setPen(QPen(QColor(color), max(1.0, 2.0 * scale)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    for index, (x, y) in enumerate(((5, 13), (12, 6), (16, 10), (9, 17), (5, 13))):
        if index == 0:
            path.moveTo(x * scale, y * scale)
        else:
            path.lineTo(x * scale, y * scale)
    painter.drawPath(path)
    painter.drawLine(QPointF(8 * scale, 16 * scale), QPointF(17 * scale, 16 * scale))
    painter.end()
    return pixmap


def material_pixmap(glyph: str, *, size: int = 32, color: str = "#455A64") -> QPixmap:
    """把一个 Material Icons 字形渲染成方形图标（``ink_eraser`` 走手绘）。"""
    size = max(8, int(size))
    if glyph == "ink_eraser":
        return _eraser_pixmap(size, color)
    pixmap = QPixmap(size, size)
    pixmap.fill(_transparent_color())
    font = _material_font(max(8, round(size * 0.7)))
    if font is None:
        return pixmap
    painter = QPainter(pixmap)
    painter.setPen(QColor(color))
    painter.setFont(font)
    painter.drawText(pixmap.rect(), _center_alignment(), glyph)
    painter.end()
    return pixmap


def icon(glyph_key: str, *, color: str = "#455A64") -> QIcon:
    """按工具名渲染图标，并应用桌面版对应工具的旋转角度。"""
    if glyph_key == "workspace":
        return QIcon(str(Path(__file__).with_name("icon.svg")))
    pixmap = material_pixmap(ICONS.get(glyph_key, glyph_key), color=color)
    # 与桌面版绘制工具栏使用同一方向，标签面板的笔刷图标无需旋转。
    rotation = {"magic_wand": -90, "brush": 90}.get(glyph_key, 0)
    if rotation:
        pixmap = pixmap.transformed(
            QTransform().rotate(rotation), Qt.TransformationMode.SmoothTransformation
        )
    return QIcon(pixmap)
