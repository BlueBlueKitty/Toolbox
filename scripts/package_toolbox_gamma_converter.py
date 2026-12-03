"""Package the standalone GAMMA converter directory as a QGIS plugin ZIP.

The script uses only Python's standard library and is intentionally runnable
from any Python interpreter; the resulting plugin itself runs inside QGIS.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "qgis_plugins" / "toolbox_gamma_converter"
FONT_PATH = ROOT / "resources" / "fonts" / "MaterialIcons-Regular.ttf"
MATERIAL_ICONS_LICENSE = FONT_PATH.with_name("MaterialIcons-LICENSE.txt")


def build_archive(output_path: Path) -> Path:
    if not PLUGIN_DIR.is_dir():
        raise FileNotFoundError(f"插件目录不存在: {PLUGIN_DIR}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(PLUGIN_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            archive.write(path, Path(PLUGIN_DIR.name) / path.relative_to(PLUGIN_DIR))
        archive.write(MATERIAL_ICONS_LICENSE, Path(PLUGIN_DIR.name) / MATERIAL_ICONS_LICENSE.name)
        if FONT_PATH.is_file():
            archive.write(
                FONT_PATH,
                Path(PLUGIN_DIR.name) / "resources" / "fonts" / FONT_PATH.name,
            )
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Package Toolbox GAMMA Converter for QGIS")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=ROOT / "dist" / "toolbox_gamma_converter.zip",
    )
    args = parser.parse_args()
    output = build_archive(args.output.resolve())
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
