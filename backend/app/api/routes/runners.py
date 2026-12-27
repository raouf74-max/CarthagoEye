from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.runners.bridge_client import DesktopBridgeClient, DesktopBridgeError
from app.runners.jobs import (
    JOB_ID_PATTERN,
    MAX_INPUT_BYTES,
    RunnerJobError,
    RunnerJobStore,
    STATUS_AWAITING_PERMISSION,
    STATUS_COMPLETED,
    STATUS_FAILED,
)

router = APIRouter(prefix="/api/runners", tags=["runners"])

EngineName = Literal["surfer", "snap", "qgis"]

_GTIFF_LITTLE_ENDIAN = b"II*\x00"
_GTIFF_BIG_ENDIAN = b"MM\x00*"

_job_store = RunnerJobStore(settings.runner_workspaces_path)


def _bridge_client() -> DesktopBridgeClient:
    return DesktopBridgeClient(
        settings.desktop_bridge_url,
        token=settings.runner_bridge_token or None,
    )


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(pattern=JOB_ID_PATTERN)


def _job_response(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "engine": job["engine"],
        "status": job["status"],
        "analysis_filter": job.get("analysis_filter"),
        "workspaces_dir": str(_job_store.workspaces_dir),
    }


@router.get("/status")
def runners_status() -> dict[str, Any]:
    """Per-engine detection on the Windows host (Surfer / SNAP / QGIS)."""
    try:
        return _bridge_client().get_status()
    except DesktopBridgeError as exc:
        raise HTTPException(
            status_code=exc.status_code if exc.status_code < 500 else 502,
            detail=exc.message,
        ) from exc


@router.post("/{engine}/prepare")
async def prepare_runner(
    engine: EngineName,
    request: Request,
    x_analysis_filter: str = Header(default="subsurface", alias="X-Analysis-Filter"),
) -> dict[str, Any]:
    """Stage a job in the shared workspaces. NEVER launches anything.

    The job is created in ``awaiting_permission`` state; the engine only runs
    through the separate ``/execute`` endpoint.
    """
    analysis_filter = x_analysis_filter.strip()[:64] or "subsurface"
    if request.headers.get("Transfer-Encoding"):
        raise HTTPException(
            status_code=400,
            detail="Send the GeoTIFF with a fixed Content-Length.",
        )
    try:
        content_length = int(request.headers.get("Content-Length", "0"))
    except ValueError as exc:
        raise HTTPException(
            status_code=411, detail="A Content-Length header is required."
        ) from exc
    if content_length < 1:
        raise HTTPException(status_code=400, detail="The input GeoTIFF is empty.")
    if content_length > MAX_INPUT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="The input GeoTIFF exceeds the 64 MiB limit.",
        )
    payload = await request.body()
    if len(payload) != content_length:
        raise HTTPException(
            status_code=400, detail="The GeoTIFF upload was incomplete."
        )
    if not (payload.startswith(_GTIFF_LITTLE_ENDIAN) or payload.startswith(_GTIFF_BIG_ENDIAN)):
        raise HTTPException(
            status_code=415,
            detail="The input must be a GeoTIFF (TIFF magic bytes required).",
        )
    try:
        job = _job_store.create_job(engine, payload, analysis_filter)
    except RunnerJobError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {
        **_job_response(job),
        "message": (
            "Job prepared and waiting for explicit permission. Execution "
            "requires POST /api/runners/{engine}/execute."
        ),
    }


@router.post("/{engine}/execute")
def execute_runner(engine: EngineName, body: ExecuteRequest) -> dict[str, Any]:
    """Run the prepared job silently on the Windows host — exactly once.

    Strict gate: the job must exist and be in ``awaiting_permission`` state.
    """
    try:
        job = _job_store.mark_running(body.job_id, engine)
    except RunnerJobError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    try:
        result = _bridge_client().execute(engine, body.job_id)
    except DesktopBridgeError as exc:
        if exc.connection_failed:
            # The request never reached the bridge, so the job was not run:
            # keep the strict gate intact by returning it to
            # awaiting_permission for a safe retry.
            _job_store.finalize(
                body.job_id, STATUS_AWAITING_PERMISSION, error=exc.message
            )
        else:
            # The bridge may already have claimed and executed the job; a
            # response-level failure must not re-arm the execute-once gate.
            _job_store.finalize(body.job_id, STATUS_FAILED, error=exc.message)
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _job_store.finalize(body.job_id, STATUS_COMPLETED, result=result)
    return {
        **_job_response({**job, "status": STATUS_COMPLETED}),
        "result": result,
    }
