import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import xarray as xr

from forecast_fetch.profiles import location_indices


class ProfileIndexCacheTests(unittest.TestCase):
    def test_exact_ties_cache_damage_and_invalidation(self):
        sample = xr.DataArray([1, 2], dims=["cell"],
                              coords={"lat": ("cell", [0., 2.]), "lon": ("cell", [1., 1.])})
        sites = {"B": {"lat": 1., "lon": 1.}, "A": {"lat": 2., "lon": 1.}}
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
                os.environ, {"XCBENZ_MODEL_REUSE_STATE_DIR": root}):
            self.assertEqual(list(location_indices(sample, sites).items()), [("B", 0), ("A", 1)])
            with mock.patch("forecast_fetch.profiles.np.argmin", side_effect=AssertionError):
                self.assertEqual(list(location_indices(sample, sites).values()), [0, 1])
            next(Path(root).rglob("*.json")).write_text('{"indices":[1,1],"digest":"bad"}')
            self.assertEqual(location_indices(sample, sites)["B"], 0)
            sites["B"]["lat"] = 1.1
            self.assertEqual(location_indices(sample, sites)["B"], 1)
            sample.coords["lat"] = ("cell", [2., 0.])
            self.assertEqual(location_indices(sample, sites)["B"], 0)
