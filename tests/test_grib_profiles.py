from threading import Lock
import unittest
from unittest.mock import Mock

import numpy as np
from cfgrib.dataset import OnDiskArray, Variable
from cfgrib.xarray_plugin import CfGribDataStore

from forecast_fetch.grib import _ProfileStore, _read_levels


class ProfileGribTests(unittest.TestCase):
    def setUp(self):
        self.index = Mock()
        missing = np.finfo(np.float32).max
        messages = {
            100: {"values": np.array([3.125, -1.0, missing], dtype=np.float64)},
            200: {"values": np.array([np.nan, 1.0 / 3, 5.0])},
            201: {"values": np.zeros(3)},
        }
        self.index.get_field.side_effect = messages.__getitem__
        self.array = OnDiskArray(
            index=self.index, shape=(3, 3), field_id_index={(2,): [200, 201], (0,): [100]},
            geo_ndim=1, missing_value=missing, dtype=np.dtype("float32"),
        )

    def test_matches_cfgrib_for_unordered_duplicate_missing_and_rounded_values(self):
        expected = self.array[:, :]
        actual = _read_levels(self.array)
        self.assertEqual(actual.dtype, np.float32)
        np.testing.assert_array_equal(actual, expected)
        self.assertTrue(np.isnan(actual[1]).all())
        self.assertTrue(np.isnan(actual[0, 2]))

    def test_mismatched_message_cannot_broadcast_over_row(self):
        self.index.get_field.side_effect = lambda _: {"values": np.array([1.0])}
        with self.assertRaisesRegex(ValueError, "message size"):
            _read_levels(self.array)

    def test_store_preserves_attributes_and_only_specializes_icon_profiles(self):
        store = _ProfileStore.__new__(_ProfileStore)
        store.ds = Mock(encoding={})
        store.lock = Lock()
        attrs = {"units": "Pa"}
        profile = Variable(("generalVerticalLayer", "values"), self.array, attrs)
        result = store.open_store_variable(profile)
        self.assertEqual(result.attrs, attrs)
        self.assertEqual(result.dims, profile.dimensions)
        np.testing.assert_array_equal(result.values, self.array[:, :])
        other = Variable(("time", "values"), self.array, attrs)
        self.index.get_field.reset_mock()
        lazy = store.open_store_variable(other)
        self.index.get_field.assert_not_called()
        np.testing.assert_array_equal(lazy.values, CfGribDataStore.open_store_variable(store, other).values)
