"""Dependency-free regression tests for the QGIS GAMMA plugin core."""

from __future__ import annotations

import ast
import math
from pathlib import Path
import struct

import pytest

from qgis_plugins.toolbox_gamma_converter.core import (
    AUTO_FORMAT,
    GammaRasterSpec,
    angle_binary_output_path,
    angle_vrt_output_path,
    db_binary_output_path,
    db_vrt_output_path,
    build_raster_spec,
    compute_slc_footprint,
    find_valid_par_for_binary,
    formats_matching_size,
    get_dimensions_from_par,
    guess_format_and_dimensions,
    is_auto_format,
    validate_dimensions,
    write_gamma_angle_vrt,
    write_gamma_db_vrt,
    write_gamma_vrt,
)


ROOT = Path(__file__).resolve().parents[1]
SAMPLE_COMPLEX_PAR = ROOT / "test" / "gamma" / "时序复数文件" / "20170712-20170805.int.flt.par"
SAMPLE_COMPLEX_BINARY = ROOT / "test" / "gamma" / "时序复数文件" / "20170712-20170805.int.flt"
SAMPLE_REAL_BINARY = ROOT / "test" / "gamma" / "时序非复数文件" / "20170701.vv.rmli"
SAMPLE_REAL_PAR = Path(f"{SAMPLE_REAL_BINARY}.par")


def _write_int_sample(directory: Path, *, width: int = 3, height: int = 2) -> tuple[Path, Path]:
    """Create a PAR/binary pair of a complex float interferogram."""
    binary = directory / "scene.int"
    binary.write_bytes(b"\x00" * (width * height * 8))
    par = directory / "scene.int.par"
    par.write_text(
        f"range_samples: {width}\nazimuth_lines: {height}\nimage_format: FLOAT\n",
        encoding="utf-8",
    )
    return binary, par


def test_float32_vrt_uses_gammas_big_endian_row_offsets(tmp_path):
    binary = tmp_path / "sample.float"
    binary.write_bytes(struct.pack(">6f", 1.0, 2.0, 3.0, 4.0, 5.0, 6.0))
    spec = GammaRasterSpec(binary, width=3, height=2, data_format="float32")

    vrt = write_gamma_vrt(spec)

    assert vrt == tmp_path / "sample.float.vrt"
    xml = vrt.read_text(encoding="utf-8")
    assert 'rasterXSize="3" rasterYSize="2"' in xml
    assert 'dataType="Float32"' in xml
    assert "<PixelOffset>4</PixelOffset>" in xml
    assert "<LineOffset>12</LineOffset>" in xml
    assert "<ByteOrder>MSB</ByteOrder>" in xml
    assert '<SourceFilename relativeToVRT="1">sample.float</SourceFilename>' in xml


def test_complex_and_little_endian_spec_size_validation(tmp_path):
    binary = tmp_path / "sample.int"
    binary.write_bytes(struct.pack("<4h", 1, 2, 3, 4))
    assert validate_dimensions(binary, 2, 1, "cpxint16")
    spec = build_raster_spec(
        binary,
        "cpxint16",
        width=2,
        height=1,
        byte_order="LSB",
    )
    vrt = write_gamma_vrt(spec)
    xml = vrt.read_text(encoding="utf-8")
    assert 'dataType="CInt16"' in xml
    assert "<PixelOffset>4</PixelOffset>" in xml
    assert "<ByteOrder>LSB</ByteOrder>" in xml


def test_matching_par_resolves_real_sample_dimensions():
    assert SAMPLE_REAL_BINARY.is_file()
    assert get_dimensions_from_par(SAMPLE_REAL_PAR) == (11137, 4187)
    par_file, dimensions = find_valid_par_for_binary(SAMPLE_REAL_BINARY, "float32")
    assert par_file == SAMPLE_REAL_PAR
    assert dimensions == (11137, 4187)


def test_slc_footprint_matches_existing_toolbox_solver():
    footprint = compute_slc_footprint(SAMPLE_COMPLEX_PAR)
    expected = {
        "UL": (112.48883473140086, 38.57554831833187),
        "UR": (115.38711548862007, 38.97390779180742),
        "LR": (115.99166713930119, 36.01091018169017),
        "LL": (113.20971332488962, 35.60994320811804),
    }
    for key, (expected_lon, expected_lat) in expected.items():
        lon, lat = footprint.corners[key]
        assert lon == pytest.approx(expected_lon, abs=1e-8)
        assert lat == pytest.approx(expected_lat, abs=1e-8)


def test_existing_vrt_is_not_overwritten_without_explicit_flag(tmp_path):
    binary = tmp_path / "sample.raw"
    binary.write_bytes(struct.pack(">f", 1.0))
    spec = GammaRasterSpec(binary, width=1, height=1, data_format="float32")
    write_gamma_vrt(spec)
    with pytest.raises(FileExistsError):
        write_gamma_vrt(spec)
    write_gamma_vrt(spec, overwrite=True)


def test_db_vrt_streams_real_intensity_only(tmp_path):
    real_binary = tmp_path / "power.float"
    real_binary.write_bytes(struct.pack(">4f", 1.0, 10.0, 0.0, -2.0))
    real_spec = GammaRasterSpec(real_binary, width=4, height=1, data_format="float32")

    real_vrt = write_gamma_db_vrt(real_spec)

    assert real_vrt == db_vrt_output_path(real_binary)
    assert not real_binary.with_name(real_binary.name + ".vrt").exists()
    real_values = struct.unpack(">4f", db_binary_output_path(real_binary).read_bytes())
    assert real_values == pytest.approx((0.0, 10.0, -120.0, -120.0), abs=1e-5)
    assert 'dataType="Float32"' in real_vrt.read_text(encoding="utf-8")


def test_db_vrt_rejects_complex_input_and_angle_vrt_uses_radians(tmp_path):
    complex_binary = tmp_path / "slc.cpx"
    complex_binary.write_bytes(struct.pack(">4f", 3.0, 4.0, 1.0, 0.0))
    complex_spec = GammaRasterSpec(complex_binary, width=2, height=1, data_format="cpxfloat32")

    with pytest.raises(ValueError, match="只有 float32 或 float64"):
        write_gamma_db_vrt(complex_spec)

    angle_vrt = write_gamma_angle_vrt(complex_spec)

    assert angle_vrt == angle_vrt_output_path(complex_binary)
    assert not complex_binary.with_name(complex_binary.name + ".vrt").exists()
    complex_values = struct.unpack(">2f", angle_binary_output_path(complex_binary).read_bytes())
    assert complex_values == pytest.approx((math.atan2(4.0, 3.0), 0.0), abs=1e-5)


def test_auto_format_detects_complex_int_sample():
    """A GAMMA ``.int`` product is complex although its PAR says ``FLOAT``."""
    assert SAMPLE_COMPLEX_BINARY.is_file()
    assert get_dimensions_from_par(SAMPLE_COMPLEX_PAR) == (2280, 2400)

    guess = guess_format_and_dimensions(SAMPLE_COMPLEX_BINARY)
    assert guess is not None
    assert guess.data_format == "cpxfloat32"
    assert (guess.width, guess.height) == (2280, 2400)
    assert guess.par_path == SAMPLE_COMPLEX_PAR
    assert guess.is_ambiguous
    assert "cpxfloat32" in guess.reason

    spec = build_raster_spec(SAMPLE_COMPLEX_BINARY, AUTO_FORMAT)
    assert spec.data_format == "cpxfloat32"
    assert spec.bytes_per_pixel == 8
    assert spec.expected_file_size == SAMPLE_COMPLEX_BINARY.stat().st_size


def test_auto_format_equals_none_and_size_class_matching(tmp_path):
    binary, par = _write_int_sample(tmp_path)
    assert is_auto_format(None)
    assert is_auto_format("auto")
    assert not is_auto_format("float32")
    # Both formats share eight bytes per pixel, so only hints can decide.
    assert formats_matching_size(binary, 3, 2) == ["cpxfloat32", "float64"]

    spec = build_raster_spec(binary, None)
    assert spec.data_format == "cpxfloat32"
    assert spec.par_path == par
    assert (spec.width, spec.height) == (3, 2)


def test_auto_format_keeps_real_intensity_products_real(tmp_path):
    binary = tmp_path / "scene.mli"
    binary.write_bytes(b"\x00" * (4 * 2 * 4))
    (tmp_path / "scene.mli.par").write_text(
        "range_samples: 4\nazimuth_lines: 2\nimage_format: FLOAT\n",
        encoding="utf-8",
    )

    spec = build_raster_spec(binary, AUTO_FORMAT)

    assert spec.data_format == "float32"
    # int32 and cpxint16 also occupy four bytes per pixel.
    assert formats_matching_size(binary, 4, 2) == ["float32", "int32", "cpxint16"]


def test_explicit_wrong_format_reports_the_detected_alternative(tmp_path):
    binary, _ = _write_int_sample(tmp_path)

    with pytest.raises(ValueError, match="cpxfloat32"):
        build_raster_spec(binary, "float32")


def test_auto_format_uses_manual_dimensions_without_any_par(tmp_path):
    binary = tmp_path / "scene.raw"
    binary.write_bytes(b"\x00" * (4 * 2 * 8))

    spec = build_raster_spec(binary, AUTO_FORMAT, width=4, height=2)

    assert spec.data_format == "cpxfloat32"
    assert spec.par_path is None


def test_core_has_no_external_runtime_imports():
    source_path = ROOT / "qgis_plugins" / "toolbox_gamma_converter" / "core.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert not imported_roots.intersection({"numpy", "osgeo", "qgis", "requests", "shapely", "cv2"})
