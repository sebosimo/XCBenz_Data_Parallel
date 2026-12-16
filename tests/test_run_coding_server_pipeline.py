import argparse
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_coding_server_pipeline as runner  # noqa: E402
from generate_web_exports import expected_profile_chunks


def _split_jobs(run_tag: str):
    args = argparse.Namespace(
        job_layout="split",
        ch1_chunk_size=0,
        ch2_chunk_size=0,
        combined_job_order="model",
    )
    return runner.build_jobs(
        args=args,
        base={},
        run_dir=Path("test-run"),
        py=["python"],
        latest_ch1=run_tag,
        latest_ch2="20260716_1200",
    )


class RunCodingServerPipelineTests(unittest.TestCase):
    def test_earthkit_initialization_is_isolated_without_overriding_user_settings(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)):
            first = runner.job_env({}, Path(tmp), "first")
            second = runner.job_env({}, Path(tmp), "second")
            key = "EARTHKIT_DATA_CONFIG_FILE"
            self.assertNotEqual(first[key], second[key])
            self.assertEqual(runner.job_env({key: "custom"}, Path(tmp), "first")[key], "custom")

    def test_export_chunk_expectations_match_cli_fetch_plan(self):
        for layout in ("combined", "split"):
            with self.subTest(layout=layout), mock.patch.dict(runner.os.environ, {
                "XCBENZ_CH1_CHUNK_SIZE": "31", "XCBENZ_CH2_CHUNK_SIZE": "31",
            }):
                args = runner.build_parser().parse_args([
                    "--job-layout", layout, "--ch1-chunk-size", "9", "--ch2-chunk-size", "15",
                ])
                env = runner.base_pipeline_env(args, False)
                jobs = runner.build_jobs(
                    args=args, base=env, run_dir=Path("test-run"), py=["python"],
                    latest_ch1="20260716_1200", latest_ch2="20260716_1200",
                )
                for model in ("ch1", "ch2"):
                    prefix = f"{model}-{'combined' if layout == 'combined' else 'profile'}-"
                    actual = {job.name.removeprefix(prefix) for job in jobs if job.name.startswith(prefix)}
                    with mock.patch.dict(runner.os.environ, env):
                        self.assertEqual(expected_profile_chunks(f"icon-{model}", "20260716_1200"), actual)

    def test_history_hydration_uses_the_intended_run_pair(self):
        with mock.patch.object(runner, "run_checked") as run_checked:
            runner.hydrate_forecast_history(
                {"INFOMANIAK_HOST": "example"},
                Path("logs"),
                latest_ch1="20260807_1500",
                latest_ch2="20260807_1200",
            )

        run_checked.assert_called_once_with(
            "hydrate-forecast-history",
            [
                "bash",
                "scripts/hydrate_forecast_history_infomaniak.sh",
                "20260807_1500",
                "20260807_1200",
            ],
            env={"INFOMANIAK_HOST": "example"},
            log_dir=Path("logs"),
        )

    def test_serial_publish_scopes_tile_generation_and_validation_to_current_pair(self):
        env = {"WEB_EXPORT_DATA_ROOT": "https://data.example/"}
        with mock.patch.object(runner, "run_checked") as run_checked:
            runner.serial_publish_steps(
                mock.Mock(),
                env,
                Path("logs"),
                ["python"],
                latest_ch1="20260716_1500",
                latest_ch2="20260716_1200",
            )

        calls = {call.args[0]: call for call in run_checked.call_args_list}
        generate_env = calls["generate-web-exports"].kwargs["env"]
        validate_env = calls["validate-outputs"].kwargs["env"]
        selection = "icon-ch1=20260716_1500,icon-ch2=20260716_1200"
        self.assertEqual(generate_env["VALUE_TILE_GENERATE_RUNS"], selection)
        self.assertEqual(generate_env["VALUE_TILE_VALIDATE_GENERATED"], "false")
        self.assertEqual(validate_env["VALUE_TILE_FULL_VALIDATION_RUNS"], selection)

    def test_explicit_full_retained_tile_audit(self):
        env = {
            "WEB_EXPORT_DATA_ROOT": "https://data.example/",
            "VALUE_TILE_FULL_VALIDATION_RUNS": "stale",
            "VALUE_TILE_VALIDATION_MODE": "full",
        }
        with mock.patch.object(runner, "run_checked") as run_checked:
            runner.serial_publish_steps(
                mock.Mock(),
                env,
                Path("logs"),
                ["python"],
                latest_ch1="20260716_0300",
                latest_ch2="20260716_0000",
            )

        calls = {call.args[0]: call for call in run_checked.call_args_list}
        validate_env = calls["validate-outputs"].kwargs["env"]
        self.assertNotIn("VALUE_TILE_FULL_VALIDATION_RUNS", validate_env)

    def test_non_03z_split_profile_jobs_end_at_h033(self):
        names = {job.name for job in _split_jobs("20260716_1500")}

        self.assertIn("ch1-profile-H000_H016", names)
        self.assertIn("ch1-profile-H017_H033", names)
        self.assertNotIn("ch1-profile-H017_H045", names)
        self.assertNotIn("ch1-profile-H034_H045", names)

    def test_03z_split_profile_jobs_cover_extended_horizon(self):
        names = {job.name for job in _split_jobs("20260716_0300")}

        self.assertIn("ch1-profile-H000_H016", names)
        self.assertIn("ch1-profile-H017_H033", names)
        self.assertIn("ch1-profile-H034_H045", names)
        self.assertNotIn("ch1-profile-H017_H045", names)

    def test_admission_refreshes_memory_and_reserves_unallocated_growth(self):
        monitor = runner.ResourceMonitor(sample_seconds=15, max_cpu_percent=88,
                                         max_load_percent=110, min_available_mb=4096,
                                         job_reserve_mb=2048)
        with mock.patch.object(monitor, "_read_memory_mb", side_effect=[
            (7500, 16000), (7500, 16000), (9100, 16000), (6000, 16000),
        ]), mock.patch.object(monitor, "_container_available_mb", return_value=8000), \
                mock.patch.object(Path, "read_text", return_value="VmRSS: 512000 kB"):
            self.assertTrue(monitor.can_start_job([])[0])
            self.assertFalse(monitor.can_start_job([1])[0])
            self.assertTrue(monitor.can_start_job([1])[0])
            self.assertFalse(monitor.can_start_job([])[0])

    def test_container_budget_and_missing_metrics(self):
        monitor = runner.ResourceMonitor(sample_seconds=15, max_cpu_percent=88,
                                         max_load_percent=110, min_available_mb=4096,
                                         job_reserve_mb=2048)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "memory.max").write_text(str(4096 << 20))
            (root / "memory.current").write_text(str(3800 << 20))
            (root / "memory.stat").write_text(f"inactive_file {300 << 20}\n")
            self.assertEqual(monitor._container_available_mb(root), 596)
            (root / "memory.max").write_text("max")
            self.assertIsNone(monitor._container_available_mb(root))
        with mock.patch.object(monitor, "_read_memory_mb", return_value=(14000, 16000)), \
                mock.patch.object(monitor, "_container_available_mb", side_effect=[596, OSError(), 3000]):
            self.assertFalse(monitor.can_start_job([])[0])
            self.assertFalse(monitor.can_start_job([])[0])
            self.assertTrue(monitor.can_start_job([])[0])

    def test_admission_timeout_releases_idle_runner_for_retry(self):
        monitor = mock.Mock(job_reserve_mb=2048)
        monitor.can_start_job.return_value = (False, ["low memory"])
        with mock.patch.object(runner.time, "monotonic", side_effect=[0, 601]), \
                mock.patch.object(runner.time, "sleep"), self.assertRaisesRegex(SystemExit, "low memory"):
            runner.run_parallel_jobs([runner.Job("job", [], {})], max_jobs=1,
                                     monitor=monitor, log_dir=Path("."))

    def test_resource_monitor_records_filesystem_disk_high_water(self):
        monitor = runner.ResourceMonitor(
            sample_seconds=15,
            max_cpu_percent=88,
            max_load_percent=110,
            min_available_mb=4096,
        )
        mb = 1024 * 1024
        disk_samples = [
            mock.Mock(used=100 * mb, total=1000 * mb),
            mock.Mock(used=145 * mb, total=1000 * mb),
            mock.Mock(used=130 * mb, total=1000 * mb),
        ]
        with mock.patch.object(monitor, "_read_cpu_percent", return_value=None), mock.patch.object(
            monitor, "_read_load1", return_value=None
        ), mock.patch.object(monitor, "_read_memory_mb", return_value=(None, None)), mock.patch.object(
            runner.shutil, "disk_usage", side_effect=disk_samples
        ):
            monitor.sample_once(log_sample=False)
            monitor.sample_once(log_sample=False)
            monitor.sample_once(log_sample=False)

        self.assertEqual(monitor.disk_high_water(), (100.0, 145.0, 45.0))

    def test_manual_run_tags_bypass_network_preflight_with_structured_outputs(self):
        args = argparse.Namespace(
            ch1_run_tag="20260716_1500",
            ch2_run_tag="20260716_1200",
        )
        with mock.patch.object(runner, "run_checked") as run_checked:
            outputs = runner.run_preflight(args, {}, Path("logs"), ["python"])
        run_checked.assert_not_called()
        self.assertEqual(outputs["reason"], "manual_run_tags")
        self.assertEqual(outputs["latest_ch1"], "20260716_1500")
        self.assertEqual(outputs["latest_ch2"], "20260716_1200")

    def test_fixed_plan_only_is_deterministic_and_has_no_runtime_side_effects(self):
        command = [
            sys.executable,
            "scripts/run_coding_server_pipeline.py",
            "--plan-only",
            "--ch1-run-tag",
            "20260716_0300",
            "--ch2-run-tag",
            "20260716_1200",
        ]
        run_options = {
            "cwd": Path(__file__).resolve().parents[1],
            "text": True,
            "capture_output": True,
            "check": False,
        }
        first = subprocess.run(command, **run_options)
        second = subprocess.run(command, **run_options)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        payload = json.loads(first.stdout)
        self.assertEqual(payload["models"]["ch1"]["expected_horizon_count"], 46)

    def test_already_complete_preflight_stops_before_fetch_or_publish(self):
        with tempfile.TemporaryDirectory(prefix="xcb_runner_") as tmp:
            args = argparse.Namespace(
                python_cmd="python",
                run_mode="standard",
                skip_deploy=False,
                push_data_branch=False,
                run_dir=tmp,
                repository="sebosimo/XCBenz_Data_Parallel",
                data_branch="data-web",
                data_host_base_url="https://data.example/",
                web_export_data_root="",
                ch1_run_tag=None,
                ch2_run_tag=None,
                plan_only=False,
                download_workers=4,
                job_layout="split",
                ch1_chunk_size=0,
                ch2_chunk_size=0,
                prefetch_next_horizon=False,
                release_profile_only_fields=False,
            )
            with mock.patch.object(
                runner,
                "run_preflight",
                return_value={"should_run": "false", "reason": "latest_runs_already_published"},
            ), mock.patch.object(runner, "build_jobs") as build_jobs, mock.patch.object(
                runner,
                "run_parallel_jobs",
            ) as run_jobs:
                rc = runner.run_pipeline(args)
            self.assertEqual(rc, 0)
            build_jobs.assert_not_called()
            run_jobs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
