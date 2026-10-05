"""Small Material Icons renderer used by the plugin UI."""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPixmap


_MATERIAL_FONT_ID: int | None = None


def _material_font(pixel_size: int = 22) -> QFont | None:
    global _MATERIAL_FONT_ID
    plugin_font = Path(__file__).resolve().parent / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
    repository_font = Path(__file__).resolve().parents[2] / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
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
    """Return a fully transparent color for this Qt binding.

    PyQt6 only exposes the scoped ``Qt.GlobalColor`` enum.
    """
    global_color = getattr(Qt, "GlobalColor", Qt)
    color = getattr(global_color, "transparent", None)
    if color is None:
        return QColor(0, 0, 0, 0)
    return color


def _center_alignment():
    return getattr(getattr(Qt, "AlignmentFlag", Qt), "AlignCenter")


def material_pixmap(glyph: str, *, size: int = 32, color: str = "#455A64") -> QPixmap:
    """Render one Material Icons glyph into a square pixmap.

    ``size`` is the square edge in pixels; the glyph itself is drawn at about
    seventy percent of it, which matches the historical 32 px icon look.
    """
    size = max(8, int(size))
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


def material_icon(glyph: str, *, color: str = "#455A64") -> QIcon:
    """Render one Material Icons glyph without an icon package dependency."""
    return QIcon(material_pixmap(glyph, size=32, color=color))
