from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import rasterio
from rasterio.transform import from_origin

import bridge_server
import qgis_runner
import runner_common
import snap_runner
import surfer_runner


def _synthetic_tif_bytes(spike: bool = True) -> bytes:
    height = width = 40
    rng = np.random.default_rng(42)
    base = np.linspace(0.0, 5.0, width)[None, :] * np.linspace(0.0, 5.0, height)[:, None]
    values = base + rng.normal(0.0, 0.01, (height, width))
    if spike:
        values[20, 20] = 5000.0
    with rasterio.io.MemoryFile() as memory_file:
        with memory_file.open(
            driver="GTiff",
            height=height,
            width=width,
            count=1,
            dtype="float32",
            crs="EPSG:32631",
            transform=from_origin(500000.0, 4000000.0, 10.0, 10.0),
            nodata=-9999.0,
        ) as dataset:
            dataset.write(values.astype(np.float32), 1)
        return memory_file.read()


def _write_tif(path: Path) -> None:
    """Write the synthetic single-band GeoTIFF used as tool output."""
    height = width = 40
    rng = np.random.default_rng(42)
    base = np.linspace(0.0, 5.0, width)[None, :] * np.linspace(0.0, 5.0, height)[:, None]
    values = base + rng.normal(0.0, 0.01, (height, width))
    values[20, 20] = 5000.0  # injected high-conductivity metallic target
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="float32",
        crs="EPSG:32631",
        transform=from_origin(500000.0, 4000000.0, 10.0, 10.0),
        nodata=-9999.0,
    ) as dataset:
        dataset.write(values.astype(np.float32), 1)


class RunnerWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"RUNNER_WORKSPACES_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)

    def test_workspaces_root_follows_env_override(self) -> None:
        self.assertEqual(
            runner_common.workspaces_root(), Path(self._tmp.name)
        )

    def test_awaiting_permission_gate_allows_exactly_one_claim(self) -> None:
        job = runner_common.create_job("surfer", _synthetic_tif_bytes(), "")
        self.assertEqual(job["status"], runner_common.STATUS_AWAITING_PERMISSION)
        job_dir = runner_common.job_directory(job["job_id"])
        self.assertTrue((job_dir / "job.json").is_file())
        self.assertTrue((job_dir / "input.tif").is_file())

        claimed = runner_common.claim_job(job["job_id"], "surfer")
        self.assertEqual(claimed["status"], runner_common.STATUS_RUNNING)

        with self.assertRaises(runner_common.RunnerError) as ctx:
            runner_common.claim_job(job["job_id"], "surfer")
        self.assertEqual(ctx.exception.status_code, 409)

        with self.assertRaises(runner_common.RunnerError) as ctx:
            runner_common.claim_job("f" * 32, "surfer")
        self.assertEqual(ctx.exception.status_code, 404)

        with self.assertRaises(runner_common.RunnerError) as ctx:
            runner_common.claim_job(job["job_id"], "snap")
        self.assertEqual(ctx.exception.status_code, 409)

        runner_common.finalize_job(job["job_id"], runner_common.STATUS_COMPLETED)
        finalized = runner_common.read_job(job["job_id"])
        self.assertEqual(finalized["status"], runner_common.STATUS_COMPLETED)

    def test_invalid_job_id_is_rejected(self) -> None:
        with self.assertRaises(runner_common.RunnerError):
            runner_common.job_directory("../escape")

    def test_create_job_rejects_unknown_engine(self) -> None:
        with self.assertRaises(runner_common.RunnerError):
            runner_common.create_job("unknown", b"", "")


class CommandBuilderTests(unittest.TestCase):
    def test_snap_operator_chain_order(self) -> None:
        command = snap_runner.build_gpt_command(
            Path(r"C:\snap\bin\gpt.exe"),
            Path(r"C:\job\input.tif"),
            Path(r"C:\job\snap-dB.tif"),
        )
        self.assertEqual(command[0], r"C:\snap\bin\gpt.exe")
        self.assertIn("-nosnapshot", command)
        self.assertTrue(command[2].startswith("Read("))
        self.assertTrue(command[3].startswith("Speckle-Filter("))
        self.assertTrue(command[4].startswith("LinearToFromdB("))
        self.assertTrue(command[5].startswith("Write("))

    def test_qgis_highpass_command_is_silent_argv(self) -> None:
        command = qgis_runner.build_highpass_command(
            Path(r"C:\QGIS 3.44\bin\qgis_process.exe"),
            Path(r"C:\job\input.tif"),
            Path(r"C:\job\anomaly.tif"),
        )
        self.assertIn("run", command)
        self.assertIn("native:highpass", command)
        self.assertIn("--INPUT", command)
        self.assertIn("--OUTPUT", command)

    def test_run_silent_uses_create_no_window_on_windows(self) -> None:
        with mock.patch.object(runner_common.subprocess, "run") as run_mock:
            run_mock.return_value = subprocess.CompletedProcess([], 0)
            runner_common.run_silent([sys.executable, "-c", "pass"])
        kwargs = run_mock.call_args.kwargs
        if os.name == "nt":
            self.assertEqual(
                kwargs["creationflags"], runner_common.CREATE_NO_WINDOW
            )
        self.assertFalse(kwargs["shell"])


class DetectionTests(unittest.TestCase):
    def test_snap_detection_uses_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            exe_path = Path(tmp_dir) / "gpt.exe"
            exe_path.write_bytes(b"")
            with (
                mock.patch.dict(
                    os.environ, {"SNAP_GPT_EXE": f'"{exe_path}"'}, clear=False
                ),
                mock.patch.object(snap_runner.os, "name", "nt"),
            ):
                found = snap_runner._find_gpt()
        self.assertEqual(found, exe_path.resolve())

    def test_qgis_detection_uses_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            exe_path = Path(tmp_dir) / "qgis_process.exe"
            exe_path.write_bytes(b"")
            with (
                mock.patch.dict(
                    os.environ, {"QGIS_PROCESS_EXE": f'"{exe_path}"'}, clear=False
                ),
                mock.patch.object(qgis_runner.os, "name", "nt"),
            ):
                found = qgis_runner._find_qgis_process()
        self.assertEqual(found, exe_path.resolve())

    def test_bridge_server_has_no_geoscience_references(self) -> None:
        source = Path(bridge_server.__file__).read_text(encoding="utf-8").lower()
        self.assertNotIn("geoscience", source)
        self.assertNotIn("geoh5", source)
        self.assertFalse(hasattr(bridge_server, "_find_geoscience_analyst"))

    def test_parse_runner_post_path(self) -> None:
        self.assertEqual(
            bridge_server._parse_runner_post_path("/api/v1/runners/snap/prepare"),
            ("snap", "prepare"),
        )
        self.assertEqual(
            bridge_server._parse_runner_post_path("/api/v1/runners/qgis/execute"),
            ("qgis", "execute"),
        )
        self.assertIsNone(
            bridge_server._parse_runner_post_path("/api/v1/runners/unknown/execute")
        )
        # Legacy single-app export endpoints no longer exist on the bridge.
        self.assertIsNone(bridge_server._parse_runner_post_path("/api/v1/geoh5"))


class EngineExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"RUNNER_WORKSPACES_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)

    def _prepare(self, engine: str) -> dict:
        return runner_common.create_job(engine, _synthetic_tif_bytes(), "sar_vv_vh_ratio")

    def _load_report(self, job_id: str) -> dict:
        report_path = runner_common.job_directory(job_id) / "report.json"
        self.assertTrue(report_path.is_file(), "report.json was not generated")
        return json.loads(report_path.read_text(encoding="utf-8"))

    def test_surfer_runner_produces_five_stages_and_report(self) -> None:
        job = self._prepare("surfer")
        with mock.patch.object(
            surfer_runner,
            "run_surfer_hidden",
            return_value={"attempted": False, "ok": False, "detail": "test host"},
        ):
            result = surfer_runner.execute(job)
        job_dir = runner_common.job_directory(job["job_id"])
        self.assertEqual(
            result["stages"],
            ["Sanitized", "Residual", "1VD", "Tilt", "Metallic Spike"],
        )
        for stage in result["stages"]:
            self.assertTrue(
                (job_dir / f"stage-{stage.lower().replace(' ', '-')}.grd").is_file()
            )
        self.assertTrue((job_dir / "report.html").is_file())
        self.assertGreaterEqual(result["metallic_spike_count"], 1)
        report = self._load_report(job["job_id"])
        self.assertEqual(report["engine"], "surfer")
        self.assertEqual(len(report["stages"]), 5)
        html_text = (job_dir / "report.html").read_text(encoding="utf-8")
        self.assertIn("Metallic Spike", html_text)

    def test_snap_runner_runs_silent_chain_and_isolates_spikes(self) -> None:
        job = self._prepare("snap")
        job_dir = runner_common.job_directory(job["job_id"])

        def fake_run_silent(command, *, cwd=None, timeout=3600.0):
            output_match = re.findall(r'file="([^"]+)"', command[-1])
            self.assertTrue(output_match)
            _write_tif(Path(output_match[0]))
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            mock.patch.object(
                snap_runner, "_find_gpt", return_value=Path(r"C:\snap\bin\gpt.exe")
            ),
            mock.patch.object(snap_runner, "run_silent", side_effect=fake_run_silent),
        ):
            result = snap_runner.execute(job)
        self.assertTrue((job_dir / "snap-dB.tif").is_file())
        self.assertTrue((job_dir / "metallic-spikes.tif").is_file())
        self.assertEqual(result["stages"], ["SNAP dB", "Residual", "Metallic Spike"])
        self.assertGreaterEqual(result["metallic_spike_count"], 1)
        report = self._load_report(job["job_id"])
        self.assertEqual(report["engine"], "snap")
        self.assertEqual(
            report["snap"]["operator_chain"],
            ["Read", "Speckle-Filter", "LinearToFromdB", "Write"],
        )

    def test_snap_runner_without_gpt_raises_503(self) -> None:
        job = self._prepare("snap")
        with mock.patch.object(snap_runner, "_find_gpt", return_value=None):
            with self.assertRaises(runner_common.RunnerError) as ctx:
                snap_runner.execute(job)
        self.assertEqual(ctx.exception.status_code, 503)

    def test_qgis_runner_runs_highpass_and_isolates_spikes(self) -> None:
        job = self._prepare("qgis")
        job_dir = runner_common.job_directory(job["job_id"])
        captured: list[list[str]] = []

        def fake_run_silent(command, *, cwd=None, timeout=3600.0):
            captured.append(list(command))
            output_path = Path(command[command.index("--OUTPUT") + 1])
            _write_tif(output_path)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            mock.patch.object(
                qgis_runner,
                "_find_qgis_process",
                return_value=Path(r"C:\QGIS 3.44\bin\qgis_process.exe"),
            ),
            mock.patch.object(qgis_runner, "run_silent", side_effect=fake_run_silent),
        ):
            result = qgis_runner.execute(job)
        self.assertEqual(len(captured), 1)
        self.assertIn("native:highpass", captured[0])
        self.assertTrue((job_dir / "subsurface-local-anomaly.tif").is_file())
        self.assertTrue((job_dir / "metallic-spikes.tif").is_file())
        self.assertGreaterEqual(result["metallic_spike_count"], 1)
        report = self._load_report(job["job_id"])
        self.assertEqual(report["engine"], "qgis")
        self.assertEqual(report["qgis"]["algorithm"], "native:highpass")


class BridgeHandlerGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"RUNNER_WORKSPACES_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)

    def test_prepare_then_execute_once_through_bridge_handlers(self) -> None:
        fake_module = mock.Mock()
        fake_module.execute.return_value = {"engine": "surfer", "outputs": []}
        prepared = bridge_server._handle_runner_prepare(
            "surfer", _synthetic_tif_bytes()
        )
        self.assertEqual(
            prepared["status"], runner_common.STATUS_AWAITING_PERMISSION
        )
        with mock.patch.dict(
            bridge_server.RUNNER_MODULES, {"surfer": fake_module}, clear=False
        ):
            first = bridge_server._handle_runner_execute(
                "surfer", {"job_id": prepared["job_id"]}
            )
            self.assertEqual(first["status"], "completed")
            with self.assertRaises(runner_common.RunnerError) as ctx:
                bridge_server._handle_runner_execute(
                    "surfer", {"job_id": prepared["job_id"]}
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(fake_module.execute.call_count, 1)

    def test_runner_status_payload_lists_all_engines(self) -> None:
        with (
            mock.patch.object(
                surfer_runner,
                "detect",
                return_value={"engine": "surfer", "installed": False, "detail": ""},
            ),
            mock.patch.object(
                snap_runner,
                "detect",
                return_value={"engine": "snap", "installed": False, "detail": ""},
            ),
            mock.patch.object(
                qgis_runner,
                "detect",
                return_value={"engine": "qgis", "installed": False, "detail": ""},
            ),
        ):
            payload = bridge_server._runner_status_payload()
        self.assertEqual(set(payload["engines"]), {"surfer", "snap", "qgis"})


if __name__ == "__main__":
    unittest.main()