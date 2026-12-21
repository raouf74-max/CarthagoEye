from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: The three independent silent subsurface engines.
RUNNER_ENGINES: frozenset[str] = frozenset({"surfer", "snap", "qgis"})

STATUS_AWAITING_PERMISSION = "awaiting_permission"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

JOB_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
MAX_INPUT_BYTES = 64 * 1024 * 1024


class RunnerJobError(Exception):
    """Job-store/gate failure carrying the HTTP status to surface."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RunnerJobStore:
    """Filesystem-backed runner job store shared with the desktop bridge.

    Every job lives in ``<workspaces>/<job_id>/`` with a ``job.json`` record
    and the uploaded ``input.tif``. The bridge reads the very same directory
    (shared Docker volume on Linux, same repo path on a native Windows host),
    so the strict ``awaiting_permission`` gate is enforceable on both sides.
    """

    def __init__(self, workspaces_dir: Path) -> None:
        self.workspaces_dir = Path(workspaces_dir)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ util
    def _job_dir(self, job_id: str) -> Path:
        if not JOB_ID_PATTERN.match(job_id or ""):
            raise RunnerJobError("Invalid runner job identifier.", 422)
        return self.workspaces_dir / job_id

    def _job_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        path = self._job_path(job_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_job(self, job: dict[str, Any]) -> None:
        job["updated_at"] = _utc_now()
        path = self._job_path(str(job["job_id"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ----------------------------------------------------------------- gate
    @staticmethod
    def require_awaiting_permission(job: dict[str, Any] | None, job_id: str) -> dict[str, Any]:
        """Strict gate: only a freshly prepared job may ever be executed."""
        if job is None:
            raise RunnerJobError(
                f"Runner job '{job_id}' was not found. Call "
                f"/api/runners/{{engine}}/prepare first.",
                404,
            )
        if job.get("status") != STATUS_AWAITING_PERMISSION:
            raise RunnerJobError(
                f"Runner job '{job_id}' is '{job.get('status')}' and can no "
                "longer be executed; only jobs in 'awaiting_permission' "
                "state may run, and only once.",
                409,
            )
        return job

    # -------------------------------------------------------------- actions
    def create_job(
        self, engine: str, payload: bytes, analysis_filter: str
    ) -> dict[str, Any]:
        if engine not in RUNNER_ENGINES:
            raise RunnerJobError(
                f"Unknown runner engine '{engine}'.", 422
            )
        if not payload:
            raise RunnerJobError("An input GeoTIFF payload is required.", 400)
        if len(payload) > MAX_INPUT_BYTES:
            raise RunnerJobError(
                "The input GeoTIFF exceeds the 64 MiB limit.", 413
            )
        job_id = uuid.uuid4().hex
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=False)
        (job_dir / "input.tif").write_bytes(payload)
        job = {
            "job_id": job_id,
            "engine": engine,
            "status": STATUS_AWAITING_PERMISSION,
            "analysis_filter": analysis_filter,
            "input_file": "input.tif",
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        self._write_job(job)
        return job

    def mark_running(self, job_id: str, engine: str) -> dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            self.require_awaiting_permission(job, job_id)
            assert job is not None
            if job.get("engine") != engine:
                raise RunnerJobError(
                    f"Runner job '{job_id}' was prepared for engine "
                    f"'{job.get('engine')}', not '{engine}'.",
                    409,
                )
            job["status"] = STATUS_RUNNING
            self._write_job(job)
            return job

    def finalize(
        self,
        job_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            if job is None:
                raise RunnerJobError(
                    f"Runner job '{job_id}' was not found.", 404
                )
            job["status"] = status
            if result is not None:
                job["result"] = result
            if error is not None:
                job["error"] = error
            self._write_job(job)
            return job