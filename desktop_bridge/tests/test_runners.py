from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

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


def _synthetic_multiband_tif_bytes(count: int = 3) -> bytes:
    """Write a synthetic multi-band GeoTIFF whose band 1 matches _write_tif."""
    height = width = 40
    rng = np.random.default_rng(42)
    base = np.linspace(0.0, 5.0, width)[None, :] * np.linspace(0.0, 5.0, height)[:, None]
    with rasterio.io.MemoryFile() as memory_file:
        with memory_file.open(
            driver="GTiff",
            height=height,
            width=width,
            count=count,
            dtype="float32",
            crs="EPSG:32631",
            transform=from_origin(500000.0, 4000000.0, 10.0, 10.0),
            nodata=-9999.0,
        ) as dataset:
            for band in range(1, count + 1):
                values = base + rng.normal(0.0, 0.01, (height, width))
                if band == 1:
                    values[20, 20] = 5000.0  # injected metallic target
                dataset.write(values.astype(np.float32), band)
        return memory_file.read()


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
    def test_snap_graph_xml_node_order_and_parameters(self) -> None:
        xml_text = snap_runner.build_snap_graph_xml(
            Path(r"C:\job\input.tif"),
            Path(r"C:\job\snap-dB.tif"),
        )
        node_ids = ("Read", "Speckle-Filter", "BandMaths", "Write")
        positions = [xml_text.index(f"<id>{node_id}</id>") for node_id in node_ids]
        self.assertEqual(positions, sorted(positions))
        for node_id in node_ids:
            self.assertIn(f"<kernelName>{node_id}</kernelName>", xml_text)
        # Node wiring: each node consumes the previous node's product.
        self.assertIn("<sources><product>READ</product></sources>", xml_text)
        self.assertIn("<sources><product>Read</product></sources>", xml_text)
        self.assertIn(
            "<sources><product>Speckle-Filter</product></sources>", xml_text
        )
        self.assertIn("<sources><product>BandMaths</product></sources>", xml_text)
        # Read / Write use the GeoTIFF format with absolute file paths.
        self.assertIn('key="formatName" value="GeoTIFF"', xml_text)
        self.assertIn('key="file" value="C:\\job\\input.tif"', xml_text)
        self.assertIn('key="file" value="C:\\job\\snap-dB.tif"', xml_text)
        # Speckle-Filter: Lee 5x5 on the single exposed band.
        self.assertIn('key="sourceBands" value="band_1"', xml_text)
        self.assertIn('key="filter" value="Lee"', xml_text)
        self.assertIn('key="filterSizeX" value="5"', xml_text)
        self.assertIn('key="filterSizeY" value="5"', xml_text)
        # BandMaths: dB conversion replacing LinearToFromdB (Java
        # GPT.java:42 failure on generic GeoTIFFs without SAR metadata).
        self.assertIn(
            'key="targetBands" value="name=band_db,type=float32,'
            'expression=10 * log10(max(band_1, 1e-6))"',
            xml_text,
        )
        self.assertNotIn("LinearToFromdB", xml_text)
        self.assertNotIn("Band0", xml_text)
        # The graph must be valid XML.
        ElementTree.fromstring(xml_text)

    def test_snap_gpt_command_points_at_graph_file(self) -> None:
        command = snap_runner.build_gpt_command(
            Path(r"C:\snap\bin\gpt.exe"),
            Path(r"C:\job\snap_graph.xml"),
        )
        self.assertEqual(command[0], r"C:\snap\bin\gpt.exe")
        # SNAP 14 usage is "gpt <op>|<graph-file> [options]": the graph
        # file is the sole argument (this gpt build rejects -nosnapshot).
        self.assertEqual(command[-1], r"C:\job\snap_graph.xml")
        self.assertEqual(len(command), 2)
        self.assertNotIn("-nosnapshot", command)

    def test_qgis_tpi_command_is_silent_argv(self) -> None:
        command = qgis_runner.build_tpi_command(
            Path(r"C:\QGIS 3.44\bin\qgis_process.exe"),
            Path(r"C:\job\input.tif"),
            Path(r"C:\job\anomaly.tif"),
        )
        self.assertIn("run", command)
        # Exact algorithm id verified on the host with `qgis_process help
        # gdal:tpitopographicpositionindex` (QGIS 3.44 LTR).
        self.assertIn("gdal:tpitopographicpositionindex", command)
        # qgis_process requires a standalone "--" separator immediately
        # after the algorithm name, followed by KEY=value parameter pairs;
        # --KEY value flag pairs are rejected (Invalid parameter value INPUT).
        self.assertIn("--", command)
        separator = command.index("--")
        self.assertEqual(
            command[separator - 1], "gdal:tpitopographicpositionindex"
        )
        self.assertTrue(command[separator + 1].startswith("INPUT="))
        self.assertTrue(command[separator + 2].startswith("BAND="))
        self.assertTrue(command[separator + 3].startswith("OUTPUT="))
        self.assertNotIn("--INPUT", command)
        self.assertNotIn("--OUTPUT", command)

    def test_run_silent_uses_create_no_window_on_windows(self) -> None:
        # run_silent launches via Popen (so the child can be registered and
        # force-killed through the process registry on timeout/failure).
        with mock.patch.object(runner_common.subprocess, "Popen") as popen_mock:
            popen_mock.return_value = mock.Mock(
                pid=4242,
                returncode=0,
                communicate=mock.Mock(return_value=("", "")),
            )
            runner_common.run_silent([sys.executable, "-c", "pass"])
        kwargs = popen_mock.call_args.kwargs
        if os.name == "nt":
            self.assertEqual(
                kwargs["creationflags"], runner_common.CREATE_NO_WINDOW
            )
        self.assertFalse(kwargs["shell"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)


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

        def fake_run_silent(command, *, cwd=None, timeout=3600.0, job_id=None):
            # The silent gpt.exe child must be tracked under the job id so
            # the bridge timeout guard can force-kill its process tree.
            self.assertEqual(job_id, str(job["job_id"]))
            # gpt.exe is invoked as: gpt.exe <snap_graph.xml>
            graph_path = Path(command[-1])
            self.assertEqual(graph_path, job_dir / snap_runner.GRAPH_FILENAME)
            self.assertTrue(graph_path.is_file(), "snap_graph.xml was not written")
            # The Write node's file parameter carries the dB output path.
            write_output = re.findall(
                r'key="file" value="([^"]+)"',
                graph_path.read_text(encoding="utf-8"),
            )[-1]
            _write_tif(Path(write_output))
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
        self.assertTrue((job_dir / snap_runner.GRAPH_FILENAME).is_file())
        self.assertEqual(result["stages"], ["SNAP dB", "Residual", "Metallic Spike"])
        self.assertGreaterEqual(result["metallic_spike_count"], 1)
        report = self._load_report(job["job_id"])
        self.assertEqual(report["engine"], "snap")
        self.assertEqual(
            report["snap"]["operator_chain"],
            ["Read", "Speckle-Filter", "BandMaths", "Write"],
        )
        self.assertEqual(report["snap"]["graph_file"], snap_runner.GRAPH_FILENAME)

    def test_snap_runner_failure_surfaces_real_error_not_stack_trace(self) -> None:
        """A failed gpt.exe run must report the SNAP error, never the trace."""
        job = self._prepare("snap")
        noisy_stdout = (
            "INFO: org.esa.snap.core.gpf.OperatorSpi - Initiating graph\n"
            "Error: Operator 'Speckle-Filter' failed for source Product\n"
            "org.esa.snap.core.gpf.OperatorException: filter size out of range\n"
            "Caused by: java.lang.NullPointerException: node parameter missing\n"
            "PT.main(GPT.java:42)\n"
            "\tat java.base/jdk.internal.reflect.DirectMethodHandleAccessor.invoke(DirectMethodHandleAccessor.java:103)\n"
            "\tat java.base/java.lang.reflect.Method.invoke(Method.java:580)\n"
            "\tat org.esa.snap.runtime.Launcher.main(Launcher.java:31)\n"
            "\tat com.install4j.runtime.launcher.WinLauncher.main(WinLauncher.java:25)"
        )

        def failing_run_silent(command, *, cwd=None, timeout=3600.0, job_id=None):
            return subprocess.CompletedProcess(
                command, 1, stdout=noisy_stdout, stderr=""
            )

        with (
            mock.patch.object(
                snap_runner, "_find_gpt", return_value=Path(r"C:\snap\bin\gpt.exe")
            ),
            mock.patch.object(
                snap_runner, "run_silent", side_effect=failing_run_silent
            ),
        ):
            with self.assertRaises(runner_common.RunnerError) as ctx:
                snap_runner.execute(job)
        message = ctx.exception.message
        self.assertIn("exit code 1", message)
        # The real SNAP error lines are surfaced...
        self.assertIn("Error: Operator 'Speckle-Filter'", message)
        self.assertIn("OperatorException: filter size out of range", message)
        self.assertIn("Caused by: java.lang.NullPointerException", message)
        # ...and the bottom Java stack trace is never included.
        self.assertNotIn("at java.base/", message)
        self.assertNotIn("install4j", message)
        self.assertNotIn("at org.esa", message)

    def test_extract_snap_errors_keeps_markers_and_drops_frames(self) -> None:
        errors = snap_runner.extract_snap_errors(
            None,
            "\tat java.base/jdk.internal.reflect.X.invoke(X.java:103)\n"
            "\tat com.install4j.runtime.launcher.WinLauncher.main(WinLauncher.java:25)",
            "Error: gpt graph failed\nCaused by: java.io.IOException: boom\n",
        )
        self.assertIn("Error: gpt graph failed", errors)
        self.assertIn("Caused by: java.io.IOException: boom", errors)
        self.assertNotIn("at java.base/", errors)
        self.assertNotIn("install4j", errors)

    def test_extract_snap_errors_keeps_header_before_java_base_frames(self) -> None:
        # The exception header line right before the first "at java.base/"
        # frame (the only thing a raw tail truncation used to surface).
        errors = snap_runner.extract_snap_errors(
            "PT.main(GPT.java:42)\n"
            "\tat java.base/jdk.internal.reflect.DirectMethodHandleAccessor.invoke(DirectMethodHandleAccessor.java:103)\n"
            "\tat com.exe4j.runtime.LauncherEngine.launch(LauncherEngine.java:84)"
        )
        self.assertIn("PT.main(GPT.java:42)", errors)
        self.assertNotIn("at java.base/", errors)
        self.assertNotIn("exe4j", errors)

    def test_snap_runner_without_gpt_raises_503(self) -> None:
        job = self._prepare("snap")
        with mock.patch.object(snap_runner, "_find_gpt", return_value=None):
            with self.assertRaises(runner_common.RunnerError) as ctx:
                snap_runner.execute(job)
        self.assertEqual(ctx.exception.status_code, 503)

    def test_qgis_runner_runs_tpi_and_isolates_spikes(self) -> None:
        job = self._prepare("qgis")
        job_dir = runner_common.job_directory(job["job_id"])
        captured: list[list[str]] = []

        def fake_run_silent(command, *, cwd=None, timeout=3600.0, job_id=None):
            # The silent qgis_process child must be tracked under the job id
            # so the bridge timeout guard can force-kill its process tree.
            self.assertEqual(job_id, str(job["job_id"]))
            captured.append(list(command))
            output_arg = next(part for part in command if part.startswith("OUTPUT="))
            output_path = Path(output_arg[len("OUTPUT="):])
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
        self.assertIn("gdal:tpitopographicpositionindex", captured[0])
        self.assertIn("--", captured[0])
        self.assertLess(
            captured[0].index("gdal:tpitopographicpositionindex"),
            captured[0].index("--"),
        )
        self.assertTrue((job_dir / "subsurface-local-anomaly.tif").is_file())
        self.assertTrue((job_dir / "metallic-spikes.tif").is_file())
        self.assertGreaterEqual(result["metallic_spike_count"], 1)
        report = self._load_report(job["job_id"])
        self.assertEqual(report["engine"], "qgis")
        self.assertEqual(
            report["qgis"]["algorithm"], "gdal:tpitopographicpositionindex"
        )


class SingleBandInputTests(unittest.TestCase):
    """Multi-band GeoTIFFs are auto-normalised to band 1, never rejected."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"RUNNER_WORKSPACES_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)

    def test_single_band_input_passes_through_untouched(self) -> None:
        job = runner_common.create_job("surfer", _synthetic_tif_bytes(), "")
        source = runner_common.input_path(job)
        job_dir = runner_common.job_directory(job["job_id"])
        self.assertIs(
            runner_common.ensure_single_band_input(source, job_dir), source
        )

    def test_multiband_input_extracts_band_one_into_job_dir(self) -> None:
        job = runner_common.create_job(
            "surfer", _synthetic_multiband_tif_bytes(3), ""
        )
        source = runner_common.input_path(job)
        job_dir = runner_common.job_directory(job["job_id"])
        prepared = runner_common.ensure_single_band_input(source, job_dir)
        self.assertEqual(prepared, job_dir / "input-band1.tif")
        with (
            rasterio.open(prepared) as extracted,
            rasterio.open(source) as original,
        ):
            self.assertEqual(extracted.count, 1)
            self.assertEqual(extracted.crs, original.crs)
            self.assertEqual(extracted.transform, original.transform)
            np.testing.assert_array_equal(extracted.read(1), original.read(1))

    def test_surfer_runner_accepts_multiband_input(self) -> None:
        job = runner_common.create_job(
            "surfer", _synthetic_multiband_tif_bytes(3), "sar_vv_vh_ratio"
        )
        job_dir = runner_common.job_directory(job["job_id"])
        with mock.patch.object(
            surfer_runner,
            "run_surfer_hidden",
            return_value={"attempted": False, "ok": False, "detail": "test host"},
        ):
            result = surfer_runner.execute(job)
        self.assertEqual(
            result["stages"],
            ["Sanitized", "Residual", "1VD", "Tilt", "Metallic Spike"],
        )
        self.assertTrue((job_dir / "input-band1.tif").is_file())
        self.assertGreaterEqual(result["metallic_spike_count"], 1)

    def test_snap_runner_feeds_single_band_file_to_gpt(self) -> None:
        job = runner_common.create_job(
            "snap", _synthetic_multiband_tif_bytes(3), "sar_vv_vh_ratio"
        )
        job_dir = runner_common.job_directory(job["job_id"])
        fed_inputs: list[Path] = []

        def fake_run_silent(command, *, cwd=None, timeout=3600.0, job_id=None):
            # The graph file holds both the Read input and the Write output.
            graph_text = Path(command[-1]).read_text(encoding="utf-8")
            file_values = re.findall(r'key="file" value="([^"]+)"', graph_text)
            self.assertEqual(len(file_values), 2)
            fed_inputs.append(Path(file_values[0]))
            _write_tif(Path(file_values[1]))
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            mock.patch.object(
                snap_runner, "_find_gpt", return_value=Path(r"C:\snap\bin\gpt.exe")
            ),
            mock.patch.object(snap_runner, "run_silent", side_effect=fake_run_silent),
        ):
            result = snap_runner.execute(job)
        self.assertEqual(fed_inputs, [job_dir / "input-band1.tif"])
        with rasterio.open(fed_inputs[0]) as dataset:
            self.assertEqual(dataset.count, 1)
        self.assertEqual(result["stages"], ["SNAP dB", "Residual", "Metallic Spike"])
        self.assertIn(snap_runner.GRAPH_FILENAME, result["outputs"])

    def test_qgis_runner_feeds_single_band_file_to_qgis_process(self) -> None:
        job = runner_common.create_job(
            "qgis", _synthetic_multiband_tif_bytes(3), "sar_vv_vh_ratio"
        )
        job_dir = runner_common.job_directory(job["job_id"])
        fed_inputs: list[Path] = []

        def fake_run_silent(command, *, cwd=None, timeout=3600.0, job_id=None):
            input_arg = next(part for part in command if part.startswith("INPUT="))
            fed_inputs.append(Path(input_arg[len("INPUT="):]))
            output_arg = next(part for part in command if part.startswith("OUTPUT="))
            output_path = Path(output_arg[len("OUTPUT="):])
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
        self.assertEqual(fed_inputs, [job_dir / "input-band1.tif"])
        with rasterio.open(fed_inputs[0]) as dataset:
            self.assertEqual(dataset.count, 1)
        self.assertGreaterEqual(result["metallic_spike_count"], 1)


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


class ChildProcessKillTests(unittest.TestCase):
    """runner_common process registry + bridge kill-on-failure guarantees."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"RUNNER_WORKSPACES_DIR": self._tmp.name}, clear=False
        )
        self._env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._env.stop)
        # Isolate the live-process registry from any leftovers of other tests.
        with runner_common._LIVE_PROCESSES_LOCK:
            runner_common._LIVE_PROCESSES.clear()

    def test_kill_job_processes_terminates_real_silent_child(self) -> None:
        """A real hung child is registered, force-killed and untracked."""
        job_id = "a" * 32
        # A child that never exits on its own: simulates a wedged engine.
        hang_script = "import time; time.sleep(300)"
        result_box: list[BaseException | None] = []
        done = threading.Event()

        def _runner_thread() -> None:
            try:
                runner_common.run_silent(
                    [sys.executable, "-c", hang_script],
                    timeout=290.0,
                    job_id=job_id,
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                result_box.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=_runner_thread, daemon=True)
        thread.start()

        # Wait until the child is registered under the job id.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with runner_common._LIVE_PROCESSES_LOCK:
                tracked = list(runner_common._LIVE_PROCESSES.get(job_id, ()))
            if tracked:
                break
            time.sleep(0.05)
        self.assertTrue(tracked, "run_silent did not register the child process")
        process = tracked[0]

        killed = runner_common.kill_job_processes(job_id)
        self.assertEqual(killed, 1)

        # The process is dead and no longer tracked.
        thread.join(timeout=20.0)
        self.assertFalse(done.is_set() and process.poll() is None)
        self.assertIsNotNone(process.poll(), "child process survived the kill")
        with runner_common._LIVE_PROCESSES_LOCK:
            self.assertNotIn(job_id, runner_common._LIVE_PROCESSES)
        # A second kill is a harmless no-op.
        self.assertEqual(runner_common.kill_job_processes(job_id), 0)

    def test_execute_failure_kills_tracked_child_processes(self) -> None:
        prepared = runner_common.create_job(
            "snap", _synthetic_tif_bytes(), "sar_vv_vh_ratio"
        )
        job_id = prepared["job_id"]
        job_dir = runner_common.job_directory(job_id)

        spawned: list[subprocess.Popen] = []

        def failing_execute(job):
            # Spawn a real hung child and register it like run_silent does,
            # then fail the job like a wedged engine would.
            kwargs: dict = {}
            if os.name == "nt":
                kwargs["creationflags"] = runner_common.CREATE_NO_WINDOW
            else:
                kwargs["start_new_session"] = True
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **kwargs,
            )
            spawned.append(process)
            runner_common.register_job_process(job_id, process)
            raise runner_common.RunnerError("simulated silent engine failure", 500)

        fake_module = mock.Mock()
        fake_module.execute.side_effect = failing_execute
        with mock.patch.dict(
            bridge_server.RUNNER_MODULES, {"snap": fake_module}, clear=False
        ):
            with self.assertRaises(runner_common.RunnerError):
                bridge_server._handle_runner_execute(
                    "snap", {"job_id": job_id}
                )

        # The job is finalized failed and the hung child was force-killed.
        finalized = runner_common.read_job(job_id)
        self.assertEqual(finalized["status"], runner_common.STATUS_FAILED)
        self.assertTrue(spawned, "the fake execute did not spawn a child")
        self.assertIsNotNone(
            spawned[0].poll(), "child process survived the failure kill"
        )
        with runner_common._LIVE_PROCESSES_LOCK:
            self.assertNotIn(job_id, runner_common._LIVE_PROCESSES)
        self.assertTrue((job_dir / "job.json").is_file())

    def test_execute_timeout_kills_tracked_child_processes(self) -> None:
        prepared = runner_common.create_job(
            "qgis", _synthetic_tif_bytes(), "sar_vv_vh_ratio"
        )
        job_id = prepared["job_id"]
        started = threading.Event()

        def wedged_execute(job):
            started.set()
            time.sleep(60)  # never finishes inside the test timeout
            return {"engine": "qgis"}

        fake_module = mock.Mock()
        fake_module.execute.side_effect = wedged_execute
        with (
            mock.patch.dict(
                bridge_server.RUNNER_MODULES, {"qgis": fake_module}, clear=False
            ),
            mock.patch.object(
                bridge_server, "RUNNER_EXECUTE_TIMEOUT_SECONDS", 1.0
            ),
        ):
            with self.assertRaises(runner_common.RunnerError) as ctx:
                bridge_server._handle_runner_execute(
                    "qgis", {"job_id": job_id}
                )
        self.assertEqual(ctx.exception.status_code, 504)
        self.assertIn("timeout", ctx.exception.message.lower())
        started.set()  # let the abandoned worker notice nothing is pending
        finalized = runner_common.read_job(job_id)
        self.assertEqual(finalized["status"], runner_common.STATUS_FAILED)

    def test_kill_helper_never_masks_original_error(self) -> None:
        with mock.patch.object(
            runner_common,
            "kill_job_processes",
            side_effect=RuntimeError("registry exploded"),
        ):
            # Must swallow the cleanup failure instead of raising.
            bridge_server._kill_job_child_processes("surfer", "b" * 32)


if __name__ == "__main__":
    unittest.main()