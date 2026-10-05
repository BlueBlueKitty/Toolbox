"""Dependency-free GAMMA parsing, validation, geolocation and VRT writing.

This module is deliberately independent from QGIS, NumPy and GDAL's Python
bindings.  It can therefore be tested with the standard Python interpreter,
while the QGIS adapter uses the VRT and geometry products created here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import math
import os
import re
import struct
import tempfile
from typing import Any, Callable, Iterable, Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape


GAMMA_FORMATS: dict[str, str] = {
    "float32": "32位浮点数 (float32)",
    "float64": "64位浮点数 (float64)",
    "int16": "16位整数 (int16)",
    "int32": "32位整数 (int32)",
    "uint8": "8位无符号整数 (uint8)",
    "cpxfloat32": "复数32位浮点 (cpxfloat32)",
    "cpxfloat64": "复数64位浮点 (cpxfloat64)",
    "cpxint16": "复数16位整数 (cpxint16)",
}

REAL_INTENSITY_FORMATS = frozenset({"float32", "float64"})
COMPLEX_PHASE_FORMATS = frozenset({"cpxfloat32", "cpxfloat64"})
DEFAULT_DB_FLOOR_DB = -120.0

# ``auto`` asks the plugin to derive the format instead of trusting the
# previously stored / default combo value.
AUTO_FORMAT = "auto"

# Complete combo-box content: automatic detection first, then every format.
FORMAT_CHOICES: dict[str, str] = {
    AUTO_FORMAT: "自动检测（依据 PAR、文件名与文件大小）",
    **GAMMA_FORMATS,
}

# Formats sharing one bytes-per-pixel value cannot be told apart by file size
# alone.  This order decides which one wins when no other hint is available;
# the common GAMMA products come first.
_FORMAT_TIE_BREAK_ORDER: tuple[str, ...] = (
    "float32",
    "cpxfloat32",
    "int16",
    "uint8",
    "int32",
    "float64",
    "cpxint16",
    "cpxfloat64",
)

# File-name tokens of the usual complex / real GAMMA products.  A GAMMA PAR
# writes ``image_format: FLOAT`` for complex interferograms as well, so the
# product name is often the only reliable hint.
_COMPLEX_NAME_TOKENS = frozenset(
    {"slc", "int", "intf", "ifg", "diff", "sim", "cpx", "complex", "fcomplex", "interferogram"}
)
_REAL_NAME_TOKENS = frozenset(
    {"mli", "rmli", "cc", "coh", "unw", "dem", "hgt", "ramp", "pwr", "ras", "real"}
)


_FORMAT_INFO: dict[str, dict[str, Any]] = {
    "uint8": {"element_bytes": 1, "complex": False, "vrt_type": "Byte"},
    "int16": {"element_bytes": 2, "complex": False, "vrt_type": "Int16"},
    "int32": {"element_bytes": 4, "complex": False, "vrt_type": "Int32"},
    "float32": {"element_bytes": 4, "complex": False, "vrt_type": "Float32"},
    "float64": {"element_bytes": 8, "complex": False, "vrt_type": "Float64"},
    "cpxint16": {"element_bytes": 2, "complex": True, "vrt_type": "CInt16"},
    "cpxfloat32": {"element_bytes": 4, "complex": True, "vrt_type": "CFloat32"},
    "cpxfloat64": {"element_bytes": 8, "complex": True, "vrt_type": "CFloat64"},
}

_BYTE_ORDER_ALIASES = {
    "MSB": "MSB",
    "BIG": "MSB",
    "BIG_ENDIAN": "MSB",
    "BE": "MSB",
    ">": "MSB",
    "LSB": "LSB",
    "LITTLE": "LSB",
    "LITTLE_ENDIAN": "LSB",
    "LE": "LSB",
    "<": "LSB",
}

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")


@dataclass(frozen=True)
class GammaRasterSpec:
    """Description of one row-major GAMMA raw raster."""

    binary_path: Path
    width: int
    height: int
    data_format: str
    byte_order: str = "MSB"
    header_offset: int = 0
    par_path: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "binary_path", Path(self.binary_path))
        if self.par_path is not None:
            object.__setattr__(self, "par_path", Path(self.par_path))
        object.__setattr__(self, "data_format", normalize_format(self.data_format))
        object.__setattr__(self, "byte_order", normalize_byte_order(self.byte_order))
        if int(self.width) < 1 or int(self.height) < 1:
            raise ValueError("图像宽度和高度必须是正整数")
        if int(self.header_offset) < 0:
            raise ValueError("文件头偏移不能为负数")
        object.__setattr__(self, "width", int(self.width))
        object.__setattr__(self, "height", int(self.height))
        object.__setattr__(self, "header_offset", int(self.header_offset))

    @property
    def is_complex(self) -> bool:
        return bool(_FORMAT_INFO[self.data_format]["complex"])

    @property
    def element_bytes(self) -> int:
        return int(_FORMAT_INFO[self.data_format]["element_bytes"])

    @property
    def bytes_per_pixel(self) -> int:
        return self.element_bytes * (2 if self.is_complex else 1)

    @property
    def expected_file_size(self) -> int:
        return self.header_offset + self.width * self.height * self.bytes_per_pixel

    @property
    def vrt_data_type(self) -> str:
        return str(_FORMAT_INFO[self.data_format]["vrt_type"])


@dataclass(frozen=True)
class GammaParMetadata:
    """Parsed GAMMA PAR content retained for calculation and diagnostics."""

    path: Path
    params: Mapping[str, Any]
    lines: tuple[str, ...]

    @property
    def dimensions(self) -> tuple[int, int]:
        return get_dimensions_from_params(self.params)


@dataclass(frozen=True)
class GammaFormatGuess:
    """Automatic data-format detection result for one GAMMA raw raster."""

    data_format: str
    width: int
    height: int
    par_path: Path | None
    matched_formats: tuple[str, ...]
    reason: str

    @property
    def is_ambiguous(self) -> bool:
        """``True`` when several formats explain the same file size."""
        return len(self.matched_formats) > 1


@dataclass(frozen=True)
class SlcFootprint:
    """Four WGS84 corner points in UL, UR, LR, LL order."""

    source_par: Path
    corners: Mapping[str, tuple[float, float]]
    reference_height_m: float

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        points = tuple(self.corners.values())
        lons = [point[0] for point in points]
        lats = [point[1] for point in points]
        return min(lons), min(lats), max(lons), max(lats)


def normalize_format(data_format: str) -> str:
    """Normalize a supported GAMMA format name."""
    if not isinstance(data_format, str):
        raise TypeError("data_format 必须是字符串")
    normalized = data_format.strip().lower()
    if normalized == "mph":
        normalized = "cpxfloat32"
    if normalized == "hgt":
        raise ValueError("hgt 不是 GAMMA raw raster 格式")
    if normalized not in _FORMAT_INFO:
        supported = ", ".join(GAMMA_FORMATS)
        raise ValueError(f"不支持的 GAMMA 数据格式: {data_format}；支持: {supported}")
    return normalized


def normalize_byte_order(byte_order: str) -> str:
    """Return the VRT byte-order token ``MSB`` or ``LSB``."""
    if not isinstance(byte_order, str):
        raise TypeError("byte_order 必须是字符串")
    normalized = _BYTE_ORDER_ALIASES.get(byte_order.strip().upper())
    if normalized is None:
        raise ValueError("字节序必须是 MSB 或 LSB")
    return normalized


def _parse_scalar(value: str) -> Any:
    token = value.strip().split()[0] if value.strip() else ""
    if not token:
        return ""
    try:
        if re.fullmatch(r"[-+]?\d+", token):
            return int(token)
        if _NUMBER_RE.fullmatch(token):
            return float(token)
    except ValueError:
        pass
    return value.strip()


def parse_par_file(par_file: str | os.PathLike[str]) -> GammaParMetadata:
    """Parse a GAMMA ``key: value`` parameter file."""
    path = Path(par_file)
    if not path.is_file():
        raise FileNotFoundError(f"PAR 文件不存在: {path}")

    lines = tuple(path.read_text(encoding="utf-8", errors="ignore").splitlines())
    params: dict[str, Any] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _KEY_RE.match(line)
        if match:
            params[match.group(1)] = _parse_scalar(match.group(2))
    return GammaParMetadata(path=path, params=params, lines=lines)


def get_dimensions_from_params(params: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(width, height)`` from common GAMMA PAR field names."""
    pairs = (("range_samples", "azimuth_lines"), ("width", "nlines"))
    for width_key, height_key in pairs:
        if width_key in params and height_key in params:
            width = int(float(params[width_key]))
            height = int(float(params[height_key]))
            if width > 0 and height > 0:
                return width, height
    raise ValueError("无法从 PAR 文件中提取有效的图像尺寸")


def get_dimensions_from_par(par_file: str | os.PathLike[str]) -> tuple[int, int]:
    return parse_par_file(par_file).dimensions


def is_auto_format(data_format: str | None) -> bool:
    """Return ``True`` when the caller asked for automatic detection."""
    if data_format is None:
        return True
    if not isinstance(data_format, str):
        return False
    return data_format.strip().lower() in ("", AUTO_FORMAT)


def format_bytes_per_pixel(data_format: str) -> int:
    """Return the stored bytes of one pixel, counting both complex parts."""
    info = _FORMAT_INFO[normalize_format(data_format)]
    return int(info["element_bytes"]) * (2 if info["complex"] else 1)


def _format_from_image_format(image_format: Any) -> str | None:
    """Map a GAMMA ``image_format`` value onto a concrete format name.

    The result is only a hint: GAMMA writes a plain ``FLOAT`` for complex
    interferograms too, so it must never override the physical file size.
    """
    value = str(image_format or "").strip().upper()
    if not value:
        return None
    complex_value = "COMPLEX" in value
    if "DOUBLE" in value or "64" in value:
        return "cpxfloat64" if complex_value else "float64"
    if "SHORT" in value or "INT16" in value:
        return "cpxint16" if complex_value else "int16"
    if "BYTE" in value or "UINT8" in value:
        return "uint8"
    if "LONG" in value or "INT32" in value:
        return "int32"
    if complex_value:
        return "cpxfloat32"
    if "FLOAT" in value:
        return "float32"
    return None


def _name_tokens(binary_path: Path) -> set[str]:
    """Return the lower-case dotted/dashed tokens of a GAMMA product name."""
    tokens = {suffix.lower().lstrip(".") for suffix in binary_path.suffixes}
    tokens.update(part.lower() for part in re.split(r"[._\-\s]+", binary_path.name) if part)
    return tokens


def _complex_hint(binary_path: Path, params: Mapping[str, Any]) -> bool | None:
    """Decide whether a product is complex, or ``None`` when unclear.

    An explicit ``COMPLEX`` in ``image_format`` wins.  Otherwise the file name
    is consulted, because GAMMA labels complex interferograms as ``FLOAT``.
    """
    if "COMPLEX" in str(params.get("image_format", "")).strip().upper():
        return True
    tokens = _name_tokens(binary_path)
    if tokens & _COMPLEX_NAME_TOKENS:
        return True
    if tokens & _REAL_NAME_TOKENS:
        return False
    return None


def formats_matching_size(
    binary_file: str | os.PathLike[str],
    width: int,
    height: int,
    header_offset: int = 0,
) -> list[str]:
    """Return every supported format whose expected size equals the file size.

    The list keeps the preference order of ``_FORMAT_TIE_BREAK_ORDER`` so the
    first element is a stable default when several formats fit.
    """
    try:
        actual_size = Path(binary_file).stat().st_size
    except OSError:
        return []
    pixels = int(width) * int(height)
    matched = [
        data_format
        for data_format in GAMMA_FORMATS
        if int(header_offset) + pixels * format_bytes_per_pixel(data_format) == actual_size
    ]
    order = {data_format: index for index, data_format in enumerate(_FORMAT_TIE_BREAK_ORDER)}
    matched.sort(key=lambda data_format: order.get(data_format, len(order)))
    return matched


def _prefer_format(
    binary_path: Path,
    matched: Sequence[str],
    metadata: GammaParMetadata,
) -> tuple[str, str]:
    """Pick one of the size-matching formats and explain the decision."""
    declared = _format_from_image_format(metadata.params.get("image_format"))
    complex_hint = _complex_hint(binary_path, metadata.params)

    if len(matched) == 1:
        only = matched[0]
        if declared is not None and declared != only:
            return only, (
                f"文件大小仅匹配 {only}（PAR image_format={metadata.params.get('image_format')} "
                f"指向 {declared}，以文件大小为准）"
            )
        return only, f"文件大小仅匹配 {only}"

    scored: list[tuple[int, int, str]] = []
    for index, data_format in enumerate(matched):
        info = _FORMAT_INFO[data_format]
        score = 0
        if declared == data_format:
            score += 4
        elif declared is not None and info == _FORMAT_INFO[declared]:
            score += 2
        if complex_hint is not None and bool(info["complex"]) is complex_hint:
            score += 3
        scored.append((-score, index, data_format))
    scored.sort()
    chosen = scored[0][2]

    details = [f"文件大小同时匹配 {'、'.join(matched)}"]
    if complex_hint is True:
        details.append("文件名或 PAR 表明为复数产品")
    elif complex_hint is False:
        details.append("文件名或 PAR 表明为实数产品")
    if declared is not None:
        details.append(f"PAR image_format={metadata.params.get('image_format')}")
    details.append(f"选择 {chosen}")
    return chosen, "；".join(details)


def guess_format_and_dimensions(
    binary_file: str | os.PathLike[str],
    *,
    par_file: str | os.PathLike[str] | None = None,
    header_offset: int = 0,
) -> GammaFormatGuess | None:
    """Detect the data format and dimensions of one GAMMA raw raster.

    Candidate PAR files are read in priority order (an explicitly selected PAR
    first, then the sidecars next to the binary).  A PAR is accepted as soon as
    its dimensions explain the raw file size for at least one supported format;
    the format is then chosen from the file size, the file name and the PAR
    ``image_format`` field.  ``None`` means no PAR explained the file size.
    """
    binary_path = Path(binary_file)
    if not binary_path.is_file():
        raise FileNotFoundError(f"二进制文件不存在: {binary_path}")

    candidates: list[Path] = []
    if par_file:
        explicit = Path(par_file)
        if not explicit.is_file():
            raise FileNotFoundError(f"PAR 文件不存在: {explicit}")
        candidates.append(explicit)
    for candidate in _par_candidates(binary_path):
        if candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates:
        try:
            metadata = parse_par_file(candidate)
            width, height = metadata.dimensions
        except (OSError, TypeError, ValueError):
            continue
        matched = formats_matching_size(binary_path, width, height, header_offset)
        if not matched:
            continue
        data_format, reason = _prefer_format(binary_path, matched, metadata)
        return GammaFormatGuess(
            data_format=data_format,
            width=width,
            height=height,
            par_path=candidate,
            matched_formats=tuple(matched),
            reason=reason,
        )
    return None


def suggested_format_from_par(par_file: str | os.PathLike[str]) -> str | None:
    """Suggest a format from the PAR ``image_format`` field alone.

    GAMMA stores both real and complex products as ``FLOAT``, so a bare
    ``FLOAT`` yields ``float32`` here.  Use :func:`guess_format_and_dimensions`
    when the raw file itself is available, because only the file size can tell
    a complex interferogram apart from a real intensity product.
    """
    metadata = parse_par_file(par_file)
    return _format_from_image_format(metadata.params.get("image_format"))


def validate_dimensions(
    binary_file: str | os.PathLike[str],
    width: int,
    height: int,
    data_format: str,
    header_offset: int = 0,
) -> bool:
    """Check that dimensions and format exactly match the raw file size."""
    spec = GammaRasterSpec(
        binary_path=Path(binary_file),
        width=width,
        height=height,
        data_format=data_format,
        header_offset=header_offset,
    )
    try:
        return spec.binary_path.stat().st_size == spec.expected_file_size
    except OSError:
        return False


def _par_candidates(binary_file: Path) -> list[Path]:
    candidates: list[Path] = []
    direct = Path(f"{binary_file}.par")
    stem = binary_file.with_suffix(".par")
    for candidate in (direct, stem):
        if candidate.is_file() and candidate not in candidates:
            candidates.append(candidate)
    try:
        for candidate in sorted(binary_file.parent.iterdir()):
            if candidate.is_file() and "par" in candidate.name.lower() and candidate not in candidates:
                candidates.append(candidate)
    except OSError:
        pass
    return candidates


def find_matching_par_file(binary_file: str | os.PathLike[str]) -> Path | None:
    """Find a likely PAR sidecar without validating its raster format."""
    binary_path = Path(binary_file)
    candidates = _par_candidates(binary_path)
    return candidates[0] if candidates else None


def find_valid_par_for_binary(
    binary_file: str | os.PathLike[str],
    data_format: str,
    header_offset: int = 0,
) -> tuple[Path | None, tuple[int, int] | None]:
    """Find a PAR whose dimensions match a raw binary file."""
    binary_path = Path(binary_file)
    normalized_format = normalize_format(data_format)
    for candidate in _par_candidates(binary_path):
        try:
            dimensions = get_dimensions_from_par(candidate)
            if validate_dimensions(
                binary_path,
                dimensions[0],
                dimensions[1],
                normalized_format,
                header_offset,
            ):
                return candidate, dimensions
        except (OSError, TypeError, ValueError):
            continue
    return None, None


def _format_mismatch_hint(
    binary_file: str | os.PathLike[str],
    width: int,
    height: int,
    data_format: str,
    header_offset: int = 0,
) -> str:
    """Name the formats which would explain the file size, if any."""
    alternatives = [
        candidate
        for candidate in formats_matching_size(binary_file, width, height, header_offset)
        if candidate != data_format
    ]
    if not alternatives:
        return ""
    return (
        "；按该尺寸文件大小更可能是: "
        + "、".join(alternatives)
        + "，请改用“自动检测”或选择该格式"
    )


def build_raster_spec(
    binary_file: str | os.PathLike[str],
    data_format: str | None = None,
    *,
    par_file: str | os.PathLike[str] | None = None,
    width: int | None = None,
    height: int | None = None,
    byte_order: str = "MSB",
    header_offset: int = 0,
) -> GammaRasterSpec:
    """Resolve format and dimensions for one GAMMA raw raster and validate it.

    ``data_format`` accepts a concrete name, or ``None``/``"auto"`` to let the
    plugin detect the format from the PAR metadata, the file name and the raw
    file size.  Dimensions come from explicit values first, then from the
    selected or auto-detected PAR file.
    """
    binary_path = Path(binary_file)
    if not binary_path.is_file():
        raise FileNotFoundError(f"二进制文件不存在: {binary_path}")

    selected_par: Path | None = Path(par_file) if par_file else None
    if selected_par is not None and not selected_par.is_file():
        raise FileNotFoundError(f"PAR 文件不存在: {selected_par}")

    auto_format = is_auto_format(data_format)
    resolved_format: str | None = None if auto_format else normalize_format(data_format)  # type: ignore[arg-type]

    # A PAR is needed whenever the caller did not supply both dimensions.  The
    # automatic guess also resolves the format, which is why "auto" always
    # asks for it.
    guess: GammaFormatGuess | None = None
    if auto_format or width is None or height is None:
        guess = guess_format_and_dimensions(
            binary_path,
            par_file=selected_par,
            header_offset=header_offset,
        )

    if guess is not None:
        if width is None:
            width = guess.width
        if height is None:
            height = guess.height
        if selected_par is None:
            selected_par = guess.par_path

    if auto_format:
        if guess is not None:
            resolved_format = guess.data_format
        else:
            # No PAR explained the file size.  Fall back to the caller's
            # dimensions and pick the format from the size alone.
            if (width is None or height is None) and selected_par is not None:
                par_width, par_height = get_dimensions_from_par(selected_par)
                width = width if width is not None else par_width
                height = height if height is not None else par_height
            if width is None or height is None:
                raise ValueError("无法确定图像尺寸，请选择匹配的 PAR 文件或手动填写宽度和高度")
            matched = formats_matching_size(binary_path, width, height, header_offset)
            if not matched:
                raise ValueError(
                    f"文件大小 {binary_path.stat().st_size} 字节与 {width}×{height} 不匹配任何受支持的 "
                    "GAMMA 数据格式，请检查尺寸或在“数据格式”中选择具体格式"
                )
            resolved_format = matched[0]

    if width is None or height is None:
        raise ValueError("无法确定图像尺寸，请选择匹配的 PAR 文件或手动填写宽度和高度")
    if resolved_format is None:
        raise ValueError("无法确定数据格式，请在“数据格式”中选择具体格式后重试")

    spec = GammaRasterSpec(
        binary_path=binary_path,
        width=width,
        height=height,
        data_format=resolved_format,
        byte_order=byte_order,
        header_offset=header_offset,
        par_path=selected_par,
    )
    actual_size = binary_path.stat().st_size
    if actual_size != spec.expected_file_size:
        raise ValueError(
            f"文件大小与参数不匹配: 实际 {actual_size} 字节，"
            f"预期 {spec.expected_file_size} 字节 ({spec.width}x{spec.height}, {spec.data_format})"
            + _format_mismatch_hint(binary_path, spec.width, spec.height, spec.data_format, header_offset)
        )
    return spec


def vrt_output_path(binary_file: str | os.PathLike[str]) -> Path:
    """Return the adjacent VRT name, preserving the raw file extension."""
    path = Path(binary_file)
    return path.with_name(path.name + ".vrt")


def write_gamma_vrt(
    spec: GammaRasterSpec,
    output_path: str | os.PathLike[str] | None = None,
    *,
    overwrite: bool = False,
) -> Path:
    """Write one adjacent, relative-path ``VRTRawRasterBand`` file."""
    source = spec.binary_path.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"二进制文件不存在: {source}")
    if source.stat().st_size != spec.expected_file_size:
        raise ValueError("写入 VRT 前发现二进制文件大小已发生变化")

    destination = Path(output_path) if output_path else vrt_output_path(source)
    destination = destination.resolve()
    if destination.parent != source.parent:
        raise ValueError("VRT 必须与原始 GAMMA 二进制文件位于同一目录")
    if destination.exists() and not overwrite:
        raise FileExistsError(f"VRT 已存在: {destination}")

    source_name = os.path.relpath(str(source), str(destination.parent)).replace("\\", "/")
    xml = "\n".join(
        (
            f'<VRTDataset rasterXSize="{spec.width}" rasterYSize="{spec.height}">',
            f'  <VRTRasterBand dataType="{spec.vrt_data_type}" band="1" subClass="VRTRawRasterBand">',
            f'    <SourceFilename relativeToVRT="1">{xml_escape(source_name)}</SourceFilename>',
            f"    <ImageOffset>{spec.header_offset}</ImageOffset>",
            f"    <PixelOffset>{spec.bytes_per_pixel}</PixelOffset>",
            f"    <LineOffset>{spec.width * spec.bytes_per_pixel}</LineOffset>",
            f"    <ByteOrder>{spec.byte_order}</ByteOrder>",
            "  </VRTRasterBand>",
            "</VRTDataset>",
            "",
        )
    )

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}-",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(xml)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, destination)
    finally:
        try:
            Path(temporary_name).unlink(missing_ok=True)
        except OSError:
            pass
    return destination


class GammaConversionCancelled(RuntimeError):
    """Raised when a derived raster conversion is canceled by the user."""


def db_binary_output_path(binary_file: str | os.PathLike[str]) -> Path:
    """Return the sidecar raw-float path used by the dB VRT."""
    path = Path(binary_file)
    return path.with_name(path.name + ".db")


def db_vrt_output_path(binary_file: str | os.PathLike[str]) -> Path:
    """Return the adjacent dB VRT path for a source binary file."""
    binary_path = db_binary_output_path(binary_file)
    return binary_path.with_name(binary_path.name + ".vrt")


def angle_binary_output_path(binary_file: str | os.PathLike[str]) -> Path:
    """Return the sidecar raw-float path used by the phase VRT."""
    path = Path(binary_file)
    return path.with_name(path.name + ".angle")


def angle_vrt_output_path(binary_file: str | os.PathLike[str]) -> Path:
    """Return the adjacent phase VRT path for a source binary file."""
    binary_path = angle_binary_output_path(binary_file)
    return binary_path.with_name(binary_path.name + ".vrt")


def _source_struct_for_spec(spec: GammaRasterSpec) -> tuple[Any, int]:
    """Build a struct decoder and return its byte width for one pixel."""
    type_codes = {
        "uint8": "B",
        "int16": "h",
        "int32": "i",
        "float32": "f",
        "float64": "d",
    }
    scalar_format = spec.data_format[3:] if spec.is_complex else spec.data_format
    try:
        code = type_codes[scalar_format]
    except KeyError as exc:  # defensive: GammaRasterSpec validates formats
        raise ValueError(f"无法为 {spec.data_format} 创建派生显示解码器") from exc
    if spec.is_complex:
        code *= 2
    prefix = ">" if spec.byte_order == "MSB" else "<"
    decoder = struct.Struct(prefix + code)
    return decoder, decoder.size


def _write_float32_derived_vrt(
    spec: GammaRasterSpec,
    *,
    output_binary: Path,
    output_vrt: Path,
    transform_pixel: Callable[[tuple[float, ...]], float],
    operation_name: str,
    overwrite: bool,
    cancel_check: Callable[[], bool] | None,
) -> Path:
    """Stream a scalar/complex GAMMA raster into a float32 VRT sidecar."""
    source = spec.binary_path.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"二进制文件不存在: {source}")
    if source.stat().st_size != spec.expected_file_size:
        raise ValueError(f"生成{operation_name}前发现二进制文件大小与参数不匹配")

    output_binary = output_binary.resolve()
    output_vrt = output_vrt.resolve()
    if not overwrite and (output_binary.exists() or output_vrt.exists()):
        raise FileExistsError(f"{operation_name} 输出已存在: {output_vrt}")

    decoder, source_pixel_bytes = _source_struct_for_spec(spec)
    row_bytes = spec.width * source_pixel_bytes
    output_struct = struct.Struct(">f")
    output_binary.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_binary_name = tempfile.mkstemp(
        prefix=f".{output_binary.name}-",
        suffix=".tmp",
        dir=str(output_binary.parent),
    )
    temporary_binary: Path | None = Path(temporary_binary_name)
    try:
        with source.open("rb") as source_handle, os.fdopen(fd, "wb") as output_handle:
            source_handle.seek(spec.header_offset)
            for _row in range(spec.height):
                if cancel_check is not None and cancel_check():
                    raise GammaConversionCancelled(f"{operation_name} 转换已取消")
                row = source_handle.read(row_bytes)
                if len(row) != row_bytes:
                    raise ValueError("读取 GAMMA 二进制行数据时文件提前结束")
                converted = bytearray()
                for pixel in decoder.iter_unpack(row):
                    converted.extend(output_struct.pack(float(transform_pixel(pixel))))
                output_handle.write(converted)
            output_handle.flush()
            os.fsync(output_handle.fileno())

        derived_spec = GammaRasterSpec(
            output_binary,
            width=spec.width,
            height=spec.height,
            data_format="float32",
            byte_order="MSB",
        )
        # Move the complete sidecar into place before creating its VRT; the
        # VRT never references a partially written binary file.
        os.replace(temporary_binary, output_binary)
        temporary_binary = None
        write_gamma_vrt(derived_spec, output_vrt, overwrite=overwrite)
    except Exception:
        if temporary_binary is not None:
            try:
                temporary_binary.unlink(missing_ok=True)
            except OSError:
                pass
        if output_binary.exists() and not output_vrt.exists() and not overwrite:
            try:
                output_binary.unlink()
            except OSError:
                pass
        raise
    return output_vrt


def write_gamma_db_vrt(
    spec: GammaRasterSpec,
    *,
    overwrite: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """Create a float32 intensity dB VRT from float GAMMA products only.

    GAMMA MLI products are treated as intensity/power values, so the only
    conversion is ``10*log10(value)``.  Values at or below zero use a fixed
    floor to avoid writing infinities into the display sidecar.
    """
    if spec.data_format not in REAL_INTENSITY_FORMATS:
        raise ValueError("只有 float32 或 float64 数据可以生成 dB VRT")

    def to_db(pixel: tuple[float, ...]) -> float:
        value = float(pixel[0])
        return 10.0 * math.log10(value) if value > 0.0 else DEFAULT_DB_FLOOR_DB

    return _write_float32_derived_vrt(
        spec,
        output_binary=db_binary_output_path(spec.binary_path),
        output_vrt=db_vrt_output_path(spec.binary_path),
        transform_pixel=to_db,
        operation_name="dB",
        overwrite=overwrite,
        cancel_check=cancel_check,
    )


def write_gamma_angle_vrt(
    spec: GammaRasterSpec,
    *,
    overwrite: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """Create a float32 phase-angle VRT from float complex SLC products.

    The angle is ``atan2(imag, real)`` in radians, matching NumPy's
    ``angle`` behavior used by the existing Toolbox viewer.
    """
    if spec.data_format not in COMPLEX_PHASE_FORMATS:
        raise ValueError("只有 cpxfloat32 或 cpxfloat64 数据可以生成 angle VRT")

    def to_angle(pixel: tuple[float, ...]) -> float:
        return math.atan2(float(pixel[1]), float(pixel[0]))

    return _write_float32_derived_vrt(
        spec,
        output_binary=angle_binary_output_path(spec.binary_path),
        output_vrt=angle_vrt_output_path(spec.binary_path),
        transform_pixel=to_angle,
        operation_name="angle",
        overwrite=overwrite,
        cancel_check=cancel_check,
    )


# ---------------------------------------------------------------------------
# GAMMA SLC corner calculation.  This is a tuple/math-only port of the
# existing Toolbox implementation, which used NumPy arrays and OSR for the
# same calculation.
# ---------------------------------------------------------------------------


def _numbers_after_colon(line: str) -> list[float]:
    if ":" not in line:
        return []
    return [float(value) for value in _NUMBER_RE.findall(line.split(":", 1)[1])]


def _add(left: Sequence[float], right: Sequence[float]) -> tuple[float, ...]:
    return tuple(a + b for a, b in zip(left, right))


def _sub(left: Sequence[float], right: Sequence[float]) -> tuple[float, ...]:
    return tuple(a - b for a, b in zip(left, right))


def _scale(vector: Sequence[float], scalar: float) -> tuple[float, ...]:
    return tuple(value * scalar for value in vector)


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


def _cross(left: Sequence[float], right: Sequence[float]) -> tuple[float, float, float]:
    return (
        left[1] * right[2] - left[2] * right[1],
        left[2] * right[0] - left[0] * right[2],
        left[0] * right[1] - left[1] * right[0],
    )


def _norm(vector: Sequence[float]) -> float:
    return math.sqrt(_dot(vector, vector))


def _unit(vector: Sequence[float]) -> tuple[float, float, float]:
    length = _norm(vector)
    if length <= 0.0:
        raise ValueError("无法对零向量归一化")
    return tuple(value / length for value in vector)  # type: ignore[return-value]


def _state_vectors(metadata: GammaParMetadata) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    count = int(metadata.params["number_of_state_vectors"])
    positions: list[tuple[float, float, float]] = []
    velocities: list[tuple[float, float, float]] = []
    line_map = {line.strip().split(":", 1)[0]: line for line in metadata.lines if ":" in line}
    for index in range(1, count + 1):
        position_line = line_map.get(f"state_vector_position_{index}")
        velocity_line = line_map.get(f"state_vector_velocity_{index}")
        if position_line is None or velocity_line is None:
            raise ValueError(f"PAR 文件缺少第 {index} 个状态矢量")
        position = _numbers_after_colon(position_line)[:3]
        velocity = _numbers_after_colon(velocity_line)[:3]
        if len(position) != 3 or len(velocity) != 3:
            raise ValueError(f"PAR 文件第 {index} 个状态矢量格式错误")
        positions.append(tuple(position))  # type: ignore[arg-type]
        velocities.append(tuple(velocity))  # type: ignore[arg-type]
    return positions, velocities


def _hermite_interpolate(
    p0: Sequence[float],
    v0: Sequence[float],
    p1: Sequence[float],
    v1: Sequence[float],
    interval: float,
    u: float,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    h00 = 2 * u**3 - 3 * u**2 + 1
    h10 = u**3 - 2 * u**2 + u
    h01 = -2 * u**3 + 3 * u**2
    h11 = u**3 - u**2
    position = _add(
        _add(_scale(p0, h00), _scale(v0, h10 * interval)),
        _add(_scale(p1, h01), _scale(v1, h11 * interval)),
    )

    dh00 = 6 * u**2 - 6 * u
    dh10 = 3 * u**2 - 4 * u + 1
    dh01 = -6 * u**2 + 6 * u
    dh11 = 3 * u**2 - 2 * u
    velocity = _scale(
        _add(
            _add(_scale(p0, dh00), _scale(v0, dh10 * interval)),
            _add(_scale(p1, dh01), _scale(v1, dh11 * interval)),
        ),
        1.0 / interval,
    )
    return position, velocity  # type: ignore[return-value]


def _interpolate_sensor_state(
    metadata: GammaParMetadata,
    azimuth_time: float,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    params = metadata.params
    positions, velocities = _state_vectors(metadata)
    if len(positions) < 2:
        raise ValueError("至少需要两个状态矢量")
    time0 = float(params["time_of_first_state_vector"])
    interval = float(params["state_vector_interval"])
    if interval <= 0:
        raise ValueError("state_vector_interval 必须为正数")
    index = max(0, min(len(positions) - 2, int(math.floor((azimuth_time - time0) / interval))))
    u = (azimuth_time - (time0 + index * interval)) / interval
    return _hermite_interpolate(
        positions[index],
        velocities[index],
        positions[index + 1],
        velocities[index + 1],
        interval,
        u,
    )


def _gamma_doppler_frequency(
    metadata: GammaParMetadata,
    slant_range: float,
    azimuth_time: float,
) -> float:
    coeffs = [0.0, 0.0, 0.0, 0.0]
    dot_coeffs = [0.0, 0.0, 0.0, 0.0]
    ddot_coeffs = [0.0, 0.0, 0.0, 0.0]
    for line in metadata.lines:
        stripped = line.strip()
        if stripped.startswith("doppler_polynomial:"):
            coeffs = (_numbers_after_colon(stripped) + coeffs)[:4]
        elif stripped.startswith("doppler_poly_dot:"):
            dot_coeffs = (_numbers_after_colon(stripped) + dot_coeffs)[:4]
        elif stripped.startswith("doppler_poly_ddot:"):
            ddot_coeffs = (_numbers_after_colon(stripped) + ddot_coeffs)[:4]

    params = metadata.params
    dt = azimuth_time - float(params.get("center_time", azimuth_time))
    time_coeffs = [
        coeffs[index] + dot_coeffs[index] * dt + 0.5 * ddot_coeffs[index] * dt * dt
        for index in range(4)
    ]
    dr = slant_range - float(params["center_range_slc"])
    return (
        time_coeffs[0]
        + time_coeffs[1] * dr
        + time_coeffs[2] * dr * dr
        + time_coeffs[3] * dr * dr * dr
    )


def _llh_to_ecef(
    lat_deg: float,
    lon_deg: float,
    height: float,
    semi_major: float,
    semi_minor: float,
) -> tuple[float, float, float]:
    lat = math.radians(lat_deg)
    lon = math.radians(lon_deg)
    e2 = 1.0 - (semi_minor * semi_minor) / (semi_major * semi_major)
    prime_vertical = semi_major / math.sqrt(1.0 - e2 * math.sin(lat) ** 2)
    return (
        (prime_vertical + height) * math.cos(lat) * math.cos(lon),
        (prime_vertical + height) * math.cos(lat) * math.sin(lon),
        (prime_vertical * (1.0 - e2) + height) * math.sin(lat),
    )


def _ecef_to_llh(
    xyz: Sequence[float],
    semi_major: float,
    semi_minor: float,
) -> tuple[float, float, float]:
    """Convert ECEF to geodetic lon/lat/height using only ``math``."""
    x, y, z = xyz
    e2 = 1.0 - (semi_minor * semi_minor) / (semi_major * semi_major)
    second_e2 = (semi_major * semi_major - semi_minor * semi_minor) / (semi_minor * semi_minor)
    distance_xy = math.hypot(x, y)
    if distance_xy <= 1e-12:
        lon = 0.0
        lat = math.copysign(math.pi / 2.0, z)
        height = abs(z) - semi_minor
        return math.degrees(lon), math.degrees(lat), height

    theta = math.atan2(z * semi_major, distance_xy * semi_minor)
    sin_theta = math.sin(theta)
    cos_theta = math.cos(theta)
    lat = math.atan2(
        z + second_e2 * semi_minor * sin_theta**3,
        distance_xy - e2 * semi_major * cos_theta**3,
    )
    lon = math.atan2(y, x)
    for _ in range(8):
        sin_lat = math.sin(lat)
        prime_vertical = semi_major / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
        height = distance_xy / math.cos(lat) - prime_vertical
        updated_lat = math.atan2(
            z,
            distance_xy * (1.0 - e2 * prime_vertical / (prime_vertical + height)),
        )
        if abs(updated_lat - lat) < 1e-13:
            lat = updated_lat
            break
        lat = updated_lat
    sin_lat = math.sin(lat)
    prime_vertical = semi_major / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
    height = distance_xy / math.cos(lat) - prime_vertical
    return math.degrees(lon), math.degrees(lat), height


def _initial_local_sphere_guess(
    metadata: GammaParMetadata,
    azimuth_time: float,
    slant_range: float,
    terrain_height: float,
    look_sign: float,
) -> tuple[float, float]:
    params = metadata.params
    satellite_position, satellite_velocity = _interpolate_sensor_state(metadata, azimuth_time)
    satellite_speed = _norm(satellite_velocity)
    satellite_direction = _scale(satellite_velocity, 1.0 / satellite_speed)
    satellite_distance = _norm(satellite_position)
    earth_radius = float(params.get("earth_radius_below_sensor", 6371000.0))
    nadir = _scale(satellite_position, -1.0 / satellite_distance)
    cross_track = _unit(_cross(nadir, satellite_direction))
    along_track = _unit(_cross(cross_track, nadir))

    denominator = 2.0 * satellite_distance
    gamma = (
        satellite_distance * satellite_distance
        + slant_range * slant_range
        - (earth_radius + terrain_height) ** 2
    ) / denominator
    wavelength = 299792458.0 / float(params["radar_frequency"])
    doppler = _gamma_doppler_frequency(metadata, slant_range, azimuth_time)
    along_component_denominator = _dot(along_track, satellite_direction)
    if abs(along_component_denominator) <= 1e-12:
        correction = 0.0
    else:
        correction = gamma * (_dot(nadir, satellite_direction) / along_component_denominator)
    alpha = doppler * wavelength * slant_range / (2.0 * satellite_speed) - correction
    beta2 = max(0.0, slant_range * slant_range - gamma * gamma - alpha * alpha)
    beta = look_sign * math.sqrt(beta2)
    target = _add(
        satellite_position,
        _add(_scale(along_track, alpha), _add(_scale(cross_track, beta), _scale(nadir, gamma))),
    )
    lon, lat, _ = _ecef_to_llh(
        target,
        float(params["earth_semi_major_axis"]),
        float(params["earth_semi_minor_axis"]),
    )
    return lat, lon


def _solve_corner_latlon(
    metadata: GammaParMetadata,
    azimuth_time: float,
    slant_range: float,
    terrain_height: float,
    look_sign: float,
) -> tuple[float, float]:
    params = metadata.params
    semi_major = float(params["earth_semi_major_axis"])
    semi_minor = float(params["earth_semi_minor_axis"])
    satellite_position, satellite_velocity = _interpolate_sensor_state(metadata, azimuth_time)
    doppler = _gamma_doppler_frequency(metadata, slant_range, azimuth_time)
    wavelength = 299792458.0 / float(params["radar_frequency"])
    lat, lon = _initial_local_sphere_guess(
        metadata,
        azimuth_time,
        slant_range,
        terrain_height,
        look_sign,
    )

    def residual_at(candidate_lat: float, candidate_lon: float) -> tuple[float, float]:
        target = _llh_to_ecef(candidate_lat, candidate_lon, terrain_height, semi_major, semi_minor)
        difference = _sub(target, satellite_position)
        current_range = _norm(difference)
        return (
            current_range - slant_range,
            _dot(satellite_velocity, difference) - doppler * wavelength * current_range / 2.0,
        )

    for _ in range(20):
        residual = residual_at(lat, lon)
        if math.hypot(*residual) < 1e-6:
            break

        epsilon = 1e-6
        lat_residual = residual_at(lat + epsilon, lon)
        lon_residual = residual_at(lat, lon + epsilon)
        jacobian = (
            ((lat_residual[0] - residual[0]) / epsilon, (lon_residual[0] - residual[0]) / epsilon),
            ((lat_residual[1] - residual[1]) / epsilon, (lon_residual[1] - residual[1]) / epsilon),
        )
        a, b = jacobian[0]
        c, d = jacobian[1]
        determinant = a * d - b * c
        if abs(determinant) <= 1e-18:
            raise ValueError("SLC 角点求解的雅可比矩阵不可逆")
        delta_lat = (-d * residual[0] + b * residual[1]) / determinant
        delta_lon = (c * residual[0] - a * residual[1]) / determinant
        lat += delta_lat
        lon += delta_lon
        if math.hypot(delta_lat, delta_lon) < 1e-10:
            break
    else:
        raise ValueError("SLC 角点迭代未收敛")

    return lon, lat


def _longitude_delta(left: float, right: float) -> float:
    delta = (left - right + 180.0) % 360.0 - 180.0
    return delta


def _sort_corner_points(points: Sequence[tuple[float, float]]) -> dict[str, tuple[float, float]]:
    if len(points) != 4:
        raise ValueError("SLC 角点必须有四个点")
    sorted_by_latitude = sorted(points, key=lambda point: point[1], reverse=True)
    upper = sorted(sorted_by_latitude[:2], key=lambda point: point[0])
    lower = sorted(sorted_by_latitude[2:], key=lambda point: point[0])
    return {"UL": upper[0], "UR": upper[1], "LR": lower[1], "LL": lower[0]}


def compute_slc_footprint(
    par_file: str | os.PathLike[str],
    *,
    reference_height_m: float = 300.0,
) -> SlcFootprint:
    """Calculate four WGS84 SLC corners at a reference terrain height."""
    if not math.isfinite(float(reference_height_m)):
        raise ValueError("参考高程必须是有限数")
    metadata = parse_par_file(par_file)
    params = metadata.params
    required = [
        "start_time",
        "end_time",
        "near_range_slc",
        "far_range_slc",
        "center_range_slc",
        "center_latitude",
        "center_longitude",
        "earth_semi_major_axis",
        "earth_semi_minor_axis",
        "radar_frequency",
        "number_of_state_vectors",
        "time_of_first_state_vector",
        "state_vector_interval",
    ]
    missing = [key for key in required if key not in params]
    if missing:
        raise ValueError(f"PAR 文件缺少必要字段: {', '.join(missing)}")

    corner_specs = [
        (float(params["start_time"]), float(params["near_range_slc"])),
        (float(params["start_time"]), float(params["far_range_slc"])),
        (float(params["end_time"]), float(params["near_range_slc"])),
        (float(params["end_time"]), float(params["far_range_slc"])),
    ]
    center_lon = float(params["center_longitude"])
    center_lat = float(params["center_latitude"])
    points: list[tuple[float, float]] = []
    for azimuth_time, slant_range in corner_specs:
        candidates = [
            _solve_corner_latlon(metadata, azimuth_time, slant_range, float(reference_height_m), 1.0),
            _solve_corner_latlon(metadata, azimuth_time, slant_range, float(reference_height_m), -1.0),
        ]
        selected = min(
            candidates,
            key=lambda point: _longitude_delta(point[0], center_lon) ** 2 + (point[1] - center_lat) ** 2,
        )
        points.append(selected)

    return SlcFootprint(
        source_par=Path(par_file),
        corners=_sort_corner_points(points),
        reference_height_m=float(reference_height_m),
    )
