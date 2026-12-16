"""Execute the production publisher against local, credential-free transports."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/deploy_data_infomaniak.sh"
TRANSPORT = r"""
import json, os, pathlib, shutil, subprocess, sys
command = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_REMOTE"])
fault = os.environ["TEST_FAULT"]
with open(os.environ["TEST_CALLS"], "a") as log:
    log.write(json.dumps([command, args]) + "\n")
if command == "ssh":
    script = args[-1]
    if fault == "late-gc" and "ownership lost before commit" in script:
        retired = root / ".xcbenz_retired_forecast"
        retired.mkdir(exist_ok=True)
        (retired / "expired").write_bytes(b"old")
    if fault.startswith("lost-reply") and "if mkdir 'remote/_upload_tmp_test'" in script:
        first = not (root / "_upload_tmp_test").exists()
        subprocess.run(["/bin/sh", "-c", script], check=True)
        sys.exit(255 if first or fault == "lost-reply-all" else 0)
    if fault == "probe" and "echo present" in script:
        sys.exit(255)
    if fault == "foreign-owner" and "ownership lost before commit" in script:
        (root / ".xcbenz_web_exports_publish.lock/owner").write_text("successor")
    sys.exit(subprocess.call(["/bin/sh", "-c", script]))
elif command == "rsync":
    if fault == "upload":
        sys.exit(23)
    source, target = args[-2:]
    source = source.removeprefix("test@fixture:")
    target = target.removeprefix("test@fixture:")
    if pathlib.Path(source).is_dir():
        if any(a.startswith("--exclude=/value_tiles/") for a in args):
            # Exercise real directory exclusion and --delete on a seeded candidate.
            sys.exit(subprocess.call(["/usr/bin/rsync", "-a", "--delete",
                     *(a for a in args if a.startswith("--exclude=")), source, target]))
        shutil.copytree(source, target, dirs_exist_ok=True)
    else:
        shutil.copy2(source, target)
elif command == "mv":
    if fault == "promote" and args == ["remote/_upload_tmp_test/web_exports", "remote/web_exports"]:
        sys.exit(44)
    sys.exit(subprocess.call(["/usr/bin/mv", *args]))
else:
    raise AssertionError(command)
"""


class ForecastPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            dir=os.environ.get("TEST_TMPDIR", "/tmp")
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.remote = self.root / "remote"
        self.current = self.remote / "web_exports"
        self.current.mkdir(parents=True)
        (self.current / "old-forecast").write_text("old")
        self.subtrees = (
            "live_stations",
            "webcams",
            "radar_maps",
            "airspace",
            "fai_records",
            "satellite_cloud_maps",
            "w_forecast",
        )
        for subtree in self.subtrees:
            (self.current / subtree).mkdir()
            (self.current / subtree / "marker").write_text(subtree)
        self.other = self.remote / "_upload_tmp_other"
        self.other.mkdir()
        (self.other / "marker").write_text("unrelated")
        self.candidate = self.root / "candidate"
        self.candidate.mkdir()
        (self.candidate / "manifest.json").write_text('{"new":true}')
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("ssh", "rsync", "mv"):
            executable = self.bin / name
            executable.write_text(f"#!{sys.executable}\n" + TRANSPORT)
            executable.chmod(0o755)
        for name in ("key", "known_hosts"):
            (self.root / name).write_text("test placeholder")
        self.calls = self.root / "calls.jsonl"

    def publish(self, fault="", extra_env=None, history=False):
        # A fresh environment cannot pick up production credentials or endpoints.
        env = {
            "PATH": f"{self.bin}:{os.defpath}",
            "INFOMANIAK_HOST": "fixture",
            "INFOMANIAK_USER": "test",
            # Deliberately relative: the fenced commit must not leak its cd.
            "INFOMANIAK_DATA_ROOT": "remote",
            "INFOMANIAK_SSH_KEY_PATH": str(self.root / "key"),
            "INFOMANIAK_KNOWN_HOSTS_PATH": str(self.root / "known_hosts"),
            "WEB_EXPORT_DIR": str(self.candidate),
            "RUNNER_TEMP": str(self.root),
            "PYTHON_BIN": sys.executable,
            "RELEASE_ID": "test",
            "LOCK_ID": "forecast-test",
            "DEPLOY_RETRIES": "2",
            "DEPLOY_RETRY_DELAY_SECONDS": "0",
            "DEPLOY_CAPACITY_PROBE_MAX_BYTES": "1",
            "DEPLOY_LOCK_HEARTBEAT_SECONDS": "1",
            "DEPLOY_LOCK_LEASE_SECONDS": "10",
            "DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS": "2",
            "DEPLOY_LOCK_WAIT_SECONDS": "1",
            "DEPLOY_LOCK_POLL_SECONDS": "1",
            "TEST_REMOTE": str(self.remote),
            "TEST_FAULT": fault,
            "TEST_CALLS": str(self.calls),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            (["bash", str(SCRIPT.with_name("hydrate_forecast_history_infomaniak.sh")),
              "20261215_1800", "20261215_1800"] if history else ["bash", str(SCRIPT)]),
            cwd=self.root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def assert_unrelated_candidate_preserved(self):
        self.assertEqual((self.other / "marker").read_text(), "unrelated")
        self.assertFalse((self.remote / "_upload_tmp_test").exists())

    def test_success_promotes_with_relative_root_and_preserves_every_live_subtree(self):
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            json.loads((self.current / "manifest.json").read_text()), {"new": True}
        )
        self.assertEqual(
            (self.remote / "_previous_web_exports/old-forecast").read_text(), "old"
        )
        for subtree in self.subtrees:
            self.assertEqual((self.current / subtree / "marker").read_text(), subtree)
        self.assertFalse((self.remote / ".xcbenz_web_exports_publish.lock").exists())
        self.assert_unrelated_candidate_preserved()

    def seed_revision(self, remote_data):
        key = "value_tiles/v1/icon-ch1/20261215_0300/123456789abc"
        record = {"record": {"tiles": [{"logical_path": "one.xvt", "byte_length": 4}]}}
        for root, data in ((self.current, remote_data), (self.candidate, b"tile")):
            directory = root / key
            directory.mkdir(parents=True)
            (directory / "revision.json").write_text(json.dumps(record))
            (directory / "one.xvt").write_bytes(data)
        entry = {"revision": "123456789abc", "revision_record": f"web_exports/{key}/revision.json"}
        manifest = {"models": {"icon-ch1": {"runs": {"20261215_0300": entry}}}}
        (self.candidate / "value_tiles/v1/manifest.json").write_text(json.dumps(manifest))
        return Path(key) / "one.xvt"

    @unittest.skipUnless(Path("/usr/bin/rsync").exists(), "requires local rsync")
    def test_only_complete_revisions_and_immutable_w_objects_share_inodes(self):
        tile = self.seed_revision(b"tile")
        obj = Path("w_forecast/ch1/objects") / ("a" * 64 + ".wvp")
        (self.current / obj).parent.mkdir(parents=True)
        (self.current / obj).write_bytes(b"object")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Reused immutable revision", result.stdout)
        previous = self.remote / "_previous_web_exports"
        for name in (obj, tile):
            self.assertTrue((previous / name).samefile(self.current / name))
        self.assertFalse((previous / "w_forecast/marker").samefile(self.current / "w_forecast/marker"))

    def test_incomplete_remote_revision_falls_back_to_upload(self):
        tile = self.seed_revision(b"x")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Reused immutable revision", result.stdout)
        self.assertEqual((self.current / tile).read_bytes(), b"tile")
        self.assertEqual((self.remote / "_previous_web_exports" / tile).read_bytes(), b"x")

    def test_forecast_uses_fresh_shared_report_without_recounting(self):
        import time
        state = self.root / ".xcbenz-quota-v1.json"
        state.write_text(json.dumps({"version": 1, "at": int(time.time()), "bytes": 25000,
                                     "charges": {"w": [int(time.time()), 1000]}}))
        result = self.publish(extra_env={"DEPLOY_ACCOUNT_QUOTA_BYTES": "250000000000"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"scan": false', result.stdout)
        self.assertEqual(len(json.loads(state.read_text())["charges"]), 2)

    def test_quota_helper_counts_preserved_data_and_blocks_before_upload(self):
        result = self.publish(extra_env={"DEPLOY_ACCOUNT_QUOTA_BYTES": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count("account quota reserve would be crossed"), 2)
        self.assertTrue((self.current / "old-forecast").is_file())
        self.assert_unrelated_candidate_preserved()

    def test_history_rsync_failure_propagates_and_cleans_lease(self):
        result = self.publish("upload", history=True)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        attempts = [args for command, args in calls if command == "rsync"]
        self.assertEqual(len(attempts), 2)
        for args in attempts:
            self.assertIn("--no-owner", args)
            self.assertIn("--no-group", args)
        self.assertFalse((self.remote / ".xcbenz_web_exports_publish.lock").exists())
        self.assertFalse(list(self.remote.glob("_history_snapshot_*")))

    def test_retirement_keeps_rollback_and_old_bin_payloads_but_not_mutable_indexes(self):
        import time
        previous = self.remote / "_previous_web_exports"
        previous.mkdir()
        (previous / "expired").write_text("expired")
        directory = Path("live_stations/history")
        (self.current / directory).mkdir()
        for name in ("index.json", "old.bin", "new.bin"):
            path = self.current / directory / name
            path.write_bytes(b"frozen")
            if name != "new.bin":
                os.utime(path, (100, 100))
        (self.candidate / "live_stations").mkdir()
        (self.candidate / "live_stations/stale").write_bytes(b"must not ship")
        result = self.publish(extra_env={"DEPLOY_LOCK_HEARTBEAT_SECONDS": "30",
                                         "DEPLOY_LOCK_LEASE_SECONDS": "900"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[publish-time] switch", result.stdout)
        self.assertTrue((previous / "old-forecast").is_file())
        self.assertFalse((self.current / "live_stations/stale").exists())
        for name in ("index.json", "old.bin", "new.bin"):
            self.assertEqual((self.current / directory / name).samefile(previous / directory / name),
                             name == "old.bin")
        retired = self.remote / ".xcbenz_retired_forecast"
        for _ in range(100):
            if not retired.exists():
                break
            time.sleep(.02)
        self.assertFalse(retired.exists())

    def test_retry_after_lost_candidate_reply_resumes_own_upload(self):
        result = self.publish("lost-reply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("prepare remote upload directory failed on attempt 1", result.stdout)
        self.assert_unrelated_candidate_preserved()

    def test_all_lost_replies_clean_only_own_candidate(self):
        result = self.publish("lost-reply-all")
        self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
        self.assert_unrelated_candidate_preserved()

    def test_colliding_candidate_is_never_used_or_removed(self):
        foreign = self.remote / "_upload_tmp_test"
        foreign.mkdir()
        (foreign / ".owner").write_text("different-attempt")
        result = self.publish()
        self.assertEqual(result.returncode, 58, result.stdout + result.stderr)
        self.assertEqual((foreign / ".owner").read_text(), "different-attempt")
        self.assertFalse((foreign / "web_exports").exists())

    def test_rotation_drains_late_retirement_before_taking_heartbeat_guard(self):
        result = self.publish("late-gc")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.remote / ".xcbenz_retired_forecast").exists())
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        rotation = next(args[-1] for cmd, args in calls if "ownership lost before commit" in args[-1])
        self.assertLess(rotation.index("flock -w 120 8"), rotation.index("exec 9>"))
        preflight = next(args[-1] for cmd, args in calls if "conv=fsync" in args[-1])
        self.assertLess(preflight.index("flock -u 8"), preflight.index("conv=fsync"))

    def test_manifest_probe_transport_error_never_skips_freshness(self):
        (self.current / "manifest.json").write_text('{"existing":true}')
        result = self.publish("probe")
        self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
        self.assertIn("check current production manifest failed after 2 attempt", result.stdout)
        self.assertTrue((self.current / "old-forecast").is_file())
        self.assertFalse((self.remote / ".xcbenz_web_exports_publish.lock").exists())
        self.assert_unrelated_candidate_preserved()

    def test_live_exclusion_requires_a_real_directory(self):
        (self.candidate / "webcams").symlink_to(self.current / "webcams")
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe live directory", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_promotion_failure_restores_both_generations(self):
        previous = self.remote / "_previous_web_exports"
        previous.mkdir()
        (previous / "still-useful").write_text("rollback")
        result = self.publish("promote")
        self.assertEqual(result.returncode, 44, result.stdout + result.stderr)
        self.assertTrue((previous / "still-useful").exists())
        self.assertTrue((self.current / "old-forecast").exists())

    def test_inventory_rejects_unfinished_staging_and_netcdf_before_upload(self):
        staging = self.candidate / "web_exports_staging"
        staging.mkdir()
        self.assertNotEqual(self.publish().returncode, 0)
        staging.rmdir()
        (self.candidate / "invalid.nc").write_text("never upload")
        self.assertNotEqual(self.publish().returncode, 0)
        self.assertFalse(self.calls.exists())

    def test_foreign_owner_blocks_commit_and_cleanup_preserves_successor_lease(self):
        result = self.publish("foreign-owner")
        self.assertEqual(result.returncode, 49, result.stdout + result.stderr)
        self.assertEqual((self.current / "old-forecast").read_text(), "old")
        self.assertFalse((self.current / "manifest.json").exists())
        self.assertEqual(
            (self.remote / ".xcbenz_web_exports_publish.lock/owner").read_text(),
            "successor",
        )
        self.assert_unrelated_candidate_preserved()

    def test_failed_promotion_restores_the_complete_previous_tree(self):
        result = self.publish("promote")
        self.assertEqual(result.returncode, 44, result.stdout + result.stderr)
        self.assertEqual((self.current / "old-forecast").read_text(), "old")
        self.assertFalse((self.current / "manifest.json").exists())
        for subtree in self.subtrees:
            self.assertEqual((self.current / subtree / "marker").read_text(), subtree)
        self.assertFalse((self.remote / ".xcbenz_web_exports_publish.lock").exists())
        self.assert_unrelated_candidate_preserved()

    def test_failed_upload_retries_and_returns_original_status(self):
        result = self.publish("upload")
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(command == "rsync" for command, _ in calls), 2)
        self.assertEqual((self.current / "old-forecast").read_text(), "old")
        self.assert_unrelated_candidate_preserved()

    def test_upload_passes_relative_link_dest_and_opt_out(self):
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        upload_calls = [args for cmd, args in calls if cmd == "rsync" and "_upload_tmp_test/web_exports/" in args[-1]]
        self.assertEqual(len(upload_calls), 1)
        self.assertIn("--link-dest=../../web_exports", upload_calls[0])
        self.assertIn("--whole-file", upload_calls[0])
        for subtree in self.subtrees:
            self.assertIn(f"--exclude=/{subtree}/", upload_calls[0])
        self.assertIn("--no-owner", upload_calls[0])
        self.assertIn("--no-group", upload_calls[0])

        self.calls.unlink()
        (self.current / "manifest.json").unlink()
        result_off = self.publish(extra_env={"DEPLOY_RSYNC_LINK_DEST": "false"})
        self.assertEqual(result_off.returncode, 0, result_off.stdout + result_off.stderr)
        calls_off = [json.loads(line) for line in self.calls.read_text().splitlines()]
        upload_off = [args for cmd, args in calls_off if cmd == "rsync" and "_upload_tmp_test/web_exports/" in args[-1]]
        self.assertEqual(len(upload_off), 1)
        self.assertNotIn("--link-dest=../../web_exports", upload_off[0])

    def test_real_rsync_hardlinks_unchanged_files_and_isolates_modified_files(self):
        import shutil
        real_rsync = shutil.which("rsync")
        if real_rsync is None:
            self.skipTest("rsync not available")

        # Seed an unchanged retained file with identical mtime+size in current & candidate
        retained_cur = self.current / "wind_maps/icon-ch2/20261211_0000/H00.bin"
        retained_cur.parent.mkdir(parents=True, exist_ok=True)
        retained_cur.write_bytes(b"immutable-forecast-payload")
        retained_cand = self.candidate / "wind_maps/icon-ch2/20261211_0000/H00.bin"
        retained_cand.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(retained_cur, retained_cand)

        # Seed a mutable file that changes between current and candidate
        (self.current / "locations.json").write_text('{"old":true}')
        (self.candidate / "locations.json").write_text('{"new":true,"v":2}')
        old_locations_ino = (self.current / "locations.json").stat().st_ino
        old_retained_ino = retained_cur.stat().st_ino

        # Replace fake rsync with a wrapper calling real rsync locally (stripping test@fixture: and -e)
        real_wrapper = (
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "out, it = [], iter(sys.argv[1:])\n"
            "for a in it:\n"
            "    if a == '-e':\n"
            "        next(it); continue\n"
            "    out.append(a.removeprefix('test@fixture:'))\n"
            f"sys.exit(subprocess.call([{real_rsync!r}, *out]))\n"
        )
        (self.bin / "rsync").write_text(real_wrapper)
        (self.bin / "rsync").chmod(0o755)

        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        new_retained = self.current / "wind_maps/icon-ch2/20261211_0000/H00.bin"
        self.assertEqual(new_retained.stat().st_ino, old_retained_ino)
        self.assertEqual(new_retained.read_bytes(), b"immutable-forecast-payload")

        # Modified file must have a fresh inode; _previous_web_exports stays untouched
        self.assertNotEqual((self.current / "locations.json").stat().st_ino, old_locations_ino)
        self.assertEqual((self.remote / "_previous_web_exports/locations.json").read_text(), '{"old":true}')
        self.assertEqual(json.loads((self.current / "locations.json").read_text()), {"new": True, "v": 2})


if __name__ == "__main__":
    unittest.main()
