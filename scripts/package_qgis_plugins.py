"""Build self-contained QGIS plugin ZIPs without importing QGIS."""

import argparse
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = (
    "toolbox_dem_terrain",
    "toolbox_gamma_converter",
    "toolbox_local_analysis",
    "toolbox_raster_acquisition",
    "toolbox_segmentation",
    "toolbox_tiff_boundary",
)
FONTS = ROOT / "resources" / "fonts"
PLUGINS_WITH_FONT = {"toolbox_gamma_converter", "toolbox_segmentation"}


def build_archives(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for name in PLUGINS:
        source = ROOT / "qgis_plugins" / name
        for required in ("__init__.py", "plugin.py", "metadata.txt", "icon.svg"):
            if not (source / required).is_file():
                raise FileNotFoundError(source / required)

        destination = output / f"{name}.zip"
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(source.rglob("*")):
                relative = path.relative_to(source)
                if not path.is_file() or any(
                    part.startswith(".") or part == "__pycache__" for part in relative.parts
                ) or path.suffix in {".pyc", ".pyo"}:
                    continue
                archive.write(path, Path(name) / relative)
            archive.write(FONTS / "MaterialIcons-LICENSE.txt", f"{name}/MaterialIcons-LICENSE.txt")
            if name in PLUGINS_WITH_FONT:
                font = FONTS / "MaterialIcons-Regular.ttf"
                archive.write(font, f"{name}/resources/fonts/{font.name}")

        with zipfile.ZipFile(destination) as archive:
            if (bad_entry := archive.testzip()) is not None:
                raise RuntimeError(f"{destination}: corrupt ZIP entry {bad_entry}")
        print(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    build_archives(parser.parse_args().output)
