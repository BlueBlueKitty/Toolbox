"""GAMMA PAR geolocation reused from Toolbox GAMMA Converter; no binary reader."""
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

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?")

_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")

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
    return tuple(value / length for value in vector)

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
    return position, velocity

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
