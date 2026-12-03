"""Build three self-contained QGIS plugin ZIPs without importing QGIS."""
from pathlib import Path
import argparse
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ('toolbox_local_analysis', 'toolbox_tiff_boundary', 'toolbox_raster_acquisition')
MATERIAL_ICONS_LICENSE = ROOT/'resources/fonts/MaterialIcons-LICENSE.txt'


def build_archives(output):
    output = Path(output); output.mkdir(parents=True, exist_ok=True)
    results = []
    for name in PLUGINS:
        source = ROOT/'qgis_plugins'/name
        for required in ('__init__.py', 'plugin.py', 'metadata.txt', 'README.md', 'icon.svg'):
            if not (source/required).is_file(): raise FileNotFoundError(source/required)
        destination = output/(name+'.zip')
        with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(source.rglob('*')):
                if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
                    archive.write(path, Path(name)/path.relative_to(source))
            archive.write(MATERIAL_ICONS_LICENSE, Path(name)/MATERIAL_ICONS_LICENSE.name)
        with zipfile.ZipFile(destination) as archive:
            if archive.testzip() is not None: raise RuntimeError(f'ZIP 校验失败: {destination}')
        results.append(destination)
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT/'dist')
    for archive in build_archives(parser.parse_args().output): print(archive)
