"""插件设置：``~/.toolbox/qgis_segmentation.ini``。

与 GAMMA 插件同一契约：桌面版与各插件都把参数放在用户目录的 ``.toolbox`` 下，
每个工具一个 ini，互不干扰（这里不做任何跨插件 import）。
"""

from __future__ import annotations

import os
import tempfile
from configparser import ConfigParser
from datetime import datetime
from pathlib import Path
from typing import Mapping

SETTINGS_FILE_NAME = "qgis_segmentation.ini"

DEFAULTS: dict[str, dict[str, str]] = {
    "project": {
        "last_directory": "",
        "autosave_enabled": "true",
        "autosave_interval_seconds": "60",
    },
    "base_image": {
        "last_path": "",
    },
    "comparison": {
        "floating": "true",
    },
    "export": {
        "last_directory": "",
    },
    "mask": {
        "opacity": "0.6",
        "preview_opacity": "1.0",
    },
    "brush": {
        "radius_px": "10",
        "rectangle": "false",
    },
    "wand": {
        "tolerance": "15",
        "connectivity": "8",
        "min_area": "16",
        "similarity_mode": "rgba",
        "fill_small_holes": "false",
        "fill_all_holes": "false",
        "selection_mode": "single",
    },
}

MIN_BRUSH_RADIUS = 1
MAX_BRUSH_RADIUS = 400

MIN_AUTOSAVE_SECONDS = 5


def settings_path() -> Path:
    """返回用户级设置文件路径（不创建目录）。"""
    return Path.home() / ".toolbox" / SETTINGS_FILE_NAME


def comparison_view_floating() -> bool:
    return load_settings().getboolean("comparison", "floating", fallback=True)


def log_file_path() -> Path:
    """提示日志文件路径（与设置文件同目录，便于用户直接打开查看）。

    存在的意义：QGIS 日志面板有时不方便看（面板被挤掉/窗口异常），
    把提示同时落到文本文件里，排障时可以直接打开。
    """
    return settings_path().with_suffix(".log")


def append_log_line(message: str, *, level: int = 1, limit_bytes: int = 512_000) -> None:
    """追加一行提示到日志文件（失败静默；超过上限则截断重写）。"""
    path = log_file_path()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tag = {0: "OK", 1: "INFO", 2: "WARN"}.get(int(level), "INFO")
    line = f"{stamp} [{tag}] {message}\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > limit_bytes:
            path.write_text(line, encoding="utf-8")
            return
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
    except OSError:
        return


def load_settings() -> ConfigParser:
    """读取设置，缺失的段/键用默认值补齐。"""
    config = ConfigParser(interpolation=None)
    for section, values in DEFAULTS.items():
        config[section] = dict(values)
    path = settings_path()
    if path.exists():
        try:
            config.read(path, encoding="utf-8")
        except (OSError, ValueError):
            pass
    return config


def save_settings(config: ConfigParser) -> None:
    """原子写入设置文件；Windows 上被文件锁拒绝时退化为直接写入。

    ``os.replace`` 在 Windows 上偶发 ``PermissionError``（杀毒/索引器/其它句柄短暂占用），
    真机上表现为"改个半径就报错"。设置属于非关键数据，这里必须容忍失败。
    """
    path = settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    payload = []
    for section in config.sections():
        payload.append(f"[{section}]")
        for key, value in config.items(section):
            payload.append(f"{key} = {value}")
        payload.append("")
    text = "\n".join(payload)

    handle = temporary_name = None
    try:
        handle, temporary_name = tempfile.mkstemp(
            prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent)
        )
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            handle = None  # 交给 with 管理
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
        temporary_name = None
    except OSError:
        # 兜底：直接覆盖写（可能短暂失败，但比重试 os.replace 更可靠）
        try:
            path.write_text(text, encoding="utf-8")
        except OSError:
            return
    finally:
        if handle is not None:  # pragma: no cover - mkstemp 后立刻失败
            try:
                os.close(handle)
            except OSError:
                pass
        if temporary_name is not None:
            try:
                Path(temporary_name).unlink(missing_ok=True)
            except OSError:
                pass


def update_section(section: str, values: Mapping[str, object]) -> None:
    """只更新指定段的键，保留其它工具/其它段的设置。"""
    config = load_settings()
    if not config.has_section(section):
        config.add_section(section)
    for key, value in values.items():
        config.set(section, key, str(value))
    save_settings(config)


def last_directory(section: str) -> str:
    """返回对话框的上次目录，目录失效时从用户主目录开始。"""
    value = load_settings().get(section, "last_directory")
    return value if value and Path(value).is_dir() else str(Path.home())


def last_base_image_path() -> str:
    """底图对话框定位到上次文件，文件已移动时定位到原目录。"""
    value = load_settings().get("base_image", "last_path")
    if value:
        path = Path(value)
        if path.is_file():
            return value
        if path.parent.is_dir():
            return str(path.parent)
    return str(Path.home())


def autosave_interval_ms() -> int:
    """自动保存间隔（毫秒）；关闭时返回 0。"""
    config = load_settings()
    if config.get("project", "autosave_enabled", fallback="true").lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return 0
    try:
        seconds = int(config.get("project", "autosave_interval_seconds", fallback="60"))
    except (TypeError, ValueError):
        seconds = 60
    return max(MIN_AUTOSAVE_SECONDS, seconds) * 1000


def mask_opacity() -> float:
    """Mask 图层默认透明度。"""
    config = load_settings()
    try:
        value = float(config.get("mask", "opacity", fallback="0.6"))
    except (TypeError, ValueError):
        value = 0.6
    return max(0.0, min(1.0, value))



def preview_opacity() -> float:
    """预览图层的不透明度，独立于正式 Mask。"""
    config = load_settings()
    try:
        value = config.getfloat("mask", "preview_opacity", fallback=1.0)
    except ValueError:
        value = 1.0
    return max(0.0, min(1.0, value))


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def brush_settings() -> tuple[int, bool]:
    """笔刷/橡皮擦设置：``(半径像素, 是否矩形足迹)``。"""
    config = load_settings()
    return _radius_and_rectangle(config, "brush", 10)


def _radius_and_rectangle(config, section: str, fallback_radius: int) -> tuple[int, bool]:
    try:
        radius = int(config.get(section, "radius_px", fallback=str(fallback_radius)))
    except (TypeError, ValueError):
        radius = fallback_radius
    radius = max(MIN_BRUSH_RADIUS, min(MAX_BRUSH_RADIUS, radius))
    rectangle = _as_bool(config.get(section, "rectangle", fallback="false"))
    return radius, rectangle


def save_brush_settings(radius_px: int, rectangle: bool) -> None:
    """保存笔刷设置（只动 ``[brush]`` 段）。"""
    radius = max(MIN_BRUSH_RADIUS, min(MAX_BRUSH_RADIUS, int(radius_px)))
    update_section("brush", {"radius_px": radius, "rectangle": str(bool(rectangle)).lower()})



def wand_settings() -> tuple[dict[str, object], str]:
    """魔法棒参数与预览方式（``single`` / ``merge``）。"""
    config = load_settings()
    section = "wand"

    def _int(key: str, fallback: int) -> int:
        try:
            return int(config.get(section, key, fallback=str(fallback)))
        except (TypeError, ValueError):
            return fallback

    params = {
        "tolerance": max(0, min(255, _int("tolerance", 15))),
        "connectivity": 4 if _int("connectivity", 8) == 4 else 8,
        "min_area": max(0, _int("min_area", 16)),
        "similarity_mode": str(config.get(section, "similarity_mode", fallback="rgba")),
        "fill_small_holes": _as_bool(config.get(section, "fill_small_holes", fallback="false")),
        "fill_all_holes": _as_bool(config.get(section, "fill_all_holes", fallback="false")),
    }
    mode = str(config.get(section, "selection_mode", fallback="single")).lower()
    return params, ("merge" if mode == "merge" else "single")


def save_wand_settings(params: dict[str, object], selection_mode: str) -> None:
    update_section(
        "wand",
        {
            "tolerance": int(params.get("tolerance", 15)),
            "connectivity": int(params.get("connectivity", 8)),
            "min_area": int(params.get("min_area", 16)),
            "similarity_mode": str(params.get("similarity_mode", "rgba")),
            "fill_small_holes": str(bool(params.get("fill_small_holes"))).lower(),
            "fill_all_holes": str(bool(params.get("fill_all_holes"))).lower(),
            "selection_mode": "merge" if selection_mode == "merge" else "single",
        },
    )
