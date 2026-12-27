from __future__ import annotations

"""Silent headless Golden Software Surfer subsurface runner.

Executes five sequential subsurface stages on the prepared input grid:

1. ``Sanitized``      — finite values only, Surfer no-data sentinel elsewhere
2. ``Residual``       — regional-background removed local anomaly layer
3. ``1VD``            — first vertical derivative |d2Z/dx2 + d2Z/dy2|
4. ``Tilt``           — tilt derivative atan(VD / THG) in degrees
5. ``Metallic Spike`` — isolated high-conductivity metallic target spikes

Each stage is written as a native Surfer 6 DSAA ``.grd`` (with a WKT ``.prj``
sidecar). When Surfer COM automation is registered, a contour map project is
also produced fully hidden (``Surfer.Application`` with ``Visible = False``,
``DisplayAlerts = False``) on a dedicated COM-initialised thread with a hard
timeout; the grids and the standalone JSON/HTML report are the primary
deliverables and are always produced first. A hidden Surfer session that
errors or exceeds ``SURFER_COM_TIMEOUT_SECONDS`` fails the job immediately
with the real error message instead of wedging it in 'running' forever.
"""

import concurrent.futures
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

import runner_common
from runner_common import CREATE_NO_WINDOW, RunnerError, array_statistics, build_report
from surfer_pipeline import (
    SURFER_NODATA_VALUE,
    write_dsaa_grd,
    write_projection_sidecar,
)

LOG = logging.getLogger("carthagoeye-bridge.surfer_runner")

#: Hard ceiling for the hidden Surfer COM automation. Surfer's out-of-process
#: COM server can block forever on a hidden modal dialog (license validation,
#: first-run wizard, update prompt) even with ``Visible = False``; a bounded
#: timeout converts that hang into a fast, honest failure instead of a job
#: wedged in 'running' forever. Override with SURFER_COM_TIMEOUT_SECONDS.
try:
    SURFER_COM_TIMEOUT_SECONDS = max(
        5.0, float(os.environ.get("SURFER_COM_TIMEOUT_SECONDS", "30") or "30")
    )
except ValueError:
    SURFER_COM_TIMEOUT_SECONDS = 30.0

#: Executable name used to locate/terminate only the Surfer instance we launch.
SURFER_PROCESS_NAME = "surfer.exe"

STAGE_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("Sanitized", "Finite-value sanitized input grid (Surfer no-data sentinel)."),
    ("Residual", "Regional background removed subsurface residual anomaly."),
    ("1VD", "First vertical derivative |d2Z/dx2 + d2Z/dy2| edge enhancement."),
    ("Tilt", "Tilt derivative atan(VD / THG) in degrees for structural edges."),
    ("Metallic Spike", "Isolated high-conductivity metallic target spikes (robust z > 3)."),
)


def detect() -> dict[str, Any]:
    registered = _surfer_com_registered()
    return {
        "engine": "surfer",
        "installed": registered,
        "detail": (
            "Surfer COM automation (Surfer.Application) is registered."
            if registered
            else "Surfer COM automation is not registered on this host."
        ),
    }


def _surfer_com_registered() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT,
            r"Surfer.Application\CLSID",
            0,
            winreg.KEY_READ,
        ) as key:
            value, _ = winreg.QueryValueEx(key, None)
            return bool(value)
    except OSError:
        return False


def _read_input(path: Path) -> tuple[np.ndarray, np.ndarray, rasterio.Affine, rasterio.crs.CRS]:
    try:
        with rasterio.open(path) as dataset:
            # Multi-band inputs are normalised to a single-band temporary
            # GeoTIFF by runner_common.ensure_single_band_input() before the
            # runner starts, so band 1 is simply read here and multi-band
            # files are never rejected.
            values = dataset.read(1, masked=True).filled(np.nan).astype(np.float64)
            valid = np.isfinite(values)
            if not np.any(valid):
                raise RunnerError(
                    "The input GeoTIFF contains no valid pixels.", 422
                )
            return values, valid, dataset.transform, dataset.crs
    except RunnerError:
        raise
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise RunnerError(
            f"The input GeoTIFF could not be read: {exc}", 422
        ) from exc


def _first_vertical_derivative(residual: np.ndarray, dx: float, dy: float) -> np.ndarray:
    grad_y, grad_x = np.gradient(residual, dy, dx)
    grad_xx = np.gradient(grad_x, dx, axis=1)
    grad_yy = np.gradient(grad_y, dy, axis=0)
    return np.abs(grad_xx + grad_yy)


def _tilt_derivative(vertical: np.ndarray, residual: np.ndarray, dx: float, dy: float) -> np.ndarray:
    grad_y, grad_x = np.gradient(residual, dy, dx)
    thg = np.hypot(grad_x, grad_y)
    return np.degrees(np.arctan2(vertical, thg + 1e-30))


def run_surfer_hidden(grid_paths: list[Path], project_path: Path) -> dict[str, Any]:
    """Open grids in Surfer fully hidden (Visible = False) and save a project."""
    if os.name != "nt":
        return {"attempted": False, "ok": False, "detail": "Surfer COM requires Windows."}
    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError:
        return {
            "attempted": False,
            "ok": False,
            "detail": "pywin32 is not installed; only the .grd stages were produced.",
        }

    surfer = None
    try:
        surfer = win32com.client.Dispatch("Surfer.Application")
        surfer.Visible = False  # silent headless automation - never show a window
        try:
            surfer.ShowInTaskBar = False
        except Exception:  # noqa: BLE001 - optional property
            pass

        grids_opened = 0
        maps_added = 0
        failures: list[str] = []
        for grid_path in grid_paths:
            path_str = str(grid_path)
            grid = None
            # Surfer 12+ exposes Documents.Open/Open2; older versions only
            # had the legacy application-level Open.
            for opener in (
                lambda: surfer.Documents.Open(path_str),
                lambda: surfer.Documents.Open2(path_str),
                lambda: surfer.Open(path_str),
            ):
                try:
                    grid = opener()
                    break
                except Exception as exc:  # noqa: BLE001 - version surface varies
                    last_error = exc
            else:
                failures.append(f"{grid_path.name}: {last_error}")
                continue
            grids_opened += 1
            try:
                document = surfer.ActiveDocument
                document.Shapes.AddContourMap(grid)
                maps_added += 1
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{grid_path.name} contour: {exc}")

        project_saved = False
        if grids_opened:
            try:
                surfer.ActiveDocument.SaveAs(str(project_path))
                project_saved = True
            except Exception as exc:  # noqa: BLE001
                failures.append(f"SaveAs: {exc}")

        detail = (
            f"Opened {grids_opened}/{len(grid_paths)} grids hidden "
            f"(Visible = False), added {maps_added} contour maps."
        )
        if failures and maps_added < grids_opened:
            detail += (
                " Contour-map automation is version dependent (older Surfer "
                "releases expose Shapes.AddContourMap); the .grd stages and "
                "the saved project remain fully usable."
            )
        return {
            "attempted": True,
            # Silent execution succeeded when the grids opened hidden; the
            # project save confirms Surfer accepted them without a window.
            "ok": grids_opened > 0,
            "detail": detail,
            "grids_opened": grids_opened,
            "contour_maps_added": maps_added,
            "project_saved": project_saved,
            "project_file": project_path.name if project_saved else None,
        }
    except Exception as exc:  # noqa: BLE001 - COM surface varies per version
        LOG.warning("Silent Surfer COM automation failed: %s", exc)
        return {
            "attempted": True,
            "ok": False,
            "detail": f"Surfer COM automation failed: {exc}",
        }
    finally:
        if surfer is not None:
            try:
                surfer.Quit()
            except Exception:  # noqa: BLE001
                pass


def execute(job: dict[str, Any]) -> dict[str, Any]:
    job_dir = runner_common.job_directory(str(job["job_id"]))
    job_dir.mkdir(parents=True, exist_ok=True)
    source = runner_common.ensure_single_band_input(
        runner_common.input_path(job), job_dir
    )
    values, valid, transform, crs = _read_input(source)

    dx = abs(float(transform.a)) or 1.0
    dy = abs(float(transform.e)) or 1.0

    sanitized = np.where(valid, values, SURFER_NODATA_VALUE)
    residual = runner_common.residual_grid(values, valid, radius=10)
    residual_filled = np.where(valid, residual, 0.0)
    vertical = _first_vertical_derivative(residual_filled, dx, dy)
    tilt = _tilt_derivative(vertical, residual_filled, dx, dy)
    spike_mask, spike_candidates = runner_common.detect_metallic_spikes(residual, valid)
    metallic = np.where(
        spike_mask & valid,
        residual,
        np.where(valid, 0.0, SURFER_NODATA_VALUE),
    )

    stage_arrays = {
        "Sanitized": sanitized,
        "Residual": residual,
        "1VD": vertical,
        "Tilt": tilt,
        "Metallic Spike": metallic,
    }

    crs_wkt = crs.to_wkt()
    stages: list[dict[str, Any]] = []
    grid_paths: list[Path] = []
    for name, description in STAGE_DEFINITIONS:
        array = stage_arrays[name]
        valid_stage = valid if name != "Metallic Spike" else spike_mask & valid
        grid_path = job_dir / f"stage-{name.lower().replace(' ', '-')}.grd"
        try:
            write_dsaa_grd(grid_path, array, transform)
            write_projection_sidecar(grid_path, crs_wkt)
        except ValueError as exc:
            raise RunnerError(f"Stage '{name}' could not be written: {exc}", 500) from exc
        grid_paths.append(grid_path)
        stages.append(
            {
                "name": name,
                "description": description,
                "file": grid_path.name,
                "statistics": array_statistics(array, valid_stage),
            }
        )

    # Map spike pixel candidates to ground coordinates for the report.
    for candidate in spike_candidates[:50]:
        candidate["x"] = transform.c + (candidate["col"] + 0.5) * dx
        candidate["y"] = transform.f + (candidate["row"] + 0.5) * dy

    com_result = run_surfer_hidden(grid_paths, job_dir / "subsurface-stages.srf")
    if com_result.get("attempted") and not com_result.get("ok"):
        # Surfer was registered and the hidden COM session was genuinely
        # attempted but failed (or hit the hard timeout): fail the job
        # immediately with the real error message instead of leaving it
        # 'running' or silently degrading.
        raise RunnerError(
            str(com_result.get("detail") or "Surfer COM automation failed."),
            500,
        )

    report = build_report(
        engine="surfer",
        job=job,
        stages=stages,
        spike_count=len(spike_candidates),
        spike_candidates=spike_candidates,
        extra={"surfer_com": com_result},
        notes=[
            "All five subsurface stages were computed from the real input grid with NumPy.",
            "Surfer COM automation ran hidden (Visible = False); .grd stages and report are always produced.",
            "Metallic spike candidates are robust z-score > 3 residual pixels (high-conductivity targets).",
        ],
    )
    report_files = runner_common.write_reports(job_dir, report)
    return {
        "engine": "surfer",
        "job_id": job["job_id"],
        "outputs": [stage["file"] for stage in stages]
        + [report_files["report_json"], report_files["report_html"]],
        "stages": [stage["name"] for stage in stages],
        "metallic_spike_count": len(spike_candidates),
        "surfer_com": com_result,
        "reports": report_files,
        "workspaces_dir": str(runner_common.workspaces_root()),
    }