from __future__ import annotations

"""Silent headless ESA SNAP 14 subsurface runner (gpt.exe batch).

Runs the SNAP Graph Processing Tool fully headless (``-nosnapshot`` and
``CREATE_NO_WINDOW``) with the operator chain::

    Read -> Speckle-Filter -> BandMaths -> Write

The dB output is then post-processed for subsurface interpretation: a
regional-background residual isolates local anomalies and robust z-score
thresholding isolates high-conductivity metallic target spikes, which are
written as their own GeoTIFF stage. A standalone JSON + HTML report is
always produced.

NOTE: the graph is written as a temporary ``snap_graph.xml`` inside the job
directory and executed via ``gpt.exe <snap_graph.xml>`` (the SNAP 14
graph-file syntax, ``gpt <op>|<graph-file> [options]``); override the
executable with SNAP_GPT_EXE.
"""

import logging
import os
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import numpy as np
import rasterio

import runner_common
from runner_common import RunnerError, array_statistics, build_report, run_silent

LOG = logging.getLogger("carthagoeye-bridge.snap_runner")

DEFAULT_GPT_RELATIVE = Path(r"C:\Program Files\ESA\snap\bin\gpt.exe")
GPT_TIMEOUT_SECONDS = 3600.0
GPT_FILENAMES = frozenset({"gpt.exe"})

#: Name of the temporary SNAP graph file written inside the job directory.
GRAPH_FILENAME = "snap_graph.xml"

#: Line prefixes that mark a real SNAP operator error in gpt output.
SNAP_ERROR_PREFIXES = ("Error:", "OperatorException", "Caused by:")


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


def build_snap_graph_xml(input_path: Path, output_path: Path) -> str:
    """Build the SNAP graph XML executed by ``gpt.exe <snap_graph.xml>``.

    Node chain::

        Read (GeoTIFF) -> Speckle-Filter (Lee 5x5) -> BandMaths -> Write

    A single-band GeoTIFF read by SNAP exposes its only band as ``band_1``
    (not ``Band0``), and ``LinearToFromdB`` rejects generic GeoTIFFs that
    lack specific SAR intensity metadata (Java failure at GPT.java:42). The
    graph therefore pins ``sourceBands=band_1`` on the Speckle filter and
    converts linear values to dB with a standard ``BandMaths`` operator
    computing ``10 * log10(max(band_1, 1e-6))``, which evaluates cleanly on
    any single-band GeoTIFF.
    """
    in_file = xml_escape(str(input_path))
    out_file = xml_escape(str(output_path))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<graph id="CarthagoEyeSnapSubsurface">
  <version>1.0</version>
  <node>
    <id>Read</id>
    <kernelName>Read</kernelName>
    <sources><product>READ</product></sources>
    <parameters>
      <entry key="formatName" value="GeoTIFF"/>
      <entry key="file" value="{in_file}"/>
    </parameters>
  </node>
  <node>
    <id>Speckle-Filter</id>
    <kernelName>Speckle-Filter</kernelName>
    <sources><product>Read</product></sources>
    <parameters>
      <entry key="sourceBands" value="band_1"/>
      <entry key="filter" value="Lee"/>
      <entry key="filterSizeX" value="5"/>
      <entry key="filterSizeY" value="5"/>
      <entry key="numThreads" value="1"/>
    </parameters>
  </node>
  <node>
    <id>BandMaths</id>
    <kernelName>BandMaths</kernelName>
    <sources><product>Speckle-Filter</product></sources>
    <parameters>
      <entry key="targetBands" value="name=band_db,type=float32,expression=10 * log10(max(band_1, 1e-6))"/>
    </parameters>
  </node>
  <node>
    <id>Write</id>
    <kernelName>Write</kernelName>
    <sources><product>BandMaths</product></sources>
    <parameters>
      <entry key="formatName" value="GeoTIFF"/>
      <entry key="file" value="{out_file}"/>
      <entry key="userName" value="carthagoeye"/>
      <entry key="title" value="carthagoeye-snap-subsurface"/>
    </parameters>
  </node>
</graph>
"""


def build_gpt_command(gpt_exe: Path, graph_path: Path) -> list[str]:
    """Silent gpt.exe invocation: ``gpt.exe <snap_graph.xml>``.

    SNAP 14 usage is ``gpt <op>|<graph-file> [options]`` — the graph file
    is the first argument (this build rejects a leading ``-nosnapshot``).
    """
    return [str(gpt_exe), str(graph_path)]


def extract_snap_errors(*outputs: str | None, max_lines: int = 15) -> str:
    """Filter raw gpt.exe output down to the lines carrying the real error.

    A failed gpt.exe run ends with a long Java stack trace whose
    ``at java.base/...`` frames bury the actual operator failure printed
    earlier (a raw tail truncation surfaced the trace tail instead of the
    cause). Keep only the lines that start with ``Error:``,
    ``OperatorException`` or ``Caused by:``, plus the top (non-frame) lines
    printed before the first stack frame — the exception header (e.g.
    ``PT.main(GPT.java:42)``) — so the real SNAP error is never hidden by
    the bottom stack trace.
    """
    kept: list[str] = []
    seen: set[str] = set()
    for output in outputs:
        text = output or ""
        stack_started = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("at "):
                # Java stack frame: never carries the real cause, and it
                # ends the "top lines before at java.base/" zone.
                stack_started = True
                continue
            is_marker = line.startswith(SNAP_ERROR_PREFIXES)
            is_top_header = not stack_started and (
                "Exception" in line or "Error" in line or ".java:" in line
            )
            if is_marker or is_top_header:
                if line not in seen:
                    seen.add(line)
                    kept.append(line)
    if len(kept) > max_lines:
        kept = kept[:max_lines]
    return " | ".join(kept)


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
    source = runner_common.ensure_single_band_input(
        runner_common.input_path(job), job_dir
    )
    db_path = job_dir / "snap-dB.tif"
    graph_path = job_dir / GRAPH_FILENAME
    graph_path.write_text(
        build_snap_graph_xml(source, db_path), encoding="utf-8"
    )
    command = build_gpt_command(executable, graph_path)
    LOG.info("Running silent SNAP graph: %s", graph_path.name)

    # Silent gpt.exe: CREATE_NO_WINDOW + no shell + no stdin (never shows a
    # window and can never block on an invisible prompt). gpt is invoked as
    # ``gpt.exe <snap_graph.xml>`` (SNAP 14 usage: gpt <graph-file> [options]). The child is
    # tracked under the job id so the bridge execution-timeout guard
    # (``_call_with_timeout``) can force-kill the whole process tree (the
    # java.exe JVM under gpt.exe) when the engine wedges; the job is then
    # finalized 'failed' with the real reason instead of staying 'running'
    # forever. The internal timeout below is the last-resort net.
    completed = run_silent(
        command,
        cwd=executable.parent,
        timeout=GPT_TIMEOUT_SECONDS,
        job_id=str(job["job_id"]),
    )
    if completed.returncode != 0 or not db_path.is_file():
        # Never surface the bottom Java stack trace: keep only the real
        # SNAP error lines (Error: / OperatorException / Caused by: and the
        # exception headers before the first "at java.base/" frame). Fall
        # back to a raw tail only when gpt printed nothing recognizable.
        errors = extract_snap_errors(completed.stdout, completed.stderr)
        if not errors:
            errors = (completed.stderr or completed.stdout or "").strip()[-800:]
        raise RunnerError(
            f"SNAP gpt.exe failed with exit code {completed.returncode}. "
            f"{errors}",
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
            "description": "Read -> Speckle-Filter -> BandMaths -> Write (silent gpt.exe).",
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
                "graph_file": GRAPH_FILENAME,
                "operator_chain": [
                    "Read",
                    "Speckle-Filter",
                    "BandMaths",
                    "Write",
                ],
                "exit_code": completed.returncode,
            }
        },
        notes=[
            "gpt.exe ran headless (CREATE_NO_WINDOW) from the graph file.",
            f"The graph was executed as 'gpt.exe {GRAPH_FILENAME}' "
            "(SNAP 14 graph-file syntax).",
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
            GRAPH_FILENAME,
            report_files["report_json"],
            report_files["report_html"],
        ],
        "stages": [stage["name"] for stage in stages],
        "metallic_spike_count": len(spike_candidates),
        "snap": {"executable": str(executable), "exit_code": completed.returncode},
        "reports": report_files,
        "workspaces_dir": str(runner_common.workspaces_root()),
    }