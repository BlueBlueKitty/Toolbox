"""Regression tests for the GAMMA converter batch task.

``tasks.py`` imports QGIS, so this module installs a minimal ``QgsTask`` stand-in
through ``sys.modules`` (restored by the fixture) and exercises the real task
logic without a QGIS runtime.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest


PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "qgis_plugins"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


class _FakeQgsTask:
    """Minimal ``QgsTask`` stand-in: no threads, no Qt."""

    CanCancel = 1

    def __init__(self, name: str = "", flags: int = 0) -> None:
        self.name = name
        self.flags = flags
        self.progress = 0.0
        self.canceled = False

    def isCanceled(self) -> bool:
        return self.canceled

    def setProgress(self, value: float) -> None:
        self.progress = float(value)


@pytest.fixture
def batch_task_class(monkeypatch):
    """Import ``BatchVrtTask`` with a stubbed ``qgis.core.QgsTask``."""
    qgis_package = types.ModuleType("qgis")
    qgis_package.__path__ = []
    core_module = types.ModuleType("qgis.core")
    core_module.QgsTask = _FakeQgsTask
    monkeypatch.setitem(sys.modules, "qgis", qgis_package)
    monkeypatch.setitem(sys.modules, "qgis.core", core_module)
    # Another test module may already have imported ``tasks`` against a
    # different QgsTask stand-in, so rebind it to this stub.
    monkeypatch.delitem(sys.modules, "toolbox_gamma_converter.tasks", raising=False)
    return importlib.import_module("toolbox_gamma_converter.tasks").BatchVrtTask


def _make_complex_scene(directory: Path) -> Path:
    """Create a tiny complex float32 interferogram with its PAR sidecar."""
    width, height = 4, 2
    binary = directory / "scene.int"
    binary.write_bytes(b"\x00" * (width * height * 8))
    # GAMMA labels complex interferograms as FLOAT, which is exactly the case
    # that used to be mis-detected as float32.
    (directory / "scene.int.par").write_text(
        f"range_samples: {width}\nazimuth_lines: {height}\nimage_format: FLOAT\n",
        encoding="utf-8",
    )
    return binary


def _run(batch_task_class, binary: Path, **overrides):
    options = {
        "data_format": "auto",
        "par_file": None,
        "width": None,
        "height": None,
        "byte_order": "MSB",
        "header_offset": 0,
        "overwrite": False,
        "derived_display": False,
    }
    options.update(overrides)
    task = batch_task_class([binary], **options)
    assert task.run() is True
    return task.results


def test_existing_raw_vrt_is_reused_instead_of_failing(tmp_path, batch_task_class):
    binary = _make_complex_scene(tmp_path)

    first = _run(batch_task_class, binary)
    assert first[0]["status"] == "success"
    assert first[0]["format"] == "cpxfloat32"
    assert Path(first[0]["vrt"]).is_file()

    second = _run(batch_task_class, binary)

    assert [item["status"] for item in second] == ["existing"]
    assert second[0]["vrt"] == first[0]["vrt"]
    assert "已存在" in second[0]["message"]
    assert second[0]["binary"] == str(binary)


def test_existing_angle_output_is_reused(tmp_path, batch_task_class):
    binary = _make_complex_scene(tmp_path)

    first = _run(batch_task_class, binary, derived_display=True)
    assert first[0]["status"] == "success"
    assert first[0]["display_kind"] == "angle"
    assert first[0]["vrt"].endswith(".angle.vrt")
    assert Path(first[0]["vrt"]).is_file()

    second = _run(batch_task_class, binary, derived_display=True)

    assert [item["status"] for item in second] == ["existing"]
    assert second[0]["vrt"] == first[0]["vrt"]


def test_overwrite_flag_regenerates_the_output(tmp_path, batch_task_class):
    binary = _make_complex_scene(tmp_path)
    _run(batch_task_class, binary)

    results = _run(batch_task_class, binary, overwrite=True)

    assert [item["status"] for item in results] == ["success"]


def test_broken_scene_is_still_reported_as_failed(tmp_path, batch_task_class):
    # No PAR sidecar and no manual dimensions: the file cannot be converted.
    binary = tmp_path / "broken.int"
    binary.write_bytes(b"\x00" * 64)

    results = _run(batch_task_class, binary)

    assert results[0]["status"] == "failed"
    assert "无法确定图像尺寸" in results[0]["error"]
