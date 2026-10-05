"""INI settings for the QGIS GAMMA converter plugin.

QGIS settings are deliberately not used here. The desktop Toolbox project
stores tool-specific preferences in ``~/.toolbox`` and the plugin follows the
same contract while remaining independent from the desktop application.
"""

from __future__ import annotations

from configparser import ConfigParser
from pathlib import Path
import os
import tempfile
from typing import Mapping


SETTINGS_FILE_NAME = "qgis_gamma_converter.ini"

DEFAULTS: dict[str, dict[str, str]] = {
    "vrt": {
        "last_input_directory": "",
        "overwrite": "false",
        "default_byte_order": "MSB",
        "header_offset": "0",
        "last_format": "auto",
        "derived_display": "false",
    },
    "par_extent": {
        "reference_height_m": "300",
        "margin_m": "1000",
        "overwrite": "false",
        "last_input_directory": "",
    },
    "ui": {
        "last_tab": "0",
    },
}


def settings_path() -> Path:
    """Return the user-scoped settings path without creating it."""
    return Path.home() / ".toolbox" / SETTINGS_FILE_NAME


def load_settings() -> ConfigParser:
    """Load settings and fill missing sections/options with defaults."""
    config = ConfigParser()
    for section, values in DEFAULTS.items():
        config[section] = dict(values)

    path = settings_path()
    if path.exists():
        config.read(path, encoding="utf-8")
    return config


def save_settings(config: ConfigParser) -> None:
    """Atomically save the plugin settings file."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.stem}-",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            config.write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            Path(temporary_name).unlink(missing_ok=True)
        except OSError:
            pass


def update_section(section: str, values: Mapping[str, object]) -> None:
    """Update a section while preserving unrelated tool settings."""
    config = load_settings()
    if not config.has_section(section):
        config.add_section(section)
    for key, value in values.items():
        config.set(section, key, str(value))
    save_settings(config)
