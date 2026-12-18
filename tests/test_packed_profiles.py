"""Small synthetic section layouts, independent of expiring forecast files."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np
import xarray as xr
from xarray.core import indexing

from forecast_fetch import packed, wind_kernels
from forecast_fetch.grib import _ProfileStore
from wind_maps import _VerticalWeights, _level_cell_values


def message_rows():
    cells = 5
    stride = 199 + 2 * cells
    rows = np.zeros((3, stride), dtype="u1")
    for start, data in (
        (0, b"GRIB\xff\xff\0\2" + stride.to_bytes(8, "big")),
        (16, bytes.fromhex("00000015 01")),
        (37, bytes.fromhex("0000001e 02")),
        (67, bytes.fromhex("00000023 03 00 00000005 0000 0065")),
        (102, bytes.fromhex("0000003d 04 0006 0001")),
        (124, b"\x96"), (130, b"\x96"),
        (163, bytes.fromhex("00000015 05 00000005 0000")),
        (180, bytes.fromhex("0000 10 00 00000006 06 ff 0000000f 07")),
        (stride - 4, b"7777"),
    ):
        rows[:, start:start + len(data)] = np.frombuffer(data, "u1")
    rows[:, 129] = [1, 2, 3]
    rows[:, 135] = [2, 3, 4]
    rows[:, 174:178].view(">f4")[:, 0] = [1/3, -11.75, 4.5]
    rows[:, 178:180].view(">u2")[:, 0] = [0x8002, 1, 0x8018]
    rows[:, 195:-4].view(">u2")[:] = [
        [0, 1, 2, 65535, 32768], [50, 20, 200, 8, 1], [1, 2, 3, 4, 5],
    ]
    return rows


class PackedProfileTests(unittest.TestCase):
    def setUp(self):
        self.rows = message_rows()
        self.backend = packed._parse(self.rows, 5)
        self.expected = np.array([
            np.array([0, 1, 2, 65535, 32768], "f8") / 4 + float(np.float32(1/3)),
            [88.25, 28.25, 388.25, 4.25, -9.75],
            np.arange(1, 6, dtype="f8") * 2**-24 + 4.5,
        ], "f4")
        var = xr.Variable(("generalVerticalLayer", "values"), indexing.LazilyIndexedArray(self.backend))
        self.data = xr.DataArray(var)

    def test_select_unordered_repeated_cells_and_full_thermal_grid(self):
        for cells in ([4, 1, 4], slice(None, None, -1), 2, []):
            with self.subTest(cells=cells):
                actual = self.data.isel(values=cells).values
                np.testing.assert_array_equal(actual, self.expected[:, cells])
        np.testing.assert_array_equal(self.data.isel(generalVerticalLayer=1).values, self.expected[1])
        np.testing.assert_array_equal(self.data.values.view("u4"), self.expected.view("u4"))
        with mock.patch.object(wind_kernels, "LIB", None):
            np.testing.assert_array_equal(self.data.values, self.expected)

    def test_no_bypass_of_sliced_reordered_or_transposed_data(self):
        self.assertIs(_level_cell_values(self.data, "values", 3), self.backend)
        for key in ([2, 1, 0], slice(None, None, -1)):
            flipped = self.data.isel(generalVerticalLayer=key)
            np.testing.assert_array_equal(_level_cell_values(flipped, "values", 3), self.expected[::-1])
        self.assertIsNone(packed.whole_profile(self.data.T, "values", 3))

    def test_not_simple_packing_or_mixed_messages_use_cfgrib(self):
        for offset in (0, 7, 15, 20, 32, 41, 71, 76, 80, 111, 121, 129, 135,
                       171, 173, 179, 181, 182, 189, 193, 194, -1):
            with self.subTest(byte=offset):
                rows = self.rows.copy()
                rows[1, offset] ^= 128
                self.assertIsNone(packed._parse(rows, 5))
        for ref in (np.nan, np.inf, np.finfo("f4").max):
            self.rows[:, 174:178].view(">f4")[2, 0] = ref
            self.assertIsNone(packed._parse(self.rows, 5))
        self.assertIsNone(packed._parse(self.rows[:, :-1], 5))

    def test_duplicate_missing_reordered_or_truncated_skip_packed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "short.grib2"
            path.write_bytes(b"GRIB")
            a = mock.Mock(shape=(80, 283876), missing_value=np.finfo("f4").max)
            a.index.fieldset.path = path
            for ids in ([], [0, 1], [42], [0]):
                a.field_id_index = {(i,): [i*567951] for i in range(80)}
                a.field_id_index[(0,)] = ids
                self.assertIsNone(packed.try_packed(a))

    def test_no_compiler_required_for_dense_reader(self):
        from cfgrib.dataset import OnDiskArray, Variable
        from threading import Lock
        store = _ProfileStore.__new__(_ProfileStore)
        store.ds = mock.Mock(encoding={})
        store.lock = Lock()
        index = mock.Mock()
        index.get_field.return_value = {"values": np.arange(5)}
        array = OnDiskArray(index=index, shape=(1, 5), field_id_index={(0,): [0]},
                            geo_ndim=1, missing_value=np.finfo("f4").max, dtype=np.dtype("f4"))
        var = Variable(("generalVerticalLayer", "values"), array, {"GRIB_gridType":"unstructured_grid"})
        for lib in (None, object()):
            with mock.patch.object(wind_kernels, "LIB", lib):
                np.testing.assert_array_equal(store.open_store_variable(var).values, [np.arange(5)])

    def test_vertical_gather_and_dense_fallback(self):
        cols = np.array([0, 4, 3, 1, 3])
        for reverse in (True, False):
            weights = _VerticalWeights(reverse, np.array([0, 1, 0, 1, 1], "i4"),
                                       np.array([0.23, 0.8, 1, 0.1, 0.51], "f4"),
                                       np.array([True, True, True, False, True]))
            expected = weights.apply(self.expected, cols)
            np.testing.assert_array_equal(weights.apply(self.backend, cols), expected)
            with mock.patch.object(wind_kernels, "LIB", None):
                np.testing.assert_array_equal(weights.apply(self.backend, cols), expected)

    @unittest.skipIf(wind_kernels.LIB is None, "optional worker extension")
    def test_native_shape_and_bounds_checks(self):
        indices = np.array([[0, 1, 2], [3, 2, 1]], "i4")
        weights = np.array([[0.25, 0.5, 0.25], [0.2, 0.7, 0.1]], "f4")
        values = self.expected[0]
        np.testing.assert_array_equal(wind_kernels.triangles(values, indices, weights),
                                      np.sum(values[indices] * weights, axis=1))
        self.assertIsNone(wind_kernels.triangles(values, indices[:, :2], weights))
        indices[1, 2] = -1
        with self.assertRaises(IndexError):
            wind_kernels.triangles(values, indices, weights)
        for k, col in [(2, 0), (0, 5), (-1, 0)]:
            with self.assertRaises(IndexError):
                wind_kernels.gather(self.backend, [col], np.array([k], "i4"),
                                    np.ones(1, "f4"), np.ones(1, bool), False)
