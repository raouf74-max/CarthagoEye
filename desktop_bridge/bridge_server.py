from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import rasterio
from rasterio.io import MemoryFile
from rasterio.shutil import copy as copy_raster


HOST = "127.0.0.1"
PORT = 8765
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_RASTER_PIXELS = 16_000_000
GSAG_NODATA_VALUE = 1.70141e38
ALLOWED_FILTERS = frozenset(
    {
        "ferrous_minerals_ratio",
        "clay_minerals_ratio",
        "savi",
        "sar_vv_vh_ratio",
        "brightness_temperature",
    }
)
DEFAULT_ALLOWED_ORIGINS = frozenset(
    {
        "http://localhost:15173",
        "http://127.0.0.1:15173",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    }
)
RUNNER_ENGINES = ("surfer", "snap", "qgis")
#: Extra loopback-style host accepted for server-to-server calls coming from
#: the Dockerized backend through the Docker Desktop host gateway.
DOCKER_HOSTNAME = "host.docker.internal"
EXPORT_LOCK = threading.Lock()
LOG = logging.getLogger("carthagoeye-bridge")


class BridgeError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class AnalysisRaster:
    values: np.ndarray
    width: int
    height: int
    transform: rasterio.Affine
    crs: rasterio.crs.CRS
    epsg: int
    crs_name: str

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        left = self.transform.c
        top = self.transform.f
        right = left + self.width * self.transform.a
        bottom = top + self.height * self.transform.e
        return left, bottom, right, top


def _allowed_origins() -> frozenset[str]:
    configured = os.environ.get("CARTHAGO_BRIDGE_ALLOWED_ORIGINS")
    if not configured:
        return DEFAULT_ALLOWED_ORIGINS

    origins = frozenset(
        origin.strip().rstrip("/")
        for origin in configured.split(",")
        if origin.strip()
    )
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError(
                "CARTHAGO_BRIDGE_ALLOWED_ORIGINS may contain only explicit "
                "http://localhost:<port> or http://127.0.0.1:<port> origins."
            )
    return origins


def _exports_directory() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "CarthagoEye" / "exports"


def _validate_raster(payload: bytes, expected_filter: str) -> AnalysisRaster:
    try:
        with MemoryFile(payload) as memory_file:
            with memory_file.open() as dataset:
                if dataset.driver != "GTiff":
                    raise BridgeError("يقبل الجسر ملف GeoTIFF للتحليل فقط.")
                if dataset.count != 1:
                    raise BridgeError(
                        "يجب أن يحتوي ملف التحليل على نطاق GeoTIFF واحد فقط."
                    )
                if dataset.descriptions[0] != expected_filter:
                    raise BridgeError(
                        "اسم الفلتر في GeoTIFF لا يطابق الفلتر المحدد."
                    )
                if dataset.width < 1 or dataset.height < 1:
                    raise BridgeError("أبعاد GeoTIFF غير صالحة.")
                if dataset.width * dataset.height > MAX_RASTER_PIXELS:
                    raise BridgeError(
                        "حجم شبكة التحليل يتجاوز الحد المحلي البالغ "
                        f"{MAX_RASTER_PIXELS:,} بكسل.",
                        413,
                    )
                if dataset.crs is None or not dataset.crs.is_projected:
                    raise BridgeError(
                        "يتطلب الجسر GeoTIFF بإحداثيات مسقطة معروفة، مثل UTM."
                    )

                epsg = dataset.crs.to_epsg()
                if epsg is None:
                    raise BridgeError(
                        "لم يُعثر على رمز EPSG موثوق في نظام إحداثيات GeoTIFF."
                    )
                if dataset.crs.linear_units.lower() not in {
                    "metre",
                    "meter",
                    "metres",
                    "meters",
                }:
                    raise BridgeError(
                        "يجب أن تكون وحدة المحاور المسقطة في GeoTIFF هي المتر."
                    )

                transform = dataset.transform
                tolerance = max(abs(transform.a), abs(transform.e), 1.0) * 1e-10
                if (
                    transform.a <= 0
                    or transform.e >= 0
                    or abs(transform.b) > tolerance
                    or abs(transform.d) > tolerance
                ):
                    raise BridgeError(
                        "يدعم الجسر شبكة GeoTIFF شمالية الاتجاه وغير مدوّرة فقط."
                    )

                masked = dataset.read(1, masked=True).astype(np.float32)
                values = np.asarray(masked.filled(np.nan), dtype=np.float32)
                if not np.isfinite(values).any():
                    raise BridgeError("لا يحتوي GeoTIFF على بكسلات فيزيائية صالحة.")
                return AnalysisRaster(
                    values=values,
                    width=dataset.width,
                    height=dataset.height,
                    transform=transform,
                    crs=dataset.crs,
                    epsg=epsg,
                    crs_name=f"EPSG:{epsg}",
                )
    except BridgeError:
        raise
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise BridgeError(
            "تعذر قراءة GeoTIFF المرسل. أعد تشغيل التحليل ونزّل النتيجة الأصلية.",
            422,
        ) from exc


def _make_output_path(suffix: str) -> Path:
    output_dir = _exports_directory()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BridgeError("تعذر إنشاء مجلد مخرجات CarthagoEye المحلي.", 500) from exc
    return output_dir / f"analysis-{uuid.uuid4().hex}{suffix}"


def _write_surfer_grid(payload: bytes, analysis_filter: str) -> Path:
    if analysis_filter not in ALLOWED_FILTERS:
        raise BridgeError("نوع الفلتر غير معتمد.")
    raster = _validate_raster(payload, analysis_filter)

    grid_path = _make_output_path(".grd")
    projection_path = grid_path.with_suffix(".prj")
    try:
        with rasterio.Env() as environment:
            if "GSAG" not in environment.drivers():
                raise BridgeError(
                    "نسخة GDAL المثبتة لا توفر برنامج تشغيل Surfer GSAG؛ "
                    "ثبّت إصدار Rasterio/GDAL المتوافق."
                )
            sanitized = np.where(
                np.isfinite(raster.values),
                raster.values,
                GSAG_NODATA_VALUE,
            ).astype(np.float64)
            with MemoryFile() as normalized_file:
                with normalized_file.open(
                    driver="GTiff",
                    height=raster.height,
                    width=raster.width,
                    count=1,
                    dtype="float64",
                    crs=raster.crs,
                    transform=raster.transform,
                    nodata=GSAG_NODATA_VALUE,
                ) as normalized:
                    normalized.write(sanitized, 1)
                with normalized_file.open() as source:
                    copy_raster(source, str(grid_path), driver="GSAG")
                    projection_path.write_text(
                        raster.crs.to_wkt(), encoding="utf-8"
                    )
    except BridgeError:
        grid_path.unlink(missing_ok=True)
        projection_path.unlink(missing_ok=True)
        raise
    except (OSError, rasterio.errors.RasterioError, ValueError) as exc:
        grid_path.unlink(missing_ok=True)
        projection_path.unlink(missing_ok=True)
        raise BridgeError("تعذر تحويل GeoTIFF إلى شبكة Surfer GSAG.", 500) from exc

    return grid_path


import qgis_runner
import runner_common
import snap_runner
import surfer_runner
from runner_common import RunnerError

RUNNER_MODULES = {
    "surfer": surfer_runner,
    "snap": snap_runner,
    "qgis": qgis_runner,
}

#: One execution lock per engine: the Surfer runner shares the COM export
#: lock with the legacy /api/v1/surfer path (a single hidden Surfer session
#: at a time), while SNAP and QGIS child processes are independent and may
#: execute concurrently.
RUNNER_LOCKS: dict[str, threading.Lock] = {
    "surfer": EXPORT_LOCK,
    "snap": threading.Lock(),
    "qgis": threading.Lock(),
}

#: Hard ceiling for a single silent runner execution (Surfer/SNAP/QGIS).
#: A wedged engine must never hold the execute request - and with it
#: EXPORT_LOCK - hostage forever: when the ceiling is hit the job is
#: finalized as 'failed' with the timeout as the explicit error reason and
#: the request is released. Override with RUNNER_EXECUTE_TIMEOUT_SECONDS.
try:
    RUNNER_EXECUTE_TIMEOUT_SECONDS = max(
        5.0,
        float(os.environ.get("RUNNER_EXECUTE_TIMEOUT_SECONDS", "300") or "300"),
    )
except ValueError:
    RUNNER_EXECUTE_TIMEOUT_SECONDS = 300.0

#: How often the periodic stale-job reaper scans for jobs whose bridge
#: thread is gone (restart mid-run, lost finalize). Override with
#: RUNNER_STALE_REAPER_INTERVAL_SECONDS.
try:
    STALE_REAPER_INTERVAL_SECONDS = max(
        5.0,
        float(
            os.environ.get("RUNNER_STALE_REAPER_INTERVAL_SECONDS", "30") or "30"
        ),
    )
except ValueError:
    STALE_REAPER_INTERVAL_SECONDS = 30.0

#: Job ids whose execute request is currently owned by this bridge process.
#: The periodic reaper skips its pass while this set is non-empty so a
#: legitimately slow engine inside its execute-timeout window is never
#: reaped (reap_stale_running_jobs judges purely by 'updated_at' age).
_ACTIVE_EXECUTIONS: set[str] = set()
_ACTIVE_EXECUTIONS_LOCK = threading.Lock()
_STOP_REAPER = threading.Event()


def _call_with_timeout(
    func: Any,
    *args: Any,
    timeout: float,
    timeout_detail: str,
    timeout_status: int = 504,
    **kwargs: Any,
) -> Any:
    """Run ``func`` on a daemon thread bounded by a hard wall-clock timeout.

    A wedged call (hidden Surfer COM session, frozen gpt.exe, ...) must
    never hang the request thread forever. When the timeout elapses the
    daemon worker is abandoned in the background and a RunnerError carrying
    ``timeout_detail`` is raised so the caller can fail the job with an
    explicit reason. The abandoned worker never touches ``job.json`` (only
    the request thread finalizes jobs), so a late result can never
    overwrite the 'failed' status with a stale success.
    """
    outcome: dict[str, Any] = {}
    finished = threading.Event()

    def _worker() -> None:
        try:
            outcome["result"] = func(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised on waiter thread
            outcome["error"] = exc
        finally:
            finished.set()

    name = getattr(func, "__name__", "runner-call")
    worker = threading.Thread(
        target=_worker, name=f"timeout-guard-{name}", daemon=True
    )
    worker.start()
    if not finished.wait(timeout):
        LOG.warning(
            "%s exceeded its %.0f second timeout and was abandoned", name, timeout
        )
        raise RunnerError(timeout_detail, timeout_status)
    error = outcome.get("error")
    if error is not None:
        raise error
    return outcome["result"]


def _reap_stale_running_jobs_periodically() -> None:
    """Periodically auto-fail jobs wedged in 'running' beyond the stale timeout.

    The pass is skipped while this process owns live executions: a slow but
    legitimate engine inside its ``RUNNER_EXECUTE_TIMEOUT_SECONDS`` window
    must not be reaped, while jobs orphaned by an earlier bridge crash are
    still converted to 'failed' with an explicit reason.
    """
    while not _STOP_REAPER.wait(STALE_REAPER_INTERVAL_SECONDS):
        with _ACTIVE_EXECUTIONS_LOCK:
            active = bool(_ACTIVE_EXECUTIONS)
        if active:
            continue
        try:
            runner_common.reap_stale_running_jobs()
        except Exception:  # noqa: BLE001 - reaper must never kill the bridge
            LOG.exception("Periodic stale-job reaper failed")


def _dotenv_pairs(path: Path) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if not path.is_file():
        return pairs
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return pairs
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        cleaned = value.strip()
        if (
            len(cleaned) >= 2
            and cleaned[0] == cleaned[-1]
            and cleaned[0] in {'"', "'"}
        ):
            cleaned = cleaned[1:-1]
        if cleaned:
            pairs.append((key, cleaned))
    return pairs


def _load_repo_dotenv(dotenv_path: Path | None = None) -> None:
    """Load the repo-root ``.env`` plus the bridge-local ``desktop_bridge/.env``.

    Variables already present in the process environment always win. When the
    same key is defined in both files, the bridge-local ``desktop_bridge/.env``
    value takes precedence over the repo-root one.
    """
    if dotenv_path is not None:
        for key, value in _dotenv_pairs(dotenv_path):
            os.environ.setdefault(key, value)
        return
    bridge_env = Path(__file__).resolve().parent / ".env"
    repo_env = Path(__file__).resolve().parents[1] / ".env"
    for path in (bridge_env, repo_env):
        for key, value in _dotenv_pairs(path):
            os.environ.setdefault(key, value)


def _bridge_token() -> str | None:
    token = os.environ.get("RUNNER_BRIDGE_TOKEN", "").strip()
    return token or None


def _check_bridge_token(headers: Any, path: str) -> None:
    """Optional shared-secret gate for runner endpoints called by Docker."""
    if not path.startswith("/api/v1/runners"):
        return
    expected = _bridge_token()
    if expected is None:
        return
    if headers.get("X-Bridge-Token", "") != expected:
        raise BridgeError("رمز الجسر غير صحيح لمسارات المشغّلات.", 403)


def _runner_status_payload() -> dict[str, Any]:
    engines = {}
    for engine in RUNNER_ENGINES:
        try:
            engines[engine] = RUNNER_MODULES[engine].detect()
        except Exception:  # noqa: BLE001 - detection must never crash status
            LOG.exception("Runner detection failed for %s", engine)
            engines[engine] = {
                "engine": engine,
                "installed": False,
                "detail": "Detection failed; review the bridge log.",
            }
    return {
        "status": "ok",
        "service": "CarthagoEye silent subsurface runners",
        "engines": engines,
        "workspaces_dir": str(runner_common.workspaces_root()),
        "execution_model": "prepare stages a job in awaiting_permission; execute runs it silently exactly once",
    }


def _validate_runner_payload(payload: bytes) -> None:
    """Decode-time gate for bridge-prepared runner jobs.

    The backend enforces a cheap magic-bytes check when it stages a job;
    this validates the actual raster (driver, dimensions, decoded pixel cap,
    CRS) before the payload is accepted on the bridge side, so an oversized
    or corrupt GeoTIFF fails fast instead of wedging a silent engine later.
    """
    try:
        with MemoryFile(payload) as memory_file:
            with memory_file.open() as dataset:
                if dataset.driver != "GTiff":
                    raise BridgeError("يقبل الجسر ملف GeoTIFF للمشتغلات فقط.")
                if dataset.width < 1 or dataset.height < 1:
                    raise BridgeError("أبعاد GeoTIFF غير صالحة.")
                if dataset.width * dataset.height > runner_common.MAX_RASTER_PIXELS:
                    raise BridgeError(
                        "حجم شبكة التحليل يتجاوز الحد المحلي البالغ "
                        f"{runner_common.MAX_RASTER_PIXELS:,} بكسل.",
                        413,
                    )
                if dataset.crs is None:
                    raise BridgeError("يتطلب الجسر GeoTIFF محدد الإحداثيات.")
    except BridgeError:
        raise
    except (rasterio.errors.RasterioError, OSError, ValueError) as exc:
        raise BridgeError(
            "تعذر قراءة GeoTIFF المرسل إلى المشتغلات. أعد تشغيل التحليل.", 422
        ) from exc


def _handle_runner_prepare(engine: str, payload: bytes) -> dict[str, Any]:
    _validate_runner_payload(payload)
    analysis_filter = ""
    job = runner_common.create_job(engine, payload, analysis_filter)
    return {
        "job_id": job["job_id"],
        "engine": job["engine"],
        "status": job["status"],
        "message": (
            "Job prepared and waiting for explicit permission. Execution "
            "requires POST /api/v1/runners/{engine}/execute."
        ),
        "workspaces_dir": str(runner_common.workspaces_root()),
    }


def _kill_job_child_processes(engine: str, job_id: str) -> None:
    """Force-kill every silent child process tree tracked for ``job_id``.

    Called whenever a runner execution fails or exceeds the hard execution
    timeout: the abandoned worker thread can no longer be stopped from the
    inside, so the process registry in :mod:`runner_common` is the only way
    to reach the wedged child (gpt.exe JVM, qgis_process .bat chain, ...).
    Failures here must never mask the original runner error.
    """
    try:
        killed = runner_common.kill_job_processes(job_id)
    except Exception:  # noqa: BLE001 - cleanup must never mask the failure
        LOG.exception(
            "Force-kill of tracked child processes failed for '%s' job %s",
            engine,
            job_id,
        )
        return
    if killed:
        LOG.warning(
            "Force-killed %d tracked child process tree(s) of failed "
            "'%s' runner job %s",
            killed,
            engine,
            job_id,
        )


def _handle_runner_execute(engine: str, body: dict[str, Any]) -> dict[str, Any]:
    job_id = str(body.get("job_id", ""))
    job = runner_common.claim_job(job_id, engine)  # strict awaiting_permission gate
    with _ACTIVE_EXECUTIONS_LOCK:
        _ACTIVE_EXECUTIONS.add(job_id)
    try:
        result = _call_with_timeout(
            RUNNER_MODULES[engine].execute,
            job,
            timeout=RUNNER_EXECUTE_TIMEOUT_SECONDS,
            timeout_detail=(
                f"The {engine} runner exceeded its "
                f"{RUNNER_EXECUTE_TIMEOUT_SECONDS:.0f} second execution "
                "timeout; the silent engine hung and the job was marked "
                "'failed' instead of staying 'running' forever."
            ),
        )
    except RunnerError as exc:
        # Includes the execution-timeout hit: the wedged job is finalized
        # as 'failed' with the timeout as its explicit error reason. Any
        # silent child process tree still tracked for this job (the java.exe
        # JVM under gpt.exe, the cmd.exe + qgis_process.exe chain, ...) is
        # force-killed first so a wedged engine never outlives its
        # already-failed job.
        _kill_job_child_processes(engine, job_id)
        runner_common.finalize_job(job_id, runner_common.STATUS_FAILED, error=exc.message)
        raise
    except Exception as exc:  # noqa: BLE001 - surface as runner failure
        LOG.exception("Silent runner '%s' failed for job %s", engine, job_id)
        _kill_job_child_processes(engine, job_id)
        runner_common.finalize_job(
            job_id, runner_common.STATUS_FAILED, error=str(exc)
        )
        raise RunnerError(
            f"The {engine} runner failed: {exc}", 500
        ) from exc
    finally:
        with _ACTIVE_EXECUTIONS_LOCK:
            _ACTIVE_EXECUTIONS.discard(job_id)
    runner_common.finalize_job(
        job_id, runner_common.STATUS_COMPLETED, result=result
    )
    return {"status": "completed", "engine": engine, "job_id": job_id, **result}


def _parse_runner_post_path(path: str) -> tuple[str, str] | None:
    """Return (engine, action) for /api/v1/runners/{engine}/{prepare|execute}."""
    parts = path.strip("/").split("/")
    if len(parts) == 5 and parts[:3] == ["api", "v1", "runners"]:
        engine, action = parts[3], parts[4]
        if engine in RUNNER_ENGINES and action in {"prepare", "execute"}:
            return engine, action
    return None


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "CarthagoEyeBridge"
    sys_version = ""

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        origin: str | None = None,
    ) -> None:
        body = _json_bytes(payload)
        self.send_response(status_code)
        if origin is not None:
            self._add_cors_headers(origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _validate_browser_request(self) -> str | None:
        if self.headers.get("Host", "").casefold() not in {
            f"{HOST}:{PORT}",
            f"localhost:{PORT}",
            f"{DOCKER_HOSTNAME}:{PORT}",
        }:
            raise BridgeError("اسم المضيف غير مسموح به لهذا الجسر المحلي.", 403)

        origin = self.headers.get("Origin", "").rstrip("/")
        if origin:
            if origin not in _allowed_origins():
                raise BridgeError("مصدر الطلب غير مسموح به لهذا الجسر المحلي.", 403)
            return origin
        # No Origin header: server-to-server call (Dockerized backend via
        # host.docker.internal). The bridge binds to loopback only.
        return None

    def _add_cors_headers(self, origin: str) -> None:
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Analysis-Filter",
        )
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Vary", "Origin")

    def do_OPTIONS(self) -> None:
        origin: str | None = None
        try:
            origin = self._validate_browser_request()
            requested_method = self.headers.get(
                "Access-Control-Request-Method", ""
            ).upper()
            if requested_method not in {"GET", "POST"}:
                raise BridgeError("طريقة الطلب غير مسموح بها.", 405)
            self.send_response(204)
            self._add_cors_headers(origin)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except BridgeError as exc:
            self._send_json(exc.status_code, {"detail": str(exc)}, origin)
        except Exception:
            LOG.exception("Unhandled local desktop bridge preflight failure")
            self._send_json(
                500,
                {"detail": "تعذر التحقق من طلب المتصفح."},
                origin,
            )

    def do_GET(self) -> None:
        origin: str | None = None
        try:
            origin = self._validate_browser_request()
            path = urlsplit(self.path).path
            _check_bridge_token(self.headers, path)
            if path == "/api/v1/runners/status":
                LOG.info("Runner status requested from %s", self.client_address[0])
                self._send_json(200, _runner_status_payload(), origin)
                return
            if path != "/api/v1/health":
                raise BridgeError("المسار المطلوب غير موجود.", 404)
            LOG.info("Health check received from %s", self.client_address[0])
            surfer_registered = _surfer_com_registered()
            LOG.info("Surfer COM registration checked")
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "CarthagoEye Windows Desktop Bridge",
                    "surfer_com_registered": surfer_registered,
                    "runners": {
                        engine: RUNNER_MODULES[engine].detect()
                        for engine in RUNNER_ENGINES
                    },
                },
                origin,
            )
            LOG.info("Health check response sent")
        except BridgeError as exc:
            self._send_json(exc.status_code, {"detail": str(exc)}, origin)
        except Exception:
            LOG.exception("Unhandled local desktop bridge health check failure")
            self._send_json(
                500,
                {"detail": "تعذر فحص حالة البرامج المحلية."},
                origin,
            )

    def _check_octet_stream(self) -> None:
        if self.headers.get("Transfer-Encoding"):
            raise BridgeError(
                "يجب إرسال GeoTIFF بطول محتوى محدد دون ترميز نقل مجزأ.",
                400,
            )
        if (
            self.headers.get_content_type().casefold()
            != "application/octet-stream"
        ):
            raise BridgeError(
                "نوع المحتوى المطلوب هو application/octet-stream.",
                415,
            )

    def _read_fixed_length_body(self) -> bytes:
        try:
            content_length = int(self.headers.get("Content-Length", ""))
        except ValueError as exc:
            raise BridgeError("ترويسة Content-Length مطلوبة.", 411) from exc
        if content_length < 1:
            raise BridgeError("الملف المرسل فارغ.", 400)
        if content_length > MAX_UPLOAD_BYTES:
            raise BridgeError(
                f"حجم الملف يتجاوز الحد المحلي {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB.",
                413,
            )
        payload = self.rfile.read(content_length)
        if len(payload) != content_length:
            raise BridgeError("لم يكتمل استلام الملف.", 400)
        return payload

    def _read_json_body(self) -> dict[str, Any]:
        payload = self._read_fixed_length_body()
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BridgeError("جسم الطلب يجب أن يكون JSON صالحًا.", 400) from exc
        if not isinstance(data, dict):
            raise BridgeError("جسم الطلب يجب أن يكون كائن JSON.", 400)
        return data

    def do_POST(self) -> None:
        origin: str | None = None
        try:
            origin = self._validate_browser_request()
            path = urlsplit(self.path).path
            _check_bridge_token(self.headers, path)

            runner_target = _parse_runner_post_path(path)
            if runner_target is not None:
                engine, action = runner_target
                if action == "prepare":
                    # Prepare only stages the job: strict awaiting_permission
                    # gate — nothing is ever executed before /execute.
                    self._check_octet_stream()
                    payload = self._read_fixed_length_body()
                    response = _handle_runner_prepare(engine, payload)
                else:
                    body = self._read_json_body()
                    with RUNNER_LOCKS[engine]:
                        response = _handle_runner_execute(engine, body)
                self._send_json(200, response, origin)
                return

            if path != "/api/v1/surfer":
                raise BridgeError("المسار المطلوب غير موجود.", 404)
            self._check_octet_stream()
            analysis_filter = self.headers.get("X-Analysis-Filter", "")
            if analysis_filter not in ALLOWED_FILTERS:
                raise BridgeError("نوع الفلتر غير معتمد.")
            payload = self._read_fixed_length_body()

            with EXPORT_LOCK:
                grid_path = _write_surfer_grid(payload, analysis_filter)
                try:
                    com_result = _call_with_timeout(
                        surfer_runner.run_surfer_hidden,
                        [grid_path],
                        grid_path.with_name(f"{grid_path.stem}-contours.srf"),
                        timeout=surfer_runner.SURFER_COM_TIMEOUT_SECONDS,
                        timeout_detail=(
                            f"Surfer COM automation timed out after "
                            f"{surfer_runner.SURFER_COM_TIMEOUT_SECONDS:.0f} "
                            "seconds; the hidden session hung and was "
                            "abandoned (Visible = False timeout guard)."
                        ),
                    )
                except RunnerError as exc:
                    # Timeout hit: release EXPORT_LOCK and degrade exactly
                    # like a failed hidden COM session ("prepared" reply).
                    com_result = {
                        "attempted": True,
                        "ok": False,
                        "detail": exc.message,
                    }
            if com_result.get("ok"):
                status = "opened"
                message = "تم إنشاء شبكة Surfer ومشروع كانتر مخفي (بدون نافذة) في Surfer."
            else:
                status = "prepared"
                message = (
                    "تم حفظ شبكة Surfer GSAG محليًا؛ لم يشغَّل Surfer تلقائيًا: "
                    + str(com_result.get("detail", ""))
                )

            self._send_json(
                200,
                {
                    "status": status,
                    "message": message,
                    "format": "Surfer GSAG Grid",
                    "output_file": grid_path.name,
                    "surfer_com": com_result,
                },
                origin,
            )
        except BridgeError as exc:
            self._send_json(exc.status_code, {"detail": str(exc)}, origin)
        except RunnerError as exc:
            self._send_json(exc.status_code, {"detail": exc.message}, origin)
        except Exception:
            LOG.exception("Unhandled local desktop bridge request failure")
            self._send_json(
                500,
                {
                    "detail": (
                        "حدث خطأ محلي أثناء تحويل ملف GeoTIFF. "
                        "راجع سجل نافذة start-bridge.bat."
                    )
                },
                origin,
            )

    def log_message(self, format_string: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), format_string % args)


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


def run_server() -> None:
    if os.name != "nt":
        raise SystemExit("CarthagoEye Desktop Bridge runs on Windows only.")

    _load_repo_dotenv()
    allowed_origins = ", ".join(sorted(_allowed_origins()))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Free jobs wedged in 'running' by an earlier bridge crash/restart
    # (hung engine, lost finalize) before the execute-once gate keeps
    # answering 409 for them: they become 'failed' with an explicit reason.
    try:
        startup_reaped = runner_common.reap_stale_running_jobs()
        if startup_reaped:
            LOG.info(
                "Startup reaper auto-failed %d wedged 'running' job(s): %s",
                len(startup_reaped),
                ", ".join(startup_reaped),
            )
    except Exception:  # noqa: BLE001 - cleanup must never block startup
        LOG.exception("Startup stale-job reaper failed")

    reaper = threading.Thread(
        target=_reap_stale_running_jobs_periodically,
        name="stale-job-reaper",
        daemon=True,
    )
    reaper.start()
    LOG.info(
        "Stale-job reaper armed (interval %.0fs, stale after %.0fs, "
        "execute timeout %.0fs)",
        STALE_REAPER_INTERVAL_SECONDS,
        runner_common.STALE_RUNNING_TIMEOUT_SECONDS,
        RUNNER_EXECUTE_TIMEOUT_SECONDS,
    )

    server = ThreadingHTTPServer((HOST, PORT), BridgeRequestHandler)
    server.daemon_threads = True
    LOG.info("Listening only on http://%s:%s", HOST, PORT)
    LOG.info("Allowed local web origins: %s", allowed_origins)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping CarthagoEye Desktop Bridge.")
    finally:
        _STOP_REAPER.set()
        server.server_close()


if __name__ == "__main__":
    run_server()
