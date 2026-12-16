import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import hosting_capacity as quota


class HostingCapacityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.report = self.root / ".xcbenz-quota-v1.json"
        clock = patch.object(quota.time, "time", return_value=100000)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        scan = patch.object(quota, "measure", return_value=1000)
        self.measure = scan.start()
        self.addCleanup(scan.stop)

    def check(self, token="forecast", incoming=100, maintenance=False):
        quota.check(self.root, incoming, 10000, 50, token, account=self.root, maintenance=maintenance)

    def test_forecast_w_and_retry_share_reservations(self):
        self.check()
        self.check()
        self.check("w", 42)
        self.measure.assert_called_once()
        data = json.loads(self.report.read_text())
        self.assertEqual(sum(pair[1] for pair in data["charges"].values()), 142)
        self.now.return_value += quota.MAX_AGE
        self.check("next")
        self.assertEqual(self.measure.call_count, 2)
        self.assertEqual(list(json.loads(self.report.read_text())["charges"]), ["next"])

    def test_bad_cache_or_little_headroom_requires_scan(self):
        self.check()
        self.report.write_text("{broken")
        self.check()
        self.now.return_value -= 5
        self.check()
        self.measure.return_value = 9800
        with self.assertRaisesRegex(ValueError, "quota"):
            self.check("w", 7100)
        self.assertEqual(self.measure.call_count, 4)
        with patch.object(quota.shutil, "disk_usage") as disk:
            disk.return_value.free = 110
            with self.assertRaisesRegex(ValueError, "filesystem reserve"):
                self.check()

    def test_failed_or_concurrent_refresh_does_not_lose_charges(self):
        self.check()
        old = self.report.read_bytes()
        self.now.return_value += quota.REFRESH_AFTER
        self.measure.side_effect = OSError("du failed")
        with self.assertRaises(OSError):
            self.check("", 0, True)
        self.assertEqual(self.report.read_bytes(), old)
        def scan(account):
            self.check("parallel", 200)
            return 500
        self.measure.side_effect = scan
        self.check("", 0, True)
        self.assertEqual(json.loads(self.report.read_text())["charges"]["parallel"][1], 200)

    def test_maintenance_never_touches_current_or_rollback(self):
        for name in ("web_exports", "_previous_web_exports", ".xcbenz_retired_forecast"):
            (self.root / name).mkdir()
            (self.root / name / "keep").touch()
        quota.maintain(self.root)
        self.assertFalse((self.root / ".xcbenz_retired_forecast").exists())
        self.assertTrue((self.root / "_previous_web_exports/keep").exists())
        self.assertTrue((self.root / "web_exports/keep").exists())
        (self.root / ".xcbenz_retired_forecast").symlink_to(self.root / "web_exports")
        with self.assertRaises(ValueError):
            quota.maintain(self.root)
