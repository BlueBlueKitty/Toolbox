"""从 Material Icons 字体里读出「图标名 → codepoint」的精确映射。

Material Icons 用 GSUB 连字（liga）把名字映射到字形，字形再从 cmap 反查码位。
用法：.venv\\Scripts\\python.exe spikes/dump_icon_names.py [名字...]
"""

from __future__ import annotations

import sys
from pathlib import Path

from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / "resources" / "fonts" / "MaterialIcons-Regular.ttf"

WANTED = [
    # 工具
    "auto_fix_high", "auto_fix_normal", "auto_fix_off", "colorize", "highlight_alt",
    "brush", "format_paint", "edit", "create", "draw",
    "ink_eraser", "cleaning_services", "backspace", "format_color_reset", "layers_clear",
    # 形状
    "crop_square", "crop_din", "crop_free", "rectangle", "check_box_outline_blank",
    "pentagon", "polyline", "category", "change_history", "hexagon", "timeline",
    # 文件与数据
    "save", "save_alt", "folder_open", "folder", "upload", "download", "upload_file",
    "download_file", "input", "output", "image", "add_photo_alternate", "terrain", "map",
    "layers", "dataset", "storage", "file_upload", "file_download",
    # 标签与面板
    "label", "sell", "local_offer", "bookmark", "tune", "settings", "palette",
    "visibility", "visibility_off", "add", "add_circle", "delete", "check", "close",
    "undo", "redo", "playlist_add", "merge_type", "call_merge", "compare",
    "vertical_split", "view_column", "open_in_new", "picture_in_picture", "tab",
    # 其他
    "info", "help", "refresh", "sync", "sync_alt", "link", "grid_on", "zoom_in",
]


def build_mapping(font: TTFont) -> dict[str, int]:
    """把 GSUB 连字名映射到 codepoint。"""
    cmap = font.getBestCmap()  # codepoint -> glyph name
    glyph_to_code = {glyph: code for code, glyph in cmap.items()}
    mapping: dict[str, int] = {}
    if "GSUB" not in font:
        return mapping
    table = font["GSUB"].table
    if not getattr(table, "FeatureList", None):
        return mapping
    lookups = table.LookupList.Lookup if getattr(table, "LookupList", None) else []
    ligature_lookups = []
    for record in table.FeatureList.FeatureRecord:
        if record.FeatureTag != "liga":
            continue
        for index in record.Feature.LookupListIndex:
            if index < len(lookups):
                ligature_lookups.append(lookups[index])
    for lookup in ligature_lookups:
        for subtable in getattr(lookup, "SubTable", []):
            for first_glyph, ligature_set in getattr(subtable, "ligatures", {}).items():
                for ligature in ligature_set:
                    name = ligature.LigGlyph
                    # 连字字形名就是图标名（Material Icons 的习惯）
                    if name in glyph_to_code:
                        mapping[name] = glyph_to_code[name]
                    # 组件名与字形名不一致时，用组件首字形的码位兜底
                    elif name.startswith("uni") and first_glyph in glyph_to_code:
                        mapping[name] = glyph_to_code[first_glyph]
    return mapping


def main() -> int:
    if not FONT.is_file():
        print(f"找不到字体: {FONT}")
        return 1
    font = TTFont(str(FONT))
    mapping = build_mapping(font)
    print(f"字体: {FONT.name}；连字映射 {len(mapping)} 条")
    requested = sys.argv[1:] or WANTED
    found: dict[str, int] = {}
    missing: list[str] = []
    for name in requested:
        code = mapping.get(name)
        if code is None:
            missing.append(name)
        else:
            found[name] = code
    for name, code in found.items():
        print(f"  {name:26s} U+{code:04X}  \\u{code:04x}  {chr(code)}")
    if missing:
        print(f"字体里没有的名字({len(missing)}): {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
