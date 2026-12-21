from __future__ import annotations

"""Shared machinery for the three silent headless subsurface runners.

The runners (Surfer COM, SNAP gpt.exe, QGIS qgis_process) never show a
window: Surfer automation sets ``Visible = False`` and every subprocess is
launched with ``CREATE_NO_WINDOW`` on Windows. Jobs are staged in the shared
runner workspaces (``RUNNER_WORKSPACES_DIR``) which the Dockerized backend
also sees through a mounted volume, and every run produces a standalone
JSON + HTML report.
"""

import html
import json
import os
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

RUNNER_ENGINES: tuple[str, ...] = ("surfer", "snap", "qgis")

STATUS_AWAITING_PERMISSION = "awaiting_permission"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

MAX_INPUT_BYTES = 64 * 1024 * 1024

#: Windows creation flag that suppresses any console/window for child tools.
CREATE_NO_WINDOW = 0x08000000

_JOB_LOCK = threading.Lock()


class RunnerError(Exception):
    """Runner failure carrying the HTTP status to surface."""

    def __init__(self, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------- paths
def workspaces_root() -> Path:
    configured = os.environ.get("RUNNER_WORKSPACES_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[1] / "workspaces" / "runners"


def job_directory(job_id: str) -> Path:
    if (
        not job_id
        or len(job_id) != 32
        or any(char not in "0123456789abcdef" for char in job_id)
    ):
        raise RunnerError("Invalid runner job identifier.", 422)
    return workspaces_root() / job_id


# ----------------------------------------------------------------- job store
def read_job(job_id: str) -> dict[str, Any] | None:
    path = job_directory(job_id) / "job.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_job(job: dict[str, Any]) -> None:
    job["updated_at"] = _utc_now()
    path = job_directory(str(job["job_id"])) / "job.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")


def create_job(engine: str, payload: bytes | None, analysis_filter: str) -> dict[str, Any]:
    """Bridge-side prepare: stage a job, never execute anything."""
    if engine not in RUNNER_ENGINES:
        raise RunnerError(f"Unknown runner engine '{engine}'.", 422)
    job_id = uuid.uuid4().hex
    job_dir = job_directory(job_id)
    job_dir.mkdir(parents=True, exist_ok=False)
    job: dict[str, Any] = {
        "job_id": job_id,
        "engine": engine,
        "status": STATUS_AWAITING_PERMISSION,
        "analysis_filter": (analysis_filter or "subsurface").strip()[:64],
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
    }
    if payload:
        if len(payload) > MAX_INPUT_BYTES:
            raise RunnerError("The input GeoTIFF exceeds the 64 MiB limit.", 413)
        (job_dir / "input.tif").write_bytes(payload)
        job["input_file"] = "input.tif"
    write_job(job)
    return job


def claim_job(job_id: str, engine: str) -> dict[str, Any]:
    """Strict ``awaiting_permission`` gate — the only path into execution."""
    with _JOB_LOCK:
        job = read_job(job_id)
        if job is None:
            raise RunnerError(
                f"Runner job '{job_id}' was not found. Call "
                f"/api/v1/runners/{engine}/prepare first.",
                404,
            )
        if job.get("status") != STATUS_AWAITING_PERMISSION:
            raise RunnerError(
                f"Runner job '{job_id}' is '{job.get('status')}' and can no "
                "longer be executed; only jobs in 'awaiting_permission' "
                "state may run, and only once.",
                409,
            )
        if job.get("engine") != engine:
            raise RunnerError(
                f"Runner job '{job_id}' was prepared for engine "
                f"'{job.get('engine')}', not '{engine}'.",
                409,
            )
        job["status"] = STATUS_RUNNING
        write_job(job)
        return job


def finalize_job(
    job_id: str,
    status: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    with _JOB_LOCK:
        job = read_job(job_id)
        if job is None:
            raise RunnerError(f"Runner job '{job_id}' was not found.", 404)
        job["status"] = status
        if result is not None:
            job["result"] = result
        if error is not None:
            job["error"] = error
        write_job(job)
        return job


def input_path(job: dict[str, Any]) -> Path:
    job_dir = job_directory(str(job["job_id"]))
    path = job_dir / str(job.get("input_file") or "input.tif")
    if not path.is_file():
        raise RunnerError(
            "The prepared job has no input GeoTIFF in the shared workspaces.",
            422,
        )
    return path
# ------------------------------------------------------------- silent launch
def run_silent(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 3600.0,
) -> subprocess.CompletedProcess[str]:
    """Launch a tool with no window (CREATE_NO_WINDOW) and no shell."""
    kwargs: dict[str, Any] = {
        "shell": False,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "cwd": str(cwd) if cwd else None,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.run(command, **kwargs)  # noqa: S603 (explicit argv)
    except subprocess.TimeoutExpired as exc:
        raise RunnerError(
            f"'{command[0]}' timed out after {timeout:.0f} seconds.", 504
        ) from exc
    except OSError as exc:
        raise RunnerError(
            f"Could not launch '{command[0]}': {exc}", 503
        ) from exc


# ------------------------------------------------------- subsurface analysis
def moving_average_background(
    values: np.ndarray, valid: np.ndarray, radius: int
) -> np.ndarray:
    """Valid-pixel-weighted uniform regional background (high-pass base)."""
    filled = np.where(valid, values, 0.0)
    weights = valid.astype(np.float64)
    kernel_size = 2 * radius + 1

    def _axis_average(array: np.ndarray, axis: int) -> np.ndarray:
        pad_width = [(0, 0)] * array.ndim
        pad_width[axis] = (radius, radius)
        padded_values = np.pad(array, pad_width, mode="edge")
        padded_weights = np.pad(
            weights, pad_width, mode="constant", constant_values=0.0
        )

        def _window_sums(padded: np.ndarray) -> np.ndarray:
            # Prefix sums with a leading zero row: Cp[i+k] - Cp[i] is the
            # sum of padded window [i, i+k-1] for every output index i.
            zero_shape = list(padded.shape)
            zero_shape[axis] = 1
            leading = np.zeros(zero_shape, dtype=padded.dtype)
            cumulative = np.concatenate(
                [leading, np.cumsum(padded, axis=axis)], axis=axis
            )
            high = [slice(None)] * padded.ndim
            high[axis] = slice(kernel_size, None)
            low = [slice(None)] * padded.ndim
            low[axis] = slice(None, -kernel_size)
            return cumulative[tuple(high)] - cumulative[tuple(low)]

        total = _window_sums(padded_values)
        total_w = _window_sums(padded_weights)
        return total / np.maximum(total_w, 1.0)

    background = _axis_average(filled, 0)
    background = _axis_average(background, 1)
    return background


def residual_grid(values: np.ndarray, valid: np.ndarray, radius: int = 10) -> np.ndarray:
    """Local anomaly residual: values minus the regional background."""
    return values - moving_average_background(values, valid, radius)


def detect_metallic_spikes(
    residual: np.ndarray,
    valid: np.ndarray,
    z_threshold: float = 3.0,
    max_candidates: int = 500,
) -> tuple[np.ndarray, list[dict[str, float]]]:
    """Isolate high-conductivity metallic target candidates.

    Metallic buried objects produce sharp, strong positive local anomalies.
    Candidates are residual pixels whose robust z-score (median/MAD) exceeds
    ``z_threshold``; the strongest ``max_candidates`` are returned sorted.
    """
    spike_mask = np.zeros_like(valid, dtype=bool)
    candidates: list[dict[str, float]] = []
    if not np.any(valid):
        return spike_mask, candidates
    residual_valid = residual[valid]
    median = float(np.median(residual_valid))
    mad = float(np.median(np.abs(residual_valid - median))) * 1.4826
    scale = mad if mad > 1e-12 else (float(np.std(residual_valid)) or 1e-12)
    z_scores = (residual - median) / scale
    spike_mask = valid & (z_scores > z_threshold)
    if not np.any(spike_mask):
        return spike_mask, candidates
    rows, cols = np.nonzero(spike_mask)
    scores = z_scores[rows, cols]
    order = np.argsort(scores)[::-1][:max_candidates]
    for index in order:
        row, col = int(rows[index]), int(cols[index])
        candidates.append(
            {
                "row": row,
                "col": col,
                "value": float(residual[row, col]),
                "z_score": float(scores[index]),
            }
        )
    return spike_mask, candidates


def array_statistics(values: np.ndarray, valid: np.ndarray) -> dict[str, float]:
    finite = values[valid] if np.any(valid) else np.asarray([], dtype=np.float64)
    if finite.size == 0:
        return {"count": 0, "min": 0.0, "max": 0.0, "mean": 0.0, "std": 0.0}
    return {
        "count": int(finite.size),
        "min": float(np.min(finite)),
        "max": float(np.max(finite)),
        "mean": float(np.mean(finite)),
        "std": float(np.std(finite)),
    }


# ------------------------------------------------------------------- reports
def render_report_html(report: dict[str, Any]) -> str:
    """Standalone (no external assets) HTML report."""
    title = html.escape(str(report.get("title", "Subsurface runner report")))
    engine = html.escape(str(report.get("engine", "")))
    job_id = html.escape(str(report.get("job_id", "")))
    generated = html.escape(str(report.get("generated_at", "")))
    status = html.escape(str(report.get("status", "")))

    stage_rows = []
    for stage in report.get("stages", []):
        stats = stage.get("statistics", {})
        stage_rows.append(
            "<tr>"
            f"<td>{html.escape(str(stage.get('name', '')))}</td>"
            f"<td>{html.escape(str(stage.get('description', '')))}</td>"
            f"<td>{html.escape(str(stage.get('file', '')))}</td>"
            f"<td>{stats.get('min', 0):.6g}</td>"
            f"<td>{stats.get('max', 0):.6g}</td>"
            f"<td>{stats.get('mean', 0):.6g}</td>"
            "</tr>"
        )

    spikes = report.get("metallic_spikes", {})
    spike_rows = []
    for spike in spikes.get("candidates", [])[:50]:
        spike_rows.append(
            "<tr>"
            f"<td>{spike.get('x', spike.get('row', 0)):.6g}</td>"
            f"<td>{spike.get('y', spike.get('col', 0)):.6g}</td>"
            f"<td>{spike.get('value', 0):.6g}</td>"
            f"<td>{spike.get('z_score', 0):.3f}</td>"
            "</tr>"
        )

    notes = "".join(
        f"<li>{html.escape(str(note))}</li>" for note in report.get("notes", [])
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
 body {{ font-family: Segoe UI, Arial, sans-serif; margin: 2rem; background: #0f172a; color: #e2e8f0; }}
 h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.1rem; margin-top: 2rem; color: #7dd3fc; }}
 table {{ border-collapse: collapse; width: 100%; margin-top: 0.5rem; }}
 th, td {{ border: 1px solid #334155; padding: 0.4rem 0.6rem; text-align: left; font-size: 0.9rem; }}
 th {{ background: #1e293b; }}
 .meta {{ color: #94a3b8; font-size: 0.9rem; }}
 .status {{ font-weight: 600; color: #4ade80; }}
</style>
</head>
<body>
<h1>{title}</h1>
<p class="meta">Engine: <strong>{engine}</strong> &middot; Job: <code>{job_id}</code>
 &middot; Generated: {generated} &middot; Status: <span class="status">{status}</span></p>
<h2>Subsurface stages</h2>
<table>
<tr><th>Stage</th><th>Description</th><th>File</th><th>Min</th><th>Max</th><th>Mean</th></tr>
{''.join(stage_rows) or '<tr><td colspan="6">No stages recorded.</td></tr>'}
</table>
<h2>Metallic spike candidates</h2>
<p class="meta">Total candidates: {spikes.get('count', 0)}
 (robust z &gt; {spikes.get('z_threshold', 3.0)})</p>
<table>
<tr><th>X / Row</th><th>Y / Col</th><th>Residual value</th><th>Robust z-score</th></tr>
{''.join(spike_rows) or '<tr><td colspan="4">No metallic spike candidates detected.</td></tr>'}
</table>
<h2>Notes</h2>
<ul>{notes or '<li>No notes.</li>'}</ul>
</body>
</html>
"""


def write_reports(job_dir: Path, report: dict[str, Any]) -> dict[str, str]:
    """Persist the standalone JSON + HTML report inside the job directory."""
    json_path = job_dir / "report.json"
    html_path = job_dir / "report.html"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    html_path.write_text(render_report_html(report), encoding="utf-8")
    return {
        "report_json": json_path.name,
        "report_html": html_path.name,
    }


def build_report(
    *,
    engine: str,
    job: dict[str, Any],
    stages: list[dict[str, Any]],
    spike_count: int = 0,
    spike_candidates: list[dict[str, Any]] | None = None,
    z_threshold: float = 3.0,
    extra: dict[str, Any] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "title": f"CarthagoEye subsurface analysis - {engine.upper()} runner",
        "engine": engine,
        "job_id": job.get("job_id"),
        "analysis_filter": job.get("analysis_filter"),
        "status": STATUS_COMPLETED,
        "generated_at": _utc_now(),
        "stages": stages,
        "metallic_spikes": {
            "count": int(spike_count),
            "z_threshold": z_threshold,
            "candidates": (spike_candidates or [])[:50],
        },
        "notes": notes or [],
    }
    if extra:
        report.update(extra)
    return report