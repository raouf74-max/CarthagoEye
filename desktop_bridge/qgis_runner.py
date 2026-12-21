from __future__ import annotations

"""Silent headless QGIS 3.44 LTR subsurface runner (qgis_process).

`qgis_process` is a console tool, so it is already headless; it is launched
additionally with ``CREATE_NO_WINDOW`` and no shell. The runner performs:

1. Subsurface local anomaly isolation via the QGIS ``native:highpass``
   algorithm (Gaussian high-pass filter) through a silent
   ``qgis_process run`` invocation.
2. Metallic spike isolation on the high-pass output: robust z-score
   thresholding extracts the sharp positive local anomalies characteristic
   of high-conductivity metallic targets, written as a standalone GeoTIFF.

A standalone JSON + HTML report is always produced. Override the executable
with ``QGIS_PROCESS_EXE`` (default ``C:\\Program Files\\QGIS 3.44\\bin\\qgis_process.exe``).
"""

import logging
import os
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

import runner_common
from runner_common import RunnerError, array_statistics, build_report, run_silent

LOG = logging.getLogger("carthagoeye-bridge.qgis_runner")

DEFAULT_QGIS_RELATIVE = Path(r"C:\Program Files\QGIS 3.44\bin\qgis_process.exe")
QGIS_PROCESS_TIMEOUT_SECONDS = 1800.0
QGIS_FILENAMES = frozenset({"qgis_process.exe"})
SPIKE_TIF_NODATA = -9999.0
HIGHPASS_RADIUS = 10
HIGHPASS_THRESHOLD = 2.0


def detect() -> dict[str, Any]:
    executable = _find_qgis_process()
    return {
        "engine": "qgis",
        "installed": executable is not None,
        "detail": (
            f"QGIS qgis_process detected at {executable}."
            if executable
            else "QGIS qgis_process was not found (set QGIS_PROCESS_EXE to override)."
        ),
        "executable": str(executable) if executable else None,
    }


def _qgis_candidates() -> list[Path]:
    candidates: list[Path] = []
    configured = os.environ.get("QGIS_PROCESS_EXE", "").strip().strip('"')
    if configured:
        candidates.append(Path(configured))
    candidates.append(DEFAULT_QGIS_RELATIVE)
    for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(env_var)
        if not root:
            continue
        qgis_root = Path(root)
        if qgis_root.is_dir():
            try:
                # Prefer the newest QGIS install; 3.44 LTR is the default.
                installs = sorted(qgis_root.glob("QGIS *"), reverse=True)
                for install in installs:
                    candidates.append(install / "bin" / "qgis_process.exe")
            except OSError:
                continue
    return candidates


def _find_qgis_process() -> Path | None:
    if os.name != "nt":
        return None
    for candidate in _qgis_candidates():
        try:
            if (
                candidate.name.casefold() in QGIS_FILENAMES
                and candidate.is_file()
            ):
                return candidate.resolve()
        except OSError:
            continue
    return None


def build_highpass_command(
    qgis_process: Path,
    input_path: Path,
    output_path: Path,
    *,
    radius: int = HIGHPASS_RADIUS,
    threshold: float = HIGHPASS_THRESHOLD,
) -> list[str]:
    """Silent ``qgis_process run native:highpass`` invocation.

    qgis_process maps every algorithm parameter (inputs and outputs alike)
    to ``--<PARAM>`` flags; the native:highpass output parameter is OUTPUT.
    """
    return [
        str(qgis_process),
        "run",
        "native:highpass",
        "--INPUT",
        str(input_path),
        "--RADIUS",
        str(radius),
        "--THRESHOLD",
        str(threshold),
        "--OUTPUT",
        str(output_path),
    ]


def _read_single_band(path: Path) -> tuple[np.ndarray, np.ndarray, Any, Any]:
    try:
        with rasterio.open(path) as dataset:
            values = dataset.read(1, masked=True).filled(np.nan).astype(np.float64)
            valid = np.isfinite(values)
            return values, valid, dataset.transform, dataset.crs
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"A QGIS output GeoTIFF could not be read: {exc}", 500
        ) from exc


def _write_single_band(
    path: Path,
    values: np.ndarray,
    valid: np.ndarray,
    transform: Any,
    crs: Any,
    band_description: str,
) -> None:
    array = np.where(valid, values, SPIKE_TIF_NODATA).astype(np.float32)
    try:
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            height=array.shape[0],
            width=array.shape[1],
            count=1,
            dtype="float32",
            crs=crs,
            transform=transform,
            nodata=SPIKE_TIF_NODATA,
        ) as destination:
            destination.write(array, 1)
            destination.set_band_description(1, band_description)
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"The QGIS output GeoTIFF could not be written: {exc}", 500
        ) from exc


def execute(job: dict[str, Any]) -> dict[str, Any]:
    executable = _find_qgis_process()
    if executable is None:
        raise RunnerError(
            "QGIS qgis_process was not found on this Windows host. Install "
            "QGIS 3.44 LTR or set QGIS_PROCESS_EXE to the qgis_process.exe path.",
            503,
        )

    job_dir = runner_common.job_directory(str(job["job_id"]))
    job_dir.mkdir(parents=True, exist_ok=True)
    source = runner_common.input_path(job)
    anomaly_path = job_dir / "subsurface-local-anomaly.tif"
    command = build_highpass_command(executable, source, anomaly_path)
    LOG.info("Running silent QGIS highpass: %s", " ".join(command[1:4]))

    completed = run_silent(
        command, cwd=executable.parent, timeout=QGIS_PROCESS_TIMEOUT_SECONDS
    )
    if completed.returncode != 0 or not anomaly_path.is_file():
        stderr_tail = (completed.stderr or "").strip()[-800:]
        raise RunnerError(
            f"qgis_process failed with exit code {completed.returncode}. "
            f"{stderr_tail}",
            500,
        )

    anomaly, valid, transform, crs = _read_single_band(anomaly_path)
    if not np.any(valid):
        raise RunnerError(
            "The QGIS high-pass output contains no valid pixels.", 500
        )

    spike_mask, spike_candidates = runner_common.detect_metallic_spikes(anomaly, valid)
    spike_path = job_dir / "metallic-spikes.tif"
    _write_single_band(
        spike_path,
        anomaly,
        spike_mask & valid,
        transform,
        crs,
        "Metallic Spike Isolation",
    )

    dx = abs(float(transform.a)) or 1.0
    dy = abs(float(transform.e)) or 1.0
    for candidate in spike_candidates[:50]:
        candidate["x"] = transform.c + (candidate["col"] + 0.5) * dx
        candidate["y"] = transform.f + (candidate["row"] + 0.5) * dy

    stages = [
        {
            "name": "Subsurface Local Anomaly",
            "description": "native:highpass Gaussian high-pass via silent qgis_process run.",
            "file": anomaly_path.name,
            "statistics": array_statistics(anomaly, valid),
        },
        {
            "name": "Metallic Spike",
            "description": "Isolated high-conductivity metallic target spikes (robust z > 3).",
            "file": spike_path.name,
            "statistics": array_statistics(anomaly, spike_mask & valid),
        },
    ]

    report = build_report(
        engine="qgis",
        job=job,
        stages=stages,
        spike_count=len(spike_candidates),
        spike_candidates=spike_candidates,
        extra={
            "qgis": {
                "executable": str(executable),
                "algorithm": "native:highpass",
                "exit_code": completed.returncode,
            }
        },
        notes=[
            "qgis_process ran headless with CREATE_NO_WINDOW and no shell.",
            "Subsurface local anomaly = native:highpass Gaussian high-pass filter.",
            "Metallic spike isolation uses robust z-score > 3 on the high-pass output.",
        ],
    )
    report_files = runner_common.write_reports(job_dir, report)
    return {
        "engine": "qgis",
        "job_id": job["job_id"],
        "outputs": [
            anomaly_path.name,
            spike_path.name,
            report_files["report_json"],
            report_files["report_html"],
        ],
        "stages": [stage["name"] for stage in stages],
        "metallic_spike_count": len(spike_candidates),
        "qgis": {"executable": str(executable), "exit_code": completed.returncode},
        "reports": report_files,
        "workspaces_dir": str(runner_common.workspaces_root()),
    }