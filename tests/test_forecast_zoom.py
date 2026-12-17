import gzip
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from forecast_zoom import CH1_GRID, ENTRY, FINE_GRID, copy_zoom, write_zoom, zoom_path
from scripts.merge_map_chunks import merge_split_binary_group
from value_tiles import CHANNELS, CLOUD_VARIANTS, encode_xvt, parse_xvt
from wind_maps import HorizontalMapGeometry, _agl_weights, _vertical_weights, load_config

FIXTURE = Path(__file__).parent / "fixtures" / "zoom_wind_ch1.xvz"


class ForecastZoomTests(unittest.TestCase):
    def test_browser_fixture_has_exact_tiles_and_halos(self):
        grid = CH1_GRID
        values = bytes([20, 10]) * (grid.width * grid.height)
        raw = FIXTURE.read_bytes()
        count = grid.tiles_x * grid.tiles_y
        self.assertEqual(raw[:8], b"XVZ1F\0\0\0")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "H01.bin"
            step = write_zoom(path, "ch1", {"wind_uv": values})
            generated = zoom_path(path, step["zoom_v1"]).read_bytes()
            # zlib builds can produce different lossless streams.
            for payload in (raw, generated):
                for i, (start, length, digest) in enumerate(ENTRY.iter_unpack(payload[8 : 8 + 40 * count])):
                    block = payload[start : start + length]
                    self.assertEqual(hashlib.sha256(block).digest(), digest)
                    self.assertEqual(
                        gzip.decompress(block),
                        encode_xvt(
                            grid, i % grid.tiles_x, i // grid.tiles_x, [(CHANNELS["wind_uv"], values)]
                        ),
                    )

    def test_chunk_merge_and_integrity(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "chunk" / "steps" / "H001.bin"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"base")
            step = {"path": str(path), "horizon": 1, "step": "H001"}
            step.update(write_zoom(path, "ch2", {"wind_uv": bytes(FINE_GRID.width * FINE_GRID.height * 2)}))
            package = zoom_path(path, step["zoom_v1"])
            metadata = path.parents[1] / "metadata.json"
            metadata.write_text(json.dumps({"steps": [step]}))
            dst = Path(root) / "merged"
            merge_split_binary_group("wind", dst, "ch2", "run", "level", [metadata])
            self.assertEqual((dst / "ch2/run/level/steps" / package.name).read_bytes(), package.read_bytes())
            raw = package.read_bytes()
            for damaged in (raw[:5], raw[:-1], raw[:12] + b"bad" + raw[15:], raw + b"x"):
                package.write_bytes(damaged)
                with self.assertRaises(ValueError):
                    copy_zoom(step, path, path.with_name("copy.bin"))
            copy_zoom({}, path, path)

    def test_cloud_channels_share_one_stream_per_tile(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "H02.bin"
            channels = {f"cloud_{layer}": bytes([i]) * (1561 * 761) for i, layer in enumerate(CLOUD_VARIANTS)}
            step = write_zoom(path, "ch1", channels)
            raw = zoom_path(path, step["zoom_v1"]).read_bytes()
            start, length, _ = ENTRY.unpack_from(raw, 8)
            tile = parse_xvt(gzip.decompress(raw[start : start + length]))
            self.assertEqual([s.channel.name for s in tile.sections], list(channels))

    def test_shared_geometry_rollback_and_gather(self):
        cfg = load_config(log=lambda *_: None)
        with patch.dict(os.environ, ENABLE_FORECAST_ZOOM="true"):
            self.assertEqual(HorizontalMapGeometry(cfg, zoom_model="ch1").zoom_factor, 2)
            self.assertEqual(HorizontalMapGeometry(cfg, zoom_model="ch2").zoom_factor, 1)
        with patch.dict(os.environ, ENABLE_FORECAST_ZOOM="false"):
            self.assertFalse(HorizontalMapGeometry(cfg, zoom_model="ch1").zoom)
        terrain = np.arange(33000, dtype=np.float32) / 100
        heights = terrain + np.array([[300], [200], [100]], dtype=np.float32)
        values = np.arange(3 * 66000, dtype=np.float32).reshape(3, -1)
        weights = _agl_weights(heights, terrain, 145)
        expected = _vertical_weights(heights - terrain, 145).apply(values[:, ::2])
        np.testing.assert_array_equal(weights.apply(values, np.arange(0, 66000, 2)), expected)

    def test_rain_preserves_base_grid_and_records_the_extra_samples(self):
        from datetime import datetime, timezone

        import xarray as xr
        from rain_maps import RainMapAccumulator

        cfg = load_config(log=lambda *_: None)
        lat = np.array([42.4, 42.4, 50.0, 50.0], dtype=np.float64)
        lon = np.array([0.8, 16.4, 0.8, 16.4], dtype=np.float64)
        sample = xr.DataArray(
            np.zeros(4), dims=["points"], coords={"latitude": ("points", lat), "longitude": ("points", lon)}
        )
        ref = datetime(2026, 12, 17, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as root:
            results = []
            for mode in ("false", "true"):
                with patch.dict(os.environ, ENABLE_FORECAST_ZOOM=mode):
                    geometry = HorizontalMapGeometry(cfg, zoom_model="ch1")
                    rain = RainMapAccumulator(
                        "ch1",
                        "20261217_0000",
                        ref,
                        cfg,
                        log=lambda *_: None,
                        out_root=str(Path(root) / mode),
                        horizontal_geometry=geometry,
                    )
                    self.assertTrue(rain.append(sample, {"TOT_PREC": np.array([0, 5, 20, 90])}, 1, ref))
                    step = rain.steps[0]
                    self.assertEqual("zoom_v1" in step, mode == "true")
                    self.assertEqual(rain.target_lat.shape, (381, 781))
                    results.append(Path(step["path"]).read_bytes())
            self.assertEqual(*results)
            self.assertEqual(len(results[0]), 381 * 781)
            raw = zoom_path(step["path"], step["zoom_v1"]).read_bytes()
            start, length, _ = ENTRY.unpack_from(raw, 8)
            tile = parse_xvt(gzip.decompress(raw[start : start + length]))
            self.assertEqual((tile.grid_width, tile.grid_height), (1561, 761))
