"""QGIS background tasks for file conversion and PAR calculation."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable

from qgis.core import QgsTask

from .core import (
    GammaConversionCancelled,
    SlcFootprint,
    angle_vrt_output_path,
    build_raster_spec,
    compute_slc_footprint,
    db_vrt_output_path,
    guess_format_and_dimensions,
    is_auto_format,
    vrt_output_path,
    COMPLEX_PHASE_FORMATS,
    REAL_INTENSITY_FORMATS,
    write_gamma_angle_vrt,
    write_gamma_db_vrt,
    write_gamma_vrt,
)


# Display label per derived-display kind, used in log and warning messages.
OUTPUT_LABELS: dict[str, str] = {
    "raw": "原始 VRT",
    "dB": "dB VRT",
    "angle": "angle VRT",
}


def _reuse_message(display_kind: str) -> str:
    """Explain why an existing output was reused instead of regenerated."""
    label = OUTPUT_LABELS.get(display_kind, "输出")
    return f"{label}已存在，已直接使用原有文件；如需重新生成请勾选“覆盖已有 VRT”"


class BatchVrtTask(QgsTask):
    """Create VRT files without touching QGIS GUI or project objects."""

    def __init__(
        self,
        binary_paths: Iterable[str | Path],
        *,
        data_format: str,
        par_file: str | Path | None,
        width: int | None,
        height: int | None,
        byte_order: str,
        header_offset: int,
        overwrite: bool,
        derived_display: bool = False,
        on_finished: Callable[[list[dict], bool, str | None], None] | None = None,
    ) -> None:
        super().__init__("Toolbox GAMMA: 转换 VRT", QgsTask.CanCancel)
        self.binary_paths = [Path(path) for path in binary_paths]
        self.data_format = data_format
        self.par_file = Path(par_file) if par_file else None
        self.width = width
        self.height = height
        self.byte_order = byte_order
        self.header_offset = header_offset
        self.overwrite = overwrite
        self.derived_display = bool(derived_display)
        self.results: list[dict] = []
        self.error_message: str | None = None
        self._on_finished = on_finished

    def _intended_output(self, spec) -> tuple[Path, str]:
        """Return the output VRT path and the display kind for one spec."""
        if not self.derived_display:
            return vrt_output_path(spec.binary_path), "raw"
        if spec.data_format in REAL_INTENSITY_FORMATS:
            return db_vrt_output_path(spec.binary_path), "dB"
        if spec.data_format in COMPLEX_PHASE_FORMATS:
            return angle_vrt_output_path(spec.binary_path), "angle"
        raise ValueError(
            "派生显示只支持 float32/float64 的 dB，或 cpxfloat32/cpxfloat64 的 angle"
        )

    def run(self) -> bool:
        total = len(self.binary_paths)
        if total == 0:
            self.error_message = "没有待转换的二进制文件"
            return False

        for index, binary_path in enumerate(self.binary_paths, start=1):
            if self.isCanceled():
                return False
            intended_vrt: Path | None = None
            item: dict | None = None
            try:
                # Record the detection reasoning up front so the log can explain
                # why "自动检测" produced a specific format.
                detection_reason = ""
                if is_auto_format(self.data_format):
                    try:
                        guess = guess_format_and_dimensions(
                            binary_path,
                            par_file=self.par_file,
                            header_offset=self.header_offset,
                        )
                    except Exception:
                        guess = None
                    if guess is not None:
                        detection_reason = guess.reason
                spec = build_raster_spec(
                    binary_path,
                    self.data_format,
                    par_file=self.par_file,
                    width=self.width,
                    height=self.height,
                    byte_order=self.byte_order,
                    header_offset=self.header_offset,
                )
                intended_vrt, display_kind = self._intended_output(spec)
                item = {
                    "status": "success",
                    "binary": str(binary_path),
                    "vrt": str(intended_vrt),
                    "display_kind": display_kind,
                    "width": spec.width,
                    "height": spec.height,
                    "format": spec.data_format,
                    "par": str(spec.par_path) if spec.par_path else "",
                    "detection": detection_reason,
                }
                if intended_vrt.exists() and not self.overwrite:
                    # Re-running a conversion is normal, not an error: reuse the
                    # previous result and let the caller load it.
                    item["status"] = "existing"
                    item["message"] = _reuse_message(display_kind)
                else:
                    if display_kind == "dB":
                        vrt_path = write_gamma_db_vrt(
                            spec,
                            overwrite=self.overwrite,
                            cancel_check=self.isCanceled,
                        )
                    elif display_kind == "angle":
                        vrt_path = write_gamma_angle_vrt(
                            spec,
                            overwrite=self.overwrite,
                            cancel_check=self.isCanceled,
                        )
                    else:
                        vrt_path = write_gamma_vrt(spec, overwrite=self.overwrite)
                    item["vrt"] = str(vrt_path)
                self.results.append(item)
            except GammaConversionCancelled:
                return False
            except FileExistsError as exc:
                # A leftover sidecar without its VRT, or a file created between
                # the existence check and the write.
                if item is not None and intended_vrt is not None and intended_vrt.exists():
                    item["status"] = "existing"
                    item["message"] = _reuse_message(item["display_kind"])
                    self.results.append(item)
                else:
                    self.results.append(
                        {
                            "status": "failed",
                            "binary": str(binary_path),
                            "error": str(exc),
                        }
                    )
            except Exception as exc:  # one bad scene must not stop a batch
                self.results.append(
                    {
                        "status": "failed",
                        "binary": str(binary_path),
                        "error": str(exc),
                    }
                )
            self.setProgress(index * 100.0 / total)
        return True

    def finished(self, result: bool) -> None:
        if self._on_finished is not None:
            self._on_finished(self.results, bool(result), self.error_message)


class ParExtentTask(QgsTask):
    """Parse a GAMMA PAR and calculate SLC corners in a worker thread."""

    def __init__(
        self,
        par_file: str | Path,
        *,
        reference_height_m: float,
        margin_m: float,
        on_finished: Callable[[SlcFootprint | None, float, bool, str | None], None] | None = None,
    ) -> None:
        super().__init__("Toolbox GAMMA: 计算 SLC 范围", QgsTask.CanCancel)
        self.par_file = Path(par_file)
        self.reference_height_m = float(reference_height_m)
        self.margin_m = float(margin_m)
        self.footprint: SlcFootprint | None = None
        self.error_message: str | None = None
        self._on_finished = on_finished

    def run(self) -> bool:
        if self.isCanceled():
            return False
        try:
            self.footprint = compute_slc_footprint(
                self.par_file,
                reference_height_m=self.reference_height_m,
            )
            self.setProgress(100.0)
            return True
        except Exception as exc:
            self.error_message = str(exc)
            return False

    def finished(self, result: bool) -> None:
        if self._on_finished is not None:
            self._on_finished(
                self.footprint,
                self.margin_m,
                bool(result),
                self.error_message,
            )
