from __future__ import annotations

"""Silent headless QGIS 3.44 LTR subsurface runner (qgis_process).

`qgis_process` is a console tool, so it is already headless; it is launched
additionally with ``CREATE_NO_WINDOW`` and no shell. The runner performs:

1. Subsurface local anomaly isolation via the built-in Topographic
   Position Index algorithm (``gdal:tpitopographicpositionindex``) through
   a silent ``qgis_process run`` invocation.
2. Metallic spike isolation on the TPI output: robust z-score
   thresholding extracts the sharp positive local anomalies characteristic
   of high-conductivity metallic targets, written as a standalone GeoTIFF.

A standalone JSON + HTML report is always produced. Override the executable
with ``QGIS_PROCESS_EXE`` (the OSGeo4W ``qgis_process-qgis-ltr.bat`` /
``qgis_process.bat`` wrapper or the raw ``qgis_process.exe``; default
``C:\\Program Files\\QGIS 3.44\\bin\\qgis_process-qgis-ltr.bat``).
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

DEFAULT_QGIS_RELATIVE = Path(
    r"C:\Program Files\QGIS 3.44\bin\qgis_process-qgis-ltr.bat"
)
QGIS_PROCESS_TIMEOUT_SECONDS = 1800.0
#: qgis_process ships as the raw ``qgis_process.exe`` plus OSGeo4W ``.bat``
#: wrappers (``qgis_process-qgis-ltr.bat`` / ``qgis_process.bat``) that set
#: up the DLL and Python environment before launching it. On standard
#: OSGeo4W installs only the wrapper runs standalone, so every launcher
#: name is accepted here — the LTR wrapper is preferred when present.
QGIS_LAUNCHER_PREFERENCE: tuple[str, ...] = (
    "qgis_process-qgis-ltr.bat",
    "qgis_process.bat",
    "qgis_process.exe",
)
QGIS_FILENAMES = frozenset(
    {
        "qgis_process.exe",
        "qgis_process.bat",
        "qgis_process-qgis-ltr.bat",
    }
)
SPIKE_TIF_NODATA = -9999.0
#: Built-in Topographic Position Index algorithm shipped with the QGIS 3.44
#: GDAL provider. The exact id and parameter names (INPUT, BAND, OUTPUT)
#: were verified on the host with ``qgis_process help
#: gdal:tpitopographicpositionindex``; ``native:highpass`` does not exist
#: in QGIS 3.44 ("Algorithm native:highpass not found!").
TPI_ALGORITHM = "gdal:tpitopographicpositionindex"
TPI_BAND = 1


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
                    for launcher in QGIS_LAUNCHER_PREFERENCE:
                        candidates.append(install / "bin" / launcher)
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


def build_tpi_command(
    qgis_process: Path,
    input_path: Path,
    output_path: Path,
    *,
    band: int = TPI_BAND,
) -> list[str]:
    """Silent ``qgis_process run gdal:tpitopographicpositionindex`` invocation.

    qgis_process expects every algorithm parameter (inputs and outputs
    alike) as ``<PARAM>=<value>`` pairs placed after a standalone ``--``
    separator: ``qgis_process run <algorithm> -- PARAM1=VALUE PARAM2=42``.
    ``--<PARAM>`` flag pairs are rejected with
    ``Invalid parameter value INPUT`` and exit code 1. The gdal TPI
    algorithm exposes INPUT (raster), BAND (integer, default 1) and
    OUTPUT (destination raster).
    """
    return [
        str(qgis_process),
        "run",
        TPI_ALGORITHM,
        "--",
        f"INPUT={input_path}",
        f"BAND={band}",
        f"OUTPUT={output_path}",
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
            "QGIS 3.44 LTR or set QGIS_PROCESS_EXE to the "
            "qgis_process-qgis-ltr.bat (or qgis_process.bat / "
            "qgis_process.exe) path.",
            503,
        )

    job_dir = runner_common.job_directory(str(job["job_id"]))
    job_dir.mkdir(parents=True, exist_ok=True)
    source = runner_common.ensure_single_band_input(
        runner_common.input_path(job), job_dir
    )
    anomaly_path = job_dir / "subsurface-local-anomaly.tif"
    command = build_tpi_command(executable, source, anomaly_path)
    LOG.info("Running silent QGIS TPI: %s", " ".join(command[1:4]))

    # Silent qgis_process: CREATE_NO_WINDOW + no shell + no stdin (the .bat
    # wrapper's cmd.exe chain inherits the windowless, input-less context).
    # The child is tracked under the job id so the bridge execution-timeout
    # guard (``_call_with_timeout``) can force-kill the whole process tree
    # (cmd.exe + qgis_process.exe) when the engine wedges; the job is then
    # finalized 'failed' with the real reason instead of staying 'running'
    # forever. The internal timeout below is the last-resort net.
    completed = run_silent(
        command,
        cwd=executable.parent,
        timeout=QGIS_PROCESS_TIMEOUT_SECONDS,
        job_id=str(job["job_id"]),
    )
    if completed.returncode != 0 or not anomaly_path.is_file():
        stderr_tail = (completed.stderr or "").strip()[-800:]
        stdout_tail = (completed.stdout or "").strip()[-400:]
        raise RunnerError(
            f"qgis_process failed with exit code {completed.returncode}. "
            f"{stderr_tail}"
            + (f" | qgis_process stdout: {stdout_tail}" if stdout_tail else ""),
            500,
        )

    anomaly, valid, transform, crs = _read_single_band(anomaly_path)
    if not np.any(valid):
        raise RunnerError(
            "The QGIS TPI output contains no valid pixels.", 500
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
            "description": "gdal:tpitopographicpositionindex Topographic Position Index via silent qgis_process run.",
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
                "algorithm": TPI_ALGORITHM,
                "exit_code": completed.returncode,
            }
        },
        notes=[
            "qgis_process ran headless with CREATE_NO_WINDOW and no shell.",
            "Subsurface local anomaly = gdal TPI (Topographic Position Index) anomaly filter.",
            "Metallic spike isolation uses robust z-score > 3 on the TPI output.",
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