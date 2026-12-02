import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import xarray as xr

from forecast_fetch.regional_columns import (
    ALTITUDES, BANDS, RegionalColumns, grid_sha256, prune_captures, seal_capture,
)


class RegionalColumnsTests(unittest.TestCase):
    @patch("forecast_fetch.regional_columns.shutil.disk_usage", return_value=SimpleNamespace(free=20 * 1024**3))
    def test_native_pressure_projection_and_complete_capture_receipt(self, disk_usage):
        run = "20261130_1200"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            grid = {"lat": np.array([46., 46.5, 47.]), "lon": np.array([8., 8.5, 9.])}
            hhl = np.array([[2000] * 3, [1000] * 3, [0] * 3], dtype=np.float32)
            weights = np.full((len(ALTITUDES), 2), np.nan, np.float32)
            weights[0] = .25
            counts = np.zeros((1, BANDS), np.int32)
            counts[0, 0] = 2
            np.savez(root / "ch2.npz", version=1, model="ch2", ids=["a"], geometry_sha256="fixture",
                     grid_sha256=grid_sha256(grid), height_sha256=hashlib.sha256(hhl.tobytes()).hexdigest(),
                     cells=[0, 2], member=[0, 1], band=[0, 0], lower=np.ones_like(weights, np.uint8),
                     weight=weights, band_z=np.zeros_like(counts, np.float32), band_count=counts,
                     levels=[1, 2], projection_offsets=[0] + [4] * len(ALTITUDES),
                     projection_indices=[1, 0, 3, 2],
                     projection_weights=np.array([.375, .125, .375, .125], np.float32))
            attempt = "1" * 32
            spool = root / "columns"
            previous_umask = os.umask(0o077)
            try:
                capture = RegionalColumns(root / "ch2.npz", spool, "ch2", run, 0, 0, grid, hhl, {"a": {}},
                                          attempt=attempt)
            finally:
                os.umask(previous_umask)
            for directory in (spool, spool / "ch2", spool / "ch2" / run, capture.output.parent):
                self.assertEqual(directory.stat().st_mode & 0o777, 0o755)
            field = xr.DataArray([[90000, np.nan, 91000], [100000, np.nan, 101000]], dims=("level", "cell"),
                                 coords={"level": [1, 2], "latitude": ("cell", grid["lat"])}, attrs={"units": "Pa"})
            raw_pressure = field.copy(deep=True)
            capture.append(0, {"P": field}, {})
            capture.append_snow(0, np.array([0, np.nan, .1]))
            self.assertAlmostEqual(capture.env[0, 0, 1, 0], 980.)
            xr.testing.assert_identical(field, raw_pressure)
            field.values[1, 0] = np.nan
            capture.append(0, {"P": field}, {})
            self.assertAlmostEqual(capture.env[0, 0, 1, 0], 985.)
            self.assertEqual(field.values[1, 2], 101000)
            self.assertTrue(np.isnan(capture.env[0, 0, 1, 1:]).all())
            self.assertEqual(capture.snow[0, 0, 0].sum(), 2)
            capture.finalize()
            self.assertFalse(seal_capture(spool, "ch2", run, 1, attempt=attempt))
            self.assertTrue(seal_capture(spool, "ch2", run, 0, attempt=attempt))
            ready = capture.output.parent.parent / "ready.json"
            receipt = json.loads(ready.read_bytes())
            self.assertEqual(receipt["attempt"], attempt)
            self.assertEqual(capture.output.stat().st_mode & 0o777, 0o644)
            self.assertEqual(receipt["chunks"][capture.output.name], hashlib.sha256(capture.output.read_bytes()).hexdigest())

            retry = "2" * 32
            retry_dir = capture.output.parent.parent / retry
            retry_dir.mkdir()
            np.savez(retry_dir / "H001_H001.npz")
            self.assertFalse(seal_capture(spool, "ch2", run, 1, attempt=retry))
            self.assertEqual(receipt, json.loads(ready.read_bytes()))
            prune_captures(spool, now=retry_dir.stat().st_mtime + 3601)
            self.assertFalse(retry_dir.exists())
            self.assertTrue(capture.output.exists())
            disk_usage.return_value = SimpleNamespace(free=0)
            with self.assertRaisesRegex(OSError, "free disk space reserve"):
                capture.finalize()
            self.assertEqual(receipt["chunks"][capture.output.name], hashlib.sha256(capture.output.read_bytes()).hexdigest())

    @patch("forecast_fetch.regional_columns.shutil.disk_usage", return_value=SimpleNamespace(free=20 * 1024**3))
    def test_native_mmap_sidecar_lazy_fallback_and_dark_hour_skipping(self, _disk_usage):
        run = "20261201_0000"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            grid = {"lat": np.array([46.5, 46.6, 46.7]), "lon": np.array([8.0, 8.1, 8.2])}
            hhl = np.array([[2000] * 3, [1000] * 3, [0] * 3], dtype=np.float32)
            weights = np.full((len(ALTITUDES), 2), np.nan, np.float32)
            weights[0] = .25
            counts = np.zeros((1, BANDS), np.int32)
            counts[0, 0] = 2
            proj_dir = root / "ch1.projection"
            proj_dir.mkdir()
            offsets = np.array([0] + [4] * len(ALTITUDES), dtype=np.int32)
            # Native level-major indices for cells [0, 2], ncells=3, lower=1 (levels 1 and 0):
            # matches legacy cell-major order: cell 0 (lvl 1, lvl 0), cell 2 (lvl 1, lvl 0)
            indices = np.array([3, 0, 5, 2], dtype=np.int32)
            factors = np.array([.375, .125, .375, .125], dtype=np.float32)
            hashes = {}
            for name, arr in (("offsets", offsets), ("indices", indices), ("weights", factors)):
                part = proj_dir / f"{name}.npy"
                np.save(part, arr, allow_pickle=False)
                hashes[name] = hashlib.sha256(part.read_bytes()).hexdigest()
            proj_sha = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            ca_dir_name = f"ch1.projection-{proj_sha[:16]}"
            proj_dir.rename(root / ca_dir_name)
            proj_dir = root / ca_dir_name
            asset = root / "ch1.npz"
            np.savez(asset, version=1, model="ch1", ids=["a"], geometry_sha256="fixture",
                     grid_sha256=grid_sha256(grid), height_sha256=hashlib.sha256(hhl.tobytes()).hexdigest(),
                     catalog_bounds=np.array([7.9, 46.4, 8.3, 46.8], dtype=np.float64),
                     cells=np.array([0, 2], dtype=np.int32), member=np.array([0, 1], dtype=np.int32),
                     band=np.array([0, 0], dtype=np.int32), lower=np.ones_like(weights, np.uint8),
                     weight=weights, band_z=np.zeros_like(counts, np.float32), band_count=counts,
                     levels=np.array([1, 2]), projection_layout="native", projection_dir=ca_dir_name,
                     projection_sha256=proj_sha)

            logs = []
            capture = RegionalColumns(asset, root / "columns", "ch1", run, 0, 23, grid, hhl, {"a": {}},
                                      log=lambda msg, lvl="INFO": logs.append((lvl, msg)))
            # Lazy fallback tables stay unloaded while mmap projection is used.
            self.assertIsNone(capture.lower)
            self.assertIsNone(capture.weight)
            self.assertIsNone(capture.regions)
            self.assertIsNotNone(capture.projection)
            self.assertFalse(capture.projection.data.flags.writeable)

            # Dark-hour schedule on Dec 1 over Switzerland (~06-17 UTC daylight + 1h margins = 05-18 UTC):
            self.assertFalse(capture.needs_profile(2))
            self.assertFalse(capture.needs_snow(2))
            self.assertFalse(capture.needs_radiation(2))
            self.assertTrue(capture.needs_profile(12))
            self.assertTrue(capture.needs_snow(12))
            self.assertTrue(capture.needs_radiation(12))
            # Radiation-only +1h interval right after the last profile hour:
            last_profile = int(np.flatnonzero(capture._capture_profile)[-1])
            self.assertFalse(capture.needs_profile(last_profile + 1))
            self.assertFalse(capture.needs_snow(last_profile + 1))
            self.assertTrue(capture.needs_radiation(last_profile + 1))

            field = xr.DataArray([[90000, np.nan, 91000], [100000, np.nan, 101000]], dims=("level", "cell"),
                                 coords={"level": [1, 2], "latitude": ("cell", grid["lat"])}, attrs={"units": "Pa"})
            temp = xr.DataArray([[270.0, np.nan, 272.0], [280.0, np.nan, 282.0]], dims=("level", "cell"),
                                coords={"level": [1, 2], "latitude": ("cell", grid["lat"])})
            rad = {"ASWDIR_S": np.array([100.0, np.nan, 200.0], dtype=np.float32)}
            # Dark hour 2 is skipped completely:
            capture.append(2, {"P": field, "T": temp}, rad)
            capture.append_snow(2, np.array([0.0, np.nan, 0.1]))
            self.assertTrue(np.isnan(capture.env[2]).all())
            self.assertTrue(np.isnan(capture.rad[2]).all())
            self.assertEqual(capture.snow[2].sum(), 0)
            # Daylight hour 12 uses fast mmap path without loading fallback tables:
            capture.append(12, {"P": field, "T": temp}, rad)
            capture.append_snow(12, np.array([0.0, np.nan, 0.1]))
            self.assertAlmostEqual(capture.env[12, 0, 1, 0], 980.0)
            self.assertAlmostEqual(capture.rad[12, 0, 0, 0], 150.0)
            self.assertEqual(capture.snow[12, 0, 0].sum(), 2)
            self.assertIsNone(capture.lower)
            # Post-sunset +1h captures radiation only, skips profile and snow:
            capture.append(last_profile + 1, {"P": field}, rad)
            capture.append_snow(last_profile + 1, np.array([0.0, np.nan, 0.1]))
            self.assertTrue(np.isnan(capture.env[last_profile + 1]).all())
            self.assertAlmostEqual(capture.rad[last_profile + 1, 0, 0, 0], 150.0)
            self.assertEqual(capture.snow[last_profile + 1].sum(), 0)
            # NaN in a used cell triggers transient fallback, logs warning, and does not retain tables:
            field_nan = field.copy(deep=True)
            field_nan.values[1, 0] = np.nan
            capture.append(12, {"P": field_nan}, {})
            self.assertEqual(capture.fallback_count, 1)
            self.assertIsNone(capture.lower)
            self.assertIsNone(capture.weight)
            self.assertIsNone(capture.regions)
            self.assertTrue(any("NaN fallback" in msg for _, msg in logs))
            self.assertAlmostEqual(capture.env[12, 0, 1, 0], 985.0)

            # Finalized chunk records capture_policy metadata:
            capture.finalize()
            with np.load(capture.output, allow_pickle=False) as saved:
                self.assertEqual(str(saved["capture_policy"]), "daylight-v1")

            # Native projection matches legacy cell-major projection bit-for-bit on T:
            legacy = root / "ch1-legacy.npz"
            np.savez(legacy, version=1, model="ch1", ids=["a"], geometry_sha256="fixture",
                     grid_sha256=grid_sha256(grid), height_sha256=hashlib.sha256(hhl.tobytes()).hexdigest(),
                     cells=np.array([0, 2], dtype=np.int32), member=np.array([0, 1], dtype=np.int32),
                     band=np.array([0, 0], dtype=np.int32), lower=np.ones_like(weights, np.uint8),
                     weight=weights, band_z=np.zeros_like(counts, np.float32), band_count=counts,
                     levels=np.array([1, 2]), projection_offsets=offsets,
                     projection_indices=np.array([1, 0, 3, 2], dtype=np.int32), projection_weights=factors)
            legacy_cap = RegionalColumns(legacy, root / "columns-legacy", "ch1", run, 0, 23, grid, hhl, {"a": {}})
            legacy_cap.append(12, {"T": temp}, {})
            self.assertTrue(np.array_equal(capture.env[12, :, 0], legacy_cap.env[12, :, 0], equal_nan=True))

            # Missing projection_sha256 on native layout is rejected:
            no_sha = root / "ch1-nosha.npz"
            np.savez(no_sha, version=1, model="ch1", ids=["a"], geometry_sha256="fixture",
                     grid_sha256=grid_sha256(grid), height_sha256=hashlib.sha256(hhl.tobytes()).hexdigest(),
                     cells=np.array([0, 2], dtype=np.int32), member=np.array([0, 1], dtype=np.int32),
                     band=np.array([0, 0], dtype=np.int32), lower=np.ones_like(weights, np.uint8),
                     weight=weights, band_z=np.zeros_like(counts, np.float32), band_count=counts,
                     levels=np.array([1, 2]), projection_layout="native", projection_dir=ca_dir_name)
            with self.assertRaisesRegex(ValueError, "projection_sha256"):
                RegionalColumns(no_sha, root / "columns", "ch1", run, 0, 23, grid, hhl, {"a": {}})

            # Tampered sidecar is rejected via checksum:
            np.save(proj_dir / "weights.npy", factors * 2, allow_pickle=False)
            with self.assertRaisesRegex(ValueError, "checksum"):
                RegionalColumns(asset, root / "columns", "ch1", run, 0, 23, grid, hhl, {"a": {}})


if __name__ == "__main__":
    unittest.main()
