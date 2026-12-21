from __future__ import annotations

"""Silent headless ESA SNAP 14 subsurface runner (gpt.exe batch).

Runs the SNAP Graph Processing Tool fully headless (``-nosnapshot`` and
``CREATE_NO_WINDOW``) with the operator chain::

    Read -> Speckle-Filter -> LinearToFromdB -> Write

The dB output is then post-processed for subsurface interpretation: a
regional-background residual isolates local anomalies and robust z-score
thresholding isolates high-conductivity metallic target spikes, which are
written as their own GeoTIFF stage. A standalone JSON + HTML report is
always produced.

NOTE: the gpt.exe operator-chain syntax follows the SNAP 14 batch command
exported by SNAP Graph Builder; override the executable with SNAP_GPT_EXE.
"""

import logging
import os
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

import runner_common
from runner_common import RunnerError, array_statistics, build_report, run_silent

LOG = logging.getLogger("carthagoeye-bridge.snap_runner")

DEFAULT_GPT_RELATIVE = Path(r"C:\Program Files\ESA\snap\bin\gpt.exe")
GPT_TIMEOUT_SECONDS = 3600.0
GPT_FILENAMES = frozenset({"gpt.exe"})


def detect() -> dict[str, Any]:
    executable = _find_gpt()
    return {
        "engine": "snap",
        "installed": executable is not None,
        "detail": (
            f"SNAP gpt.exe detected at {executable}."
            if executable
            else "ESA SNAP 14 gpt.exe was not found (set SNAP_GPT_EXE to override)."
        ),
        "executable": str(executable) if executable else None,
    }


def _gpt_candidates() -> list[Path]:
    candidates: list[Path] = []
    configured = os.environ.get("SNAP_GPT_EXE", "").strip().strip('"')
    if configured:
        candidates.append(Path(configured))
    candidates.append(DEFAULT_GPT_RELATIVE)
    for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(env_var)
        if not root:
            continue
        esroot = Path(root) / "ESA"
        candidates.append(esroot / "snap" / "bin" / "gpt.exe")
        if esroot.is_dir():
            try:
                candidates.extend(sorted(esroot.glob("snap*/bin/gpt.exe")))
            except OSError:
                continue
    return candidates


def _find_gpt() -> Path | None:
    if os.name != "nt":
        return None
    for candidate in _gpt_candidates():
        try:
            if candidate.name.casefold() in GPT_FILENAMES and candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def build_gpt_command(
    gpt_exe: Path,
    input_path: Path,
    output_path: Path,
    *,
    speckle_filter: str = "Frost 5 1",
    window_size: int = 5,
) -> list[str]:
    """Silent gpt.exe operator chain (Graph Builder batch syntax)."""
    return [
        str(gpt_exe),
        "-nosnapshot",
        f'Read(type=GeoTIFF,file="{input_path}")',
        (
            f'Speckle-Filter(filter="{speckle_filter}",windowSize={window_size},'
            "spatialEnhancingThreshold=0.9,iterations=1,numThreads=1)"
        ),
        "LinearToFromdB(sourceBand=Band0)",
        (
            f'Write(type=GeoTIFF,file="{output_path}",'
            'userName="carthagoeye",title="carthagoeye-snap-subsurface")'
        ),
    ]


def _read_single_band(path: Path) -> tuple[np.ndarray, np.ndarray, Any, Any]:
    try:
        with rasterio.open(path) as dataset:
            values = dataset.read(1, masked=True).filled(np.nan).astype(np.float64)
            valid = np.isfinite(values)
            return values, valid, dataset.transform, dataset.crs
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"The SNAP output GeoTIFF could not be read: {exc}", 500
        ) from exc


#: Finite no-data sentinel for the isolated metallic-spike GeoTIFF.
SPIKE_TIF_NODATA = -9999.0


def execute(job: dict[str, Any]) -> dict[str, Any]:
    executable = _find_gpt()
    if executable is None:
        raise RunnerError(
            "ESA SNAP 14 gpt.exe was not found on this Windows host. Install "
            "SNAP 14 or set SNAP_GPT_EXE to the gpt.exe path.",
            503,
        )

    job_dir = runner_common.job_directory(str(job["job_id"]))
    job_dir.mkdir(parents=True, exist_ok=True)
    source = runner_common.input_path(job)
    db_path = job_dir / "snap-dB.tif"
    command = build_gpt_command(executable, source, db_path)
    LOG.info("Running silent SNAP chain: %s ...", " ".join(command[2:5]))

    completed = run_silent(command, cwd=executable.parent, timeout=GPT_TIMEOUT_SECONDS)
    if completed.returncode != 0 or not db_path.is_file():
        stderr_tail = (completed.stderr or "").strip()[-800:]
        raise RunnerError(
            f"SNAP gpt.exe failed with exit code {completed.returncode}. "
            f"{stderr_tail}",
            500,
        )

    values, valid, transform, crs = _read_single_band(db_path)
    if not np.any(valid):
        raise RunnerError("The SNAP dB output contains no valid pixels.", 500)

    residual = runner_common.residual_grid(values, valid, radius=10)
    spike_mask, spike_candidates = runner_common.detect_metallic_spikes(residual, valid)
    spike_path = job_dir / "metallic-spikes.tif"
    spike_array = np.where(
        spike_mask & valid, residual, SPIKE_TIF_NODATA
    ).astype(np.float32)
    try:
        with rasterio.open(
            spike_path,
            "w",
            driver="GTiff",
            height=spike_array.shape[0],
            width=spike_array.shape[1],
            count=1,
            dtype="float32",
            crs=crs,
            transform=transform,
            nodata=SPIKE_TIF_NODATA,
        ) as destination:
            destination.write(spike_array, 1)
            destination.set_band_description(1, "Metallic Spike Residual")
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"The metallic spike GeoTIFF could not be written: {exc}", 500
        ) from exc

    dx = abs(float(transform.a)) or 1.0
    dy = abs(float(transform.e)) or 1.0
    for candidate in spike_candidates[:50]:
        candidate["x"] = transform.c + (candidate["col"] + 0.5) * dx
        candidate["y"] = transform.f + (candidate["row"] + 0.5) * dy

    stages = [
        {
            "name": "SNAP dB",
            "description": "Read -> Speckle-Filter -> LinearToFromdB -> Write (silent gpt.exe).",
            "file": db_path.name,
            "statistics": array_statistics(values, valid),
        },
        {
            "name": "Residual",
            "description": "Regional-background removed local subsurface anomaly.",
            "file": "metallic-spikes.tif (spike residual channel)",
            "statistics": array_statistics(residual, valid),
        },
        {
            "name": "Metallic Spike",
            "description": "Isolated high-conductivity metallic target spikes (robust z > 3).",
            "file": spike_path.name,
            "statistics": array_statistics(
                spike_array.astype(np.float64), spike_mask & valid
            ),
        },
    ]

    report = build_report(
        engine="snap",
        job=job,
        stages=stages,
        spike_count=len(spike_candidates),
        spike_candidates=spike_candidates,
        extra={
            "snap": {
                "executable": str(executable),
                "operator_chain": [
                    "Read",
                    "Speckle-Filter",
                    "LinearToFromdB",
                    "Write",
                ],
                "exit_code": completed.returncode,
            }
        },
        notes=[
            "gpt.exe ran headless with -nosnapshot and CREATE_NO_WINDOW.",
            "Operator-chain syntax follows the SNAP 14 Graph Builder batch export.",
            "Metallic spike isolation uses robust z-score > 3 on the dB residual.",
        ],
    )
    report_files = runner_common.write_reports(job_dir, report)
    return {
        "engine": "snap",
        "job_id": job["job_id"],
        "outputs": [
            db_path.name,
            spike_path.name,
            report_files["report_json"],
            report_files["report_html"],
        ],
        "stages": [stage["name"] for stage in stages],
        "metallic_spike_count": len(spike_candidates),
        "snap": {"executable": str(executable), "exit_code": completed.returncode},
        "reports": report_files,
        "workspaces_dir": str(runner_common.workspaces_root()),
    }