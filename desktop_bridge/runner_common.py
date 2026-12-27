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
import logging
import os
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

LOG = logging.getLogger("carthagoeye-bridge.runner_common")

RUNNER_ENGINES: tuple[str, ...] = ("surfer", "snap", "qgis")

#: Filename of the extracted first band for multi-band runner inputs.
SINGLE_BAND_INPUT_NAME = "input-band1.tif"

STATUS_AWAITING_PERMISSION = "awaiting_permission"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

MAX_INPUT_BYTES = 64 * 1024 * 1024

#: Maximum decoded runner-grid pixels. The 64 MiB upload cap bounds the
#: compressed payload; this caps the decoded grid so a highly compressible
#: GeoTIFF cannot exhaust the hidden engine's memory.
MAX_RASTER_PIXELS = 16_000_000

#: Windows creation flag that suppresses any console/window for child tools.
CREATE_NO_WINDOW = 0x08000000

#: A job wedged in 'running' for longer than this is auto-failed by the
#: stale-job reaper so the strict execute-once gate can never jam the bridge
#: forever (bridge restart mid-run, hung engine, lost finalize). Override
#: with RUNNER_STALE_TIMEOUT_SECONDS.
try:
    STALE_RUNNING_TIMEOUT_SECONDS = max(
        5.0,
        float(os.environ.get("RUNNER_STALE_TIMEOUT_SECONDS", "45") or "45"),
    )
except ValueError:
    STALE_RUNNING_TIMEOUT_SECONDS = 45.0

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
    """Strict execute-once gate — the only path into execution.

    The coordinating backend pre-marks the shared job 'running' moments
    before forwarding ``/execute``. That pre-claim is adopted exactly once
    through the ``execution_owner`` marker (this bridge is the single
    execution owner); any duplicate or retried execute still receives 409,
    so no job can ever run twice.
    """
    with _JOB_LOCK:
        job = read_job(job_id)
        if job is None:
            raise RunnerError(
                f"Runner job '{job_id}' was not found. Call "
                f"/api/v1/runners/{engine}/prepare first.",
                404,
            )
        status = job.get("status")
        if status == STATUS_RUNNING and not job.get("execution_owner"):
            if job.get("engine") != engine:
                raise RunnerError(
                    f"Runner job '{job_id}' was prepared for engine "
                    f"'{job.get('engine')}', not '{engine}'.",
                    409,
                )
            # Adopt the coordinator's fresh pre-claim exactly once.
            job["execution_owner"] = uuid.uuid4().hex
            job["execution_claimed_at"] = _utc_now()
            write_job(job)
            return job
        if status != STATUS_AWAITING_PERMISSION:
            raise RunnerError(
                f"Runner job '{job_id}' is '{status}' and can no "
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
        job["execution_owner"] = uuid.uuid4().hex
        job["execution_claimed_at"] = _utc_now()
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


def _parse_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 job timestamp into an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def reap_stale_running_jobs(timeout_seconds: float | None = None) -> list[str]:
    """Auto-fail jobs wedged in 'running' beyond the stale timeout.

    The strict execute-once gate means a job that reached 'running' but
    whose bridge thread died (restart mid-run, hung engine, lost finalize)
    would stay 'running' forever and keep answering 409. The reaper converts
    such stale jobs to 'failed' with an explicit reason so the workspaces
    can never jam the bridge. Safe to call from any thread: per-job
    finalization takes the job lock itself, never across the scan.
    """
    limit = (
        STALE_RUNNING_TIMEOUT_SECONDS
        if timeout_seconds is None
        else max(5.0, float(timeout_seconds))
    )
    now = datetime.now(timezone.utc)
    reaped: list[str] = []
    try:
        candidates = sorted(workspaces_root().glob("*/job.json"))
    except OSError:
        return reaped
    for job_path in candidates:
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict) or job.get("status") != STATUS_RUNNING:
            continue
        job_id = str(job.get("job_id") or "")
        if not job_id:
            continue
        stamp = _parse_utc(job.get("updated_at"))
        if stamp is None:
            try:
                stamp = datetime.fromtimestamp(
                    job_path.stat().st_mtime, tz=timezone.utc
                )
            except OSError:
                continue
        if (now - stamp).total_seconds() <= limit:
            continue
        try:
            finalize_job(
                job_id,
                STATUS_FAILED,
                error=(
                    f"Runner job '{job_id}' stayed in 'running' for more "
                    f"than {limit:.0f} seconds and was marked failed "
                    "automatically by the stale-job reaper (bridge restart "
                    "mid-run or a hung silent engine)."
                ),
            )
        except (RunnerError, OSError):
            continue
        reaped.append(job_id)
    if reaped:
        LOG.info(
            "Stale-job reaper auto-failed %d wedged 'running' job(s): %s",
            len(reaped),
            ", ".join(reaped),
        )
    return reaped


def input_path(job: dict[str, Any]) -> Path:
    job_dir = job_directory(str(job["job_id"]))
    path = job_dir / str(job.get("input_file") or "input.tif")
    if not path.is_file():
        raise RunnerError(
            "The prepared job has no input GeoTIFF in the shared workspaces.",
            422,
        )
    return path


def ensure_single_band_input(source: Path, job_dir: Path) -> Path:
    """Return a single-band GeoTIFF path, extracting band 1 when needed.

    The three silent runners (Surfer, SNAP gpt.exe, QGIS qgis_process)
    consume a single-band raster. Analysis pipelines may deliver multi-band
    GeoTIFFs; instead of rejecting them, band 1 is extracted with rasterio
    into a temporary single-band GeoTIFF (``input-band1.tif``) inside the
    job directory and that path is handed to the engine. Single-band inputs
    pass through untouched.
    """
    try:
        with rasterio.open(source) as dataset:
            if dataset.width * dataset.height > MAX_RASTER_PIXELS:
                raise RunnerError(
                    "The runner input grid exceeds the "
                    f"{MAX_RASTER_PIXELS:,}-pixel processing limit.",
                    413,
                )
            if dataset.count <= 1:
                return source
            band_count = dataset.count
            data = dataset.read(1)
            profile = dataset.meta.copy()
            profile.update(count=1, dtype=data.dtype, nodata=dataset.nodata)
            destination = job_dir / SINGLE_BAND_INPUT_NAME
            with rasterio.open(destination, "w", **profile) as extracted:
                extracted.write(data, 1)
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"The input GeoTIFF could not be prepared as single-band: {exc}",
            422,
        ) from exc
    LOG.info(
        "Multi-band runner input (%d bands): band 1 was extracted to %s.",
        band_count,
        destination.name,
    )
    return destination


# ------------------------------------------------------------- silent launch
#: Live silent subprocesses keyed by the runner job that launched them.
#: The bridge's hard execution-timeout guard (``_call_with_timeout``)
#: abandons the worker thread that called :func:`run_silent`, so the only
#: way it can still reach the wedged child (gpt.exe, qgis_process-*.bat,
#: ...) is through this registry: ``kill_job_processes(job_id)`` force-kills
#: the whole child tree. Every silent child therefore must register itself
#: here for its whole lifetime.
_LIVE_PROCESSES: dict[str, set[subprocess.Popen[Any]]] = {}
_LIVE_PROCESSES_LOCK = threading.Lock()


def register_job_process(job_id: str, process: subprocess.Popen[Any]) -> None:
    with _LIVE_PROCESSES_LOCK:
        _LIVE_PROCESSES.setdefault(job_id, set()).add(process)


def unregister_job_process(job_id: str, process: subprocess.Popen[Any]) -> None:
    with _LIVE_PROCESSES_LOCK:
        processes = _LIVE_PROCESSES.get(job_id)
        if processes is None:
            return
        processes.discard(process)
        if not processes:
            _LIVE_PROCESSES.pop(job_id, None)


def _kill_process_tree(process: subprocess.Popen[Any]) -> None:
    """Kill ``process`` and its whole child tree, then wait for it.

    ``Popen.kill()`` alone would orphan grandchildren (the java.exe JVM
    spawned by gpt.exe, the qgis_process.exe launched inside the .bat
    wrapper's cmd.exe), so on Windows the kill walks the tree with
    ``taskkill /F /T`` — itself windowless via CREATE_NO_WINDOW.
    """
    pid = process.pid
    try:
        if os.name == "nt":
            subprocess.run(  # noqa: S603 (explicit argv)
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                shell=False,
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=15.0,
            )
        process.kill()
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass  # already dead or unkillable; wait() below still reaps it
    finally:
        try:
            process.wait(timeout=15.0)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass


def kill_job_processes(job_id: str) -> int:
    """Force-kill every silent child process tree launched for ``job_id``.

    Returns the number of processes that were still tracked (and therefore
    killed). Called when the bridge execution-timeout guard fires or when
    the runner fails, so a wedged gpt.exe / qgis_process never outlives its
    already-failed job.
    """
    with _LIVE_PROCESSES_LOCK:
        processes = _LIVE_PROCESSES.pop(job_id, None)
    if not processes:
        return 0
    for process in processes:
        _kill_process_tree(process)
    return len(processes)


def run_silent(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 3600.0,
    job_id: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Launch a tool with no window (CREATE_NO_WINDOW) and no shell.

    The child is fully silent: no console window, no shell, and no stdin
    (a headless tool blocked on an invisible stdin prompt would wedge the
    job forever). When ``job_id`` is given the child is registered so the
    bridge can force-kill the whole process tree via
    :func:`kill_job_processes` if the outer ``_call_with_timeout``
    execution guard fires first. The internal ``timeout`` is the
    last-resort net: on expiry the child tree is force-killed and a
    RunnerError carrying the real reason is raised so the job is finalized
    'failed' instead of staying 'running' forever.
    """
    kwargs: dict[str, Any] = {
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "cwd": str(cwd) if cwd else None,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **kwargs)  # noqa: S603 (explicit argv)
    except OSError as exc:
        raise RunnerError(
            f"Could not launch '{command[0]}': {exc}", 503
        ) from exc

    if job_id:
        register_job_process(job_id, process)
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(process)
            raise RunnerError(
                f"'{command[0]}' timed out after {timeout:.0f} seconds; "
                "the silent subprocess tree was force-killed.",
                504,
            ) from exc
        except OSError as exc:
            raise RunnerError(
                f"Could not run '{command[0]}': {exc}", 503
            ) from exc
    finally:
        if job_id:
            unregister_job_process(job_id, process)
    return subprocess.CompletedProcess(
        command, process.returncode, stdout, stderr
    )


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
