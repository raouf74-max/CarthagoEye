from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api.routes import runners as runners_module  # noqa: E402
from app.runners.bridge_client import DesktopBridgeError  # noqa: E402
from app.runners.jobs import (  # noqa: E402
    STATUS_AWAITING_PERMISSION,
    RunnerJobStore,
)

TIFF_PAYLOAD = b"II*\x00" + b"\x00" * 256


class FakeBridgeClient:
    def __init__(self, execute_error: Exception | None = None):
        self.execute_error = execute_error
        self.calls: list[tuple[str, str, str]] = []

    def get_status(self) -> dict:
        self.calls.append(("status", "", ""))
        return {
            "status": "ok",
            "engines": {
                "surfer": {"engine": "surfer", "installed": True},
                "snap": {"engine": "snap", "installed": False},
                "qgis": {"engine": "qgis", "installed": True},
            },
        }

    def execute(self, engine: str, job_id: str) -> dict:
        self.calls.append(("execute", engine, job_id))
        if self.execute_error is not None:
            raise self.execute_error
        return {
            "status": "completed",
            "engine": engine,
            "job_id": job_id,
            "stages": ["Sanitized", "Residual", "1VD", "Tilt", "Metallic Spike"],
            "reports": {"report_json": "report.json", "report_html": "report.html"},
        }


class RunnersRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = RunnerJobStore(Path(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)

    def _client(self, fake: FakeBridgeClient) -> TestClient:
        app = FastAPI()
        app.include_router(runners_module.router)
        return TestClient(app, raise_server_exceptions=False)

    def _patches(self, fake: FakeBridgeClient):
        return (
            mock.patch.object(runners_module, "_bridge_client", return_value=fake),
            mock.patch.object(runners_module, "_job_store", self.store),
        )

    def _prepare(self, client: TestClient, engine: str = "surfer") -> dict:
        response = client.post(
            f"/api/runners/{engine}/prepare",
            content=TIFF_PAYLOAD,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], STATUS_AWAITING_PERMISSION)
        return body

    def test_prepare_creates_awaiting_permission_job_without_running(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            body = self._prepare(client, "snap")
        self.assertEqual(body["engine"], "snap")
        self.assertEqual(fake.calls, [])  # prepare never touches the bridge
        job_dir = self.store.workspaces_dir / body["job_id"]
        self.assertTrue((job_dir / "job.json").is_file())
        self.assertTrue((job_dir / "input.tif").is_file())

    def test_execute_before_prepare_is_rejected(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            response = client.post(
                "/api/runners/surfer/execute", json={"job_id": "0" * 32}
            )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(fake.calls, [])

    def test_full_gate_flow_prepare_then_execute_once(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            body = self._prepare(client, "qgis")
            job_id = body["job_id"]
            first = client.post("/api/runners/qgis/execute", json={"job_id": job_id})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["status"], "completed")
            self.assertEqual(fake.calls[-1], ("execute", "qgis", job_id))
            second = client.post("/api/runners/qgis/execute", json={"job_id": job_id})
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            len([call for call in fake.calls if call[0] == "execute"]), 1
        )

    def test_execute_with_wrong_engine_is_rejected(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            body = self._prepare(client, "surfer")
            response = client.post(
                "/api/runners/snap/execute", json={"job_id": body["job_id"]}
            )
        self.assertEqual(response.status_code, 409)

    def test_unknown_engine_is_rejected(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            response = client.post(
                "/api/runners/unknown/prepare", content=TIFF_PAYLOAD
            )
        self.assertEqual(response.status_code, 422)

    def test_non_geotiff_payload_is_rejected(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            response = client.post(
                "/api/runners/surfer/prepare",
                content=b"not-a-tiff-at-all",
                headers={"Content-Type": "application/octet-stream"},
            )
        self.assertEqual(response.status_code, 415)

    def test_status_proxies_bridge_detection(self) -> None:
        fake = FakeBridgeClient()
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            response = client.get("/api/runners/status")
        self.assertEqual(response.status_code, 200)
        engines = response.json()["engines"]
        self.assertEqual(set(engines), {"surfer", "snap", "qgis"})

    def test_bridge_unreachable_keeps_awaiting_permission_for_retry(self) -> None:
        fake = FakeBridgeClient(
            execute_error=DesktopBridgeError(
                "bridge down", 502, connection_failed=True
            )
        )
        client = self._client(fake)
        bridge_patch, store_patch = self._patches(fake)
        with bridge_patch, store_patch:
            body = self._prepare(client, "surfer")
            job_id = body["job_id"]
            response = client.post(
                "/api/runners/surfer/execute", json={"job_id": job_id}
            )
            self.assertEqual(response.status_code, 502)
            job = self.store.get_job(job_id)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], STATUS_AWAITING_PERMISSION)
        # The job can still be executed once the bridge is back.
        retry = FakeBridgeClient()
        client2 = self._client(retry)
        bridge_patch2, store_patch2 = self._patches(retry)
        with bridge_patch2, store_patch2:
            again = client2.post(
                "/api/runners/surfer/execute", json={"job_id": job_id}
            )
        self.assertEqual(again.status_code, 200)


if __name__ == "__main__":
    unittest.main()
