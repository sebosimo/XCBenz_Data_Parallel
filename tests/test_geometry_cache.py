import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from wind_maps import Delaunay, _horizontal_weights, _HorizontalWeights


class GeometryCacheTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.root = Path(state.name)
        env = patch.dict(os.environ, XCBENZ_MODEL_REUSE_STATE_DIR=state.name)
        env.start()
        self.addCleanup(env.stop)
        self.grids = (
            np.array([0., 0., 1., 1., .6]), np.array([0., 1., 0., 1., .4]),
            np.array([[.2, 1.01, 3.]]), np.array([[.7, 1., 2.]]),
        )
        self.values = np.array([1, 2, 3, 4, 5], dtype=np.float32)

    def test_exact_hit_preserves_triangles_nearest_and_missing(self):
        reference = _HorizontalWeights(*self.grids)
        _horizontal_weights("ch1", *self.grids)
        with patch("wind_maps.Delaunay", side_effect=AssertionError("cache missed")):
            cached = _horizontal_weights("ch1", *self.grids)
        for key, value in vars(reference).items():
            np.testing.assert_array_equal(getattr(cached, key), value)
        np.testing.assert_array_equal(cached.apply(self.values), reference.apply(self.values))

    def test_changed_source_order_target_points_or_model_recompute(self):
        lon, lat, x, y = self.grids
        with patch("wind_maps.Delaunay", wraps=Delaunay) as build:
            _horizontal_weights("ch1", *self.grids)
            _horizontal_weights("ch1", lon[::-1], lat[::-1], x, y)
            _horizontal_weights("ch1", lon[::-1], lat[::-1], x + .01, y)
            _horizontal_weights("ch2", lon[::-1], lat[::-1], x + .01, y)
            self.assertEqual(build.call_count, 4)
        self.assertEqual(len(list((self.root / "geometry").iterdir())), 2)

    def test_damage_is_repaired_and_read_only_state_is_optional(self):
        reference = _horizontal_weights("ch2", *self.grids).apply(self.values)
        path = self.root / "geometry" / "ch2.weights"
        data = bytearray(path.read_bytes())
        data[-100] ^= 1
        for broken in (data, b"truncated", bytes(10000)):
            path.write_bytes(broken)
            with patch("wind_maps.Delaunay", wraps=Delaunay) as build:
                for _ in range(2):
                    np.testing.assert_array_equal(
                        _horizontal_weights("ch2", *self.grids).apply(self.values), reference
                    )
                self.assertEqual(build.call_count, 1)
        with patch("wind_maps.os.replace", side_effect=PermissionError()):
            np.testing.assert_array_equal(_horizontal_weights("ch1", *self.grids).apply(self.values), reference)
        self.assertEqual(list(path.parent.iterdir()), [path])
