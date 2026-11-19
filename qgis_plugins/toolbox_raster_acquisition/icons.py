"""Material Icons rendered with QGIS' own Qt binding."""
from pathlib import Path
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPixmap

_FONT_FAMILY = None


def material_icon(glyph):
    """Render a ligature from this self-contained plugin's bundled font."""
    global _FONT_FAMILY
    if _FONT_FAMILY is None:
        path = Path(__file__).parent/'resources/fonts/MaterialIcons-Regular.ttf'
        font_id = QFontDatabase.addApplicationFont(str(path))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if not families:
            return QIcon()
        _FONT_FAMILY = families[0]
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    font = QFont(_FONT_FAMILY); font.setPixelSize(24)
    painter.setFont(font); painter.setPen(QColor('#455a64'))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, glyph)
    painter.end()
    return QIcon(pixmap)
