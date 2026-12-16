import unittest
from types import SimpleNamespace

import numpy as np
import xarray as xr

from wind_maps import (
    HorizontalMapGeometry,
    _HorizontalWeights,
    _SubsetWeights,
    _vertical_weights,
    _interpolate_vertical,
    _single_level_values,
    WindMapAccumulator,
    decode_planar_delta_int8_uv,
    encode_planar_delta_int8_uv,
    is_wind_maps_enabled,
    load_config,
    wind_web_binary_format,
)


class WindMapTests(unittest.TestCase):
    def test_flags_are_off_by_default_and_model_scoped(self):
        self.assertFalse(is_wind_maps_enabled("ch1", env={}))
        self.assertFalse(is_wind_maps_enabled("ch1", env={"ENABLE_WIND_MAPS": "true"}))
        self.assertTrue(
            is_wind_maps_enabled(
                "ch1",
                env={"ENABLE_WIND_MAPS": "true", "ENABLE_WIND_MAPS_CH1": "true"},
            )
        )
        self.assertFalse(
            is_wind_maps_enabled(
                "ch2",
                env={"ENABLE_WIND_MAPS": "true", "ENABLE_WIND_MAPS_CH1": "true"},
            )
        )

    def test_config_loads_all_existing_levels_and_crop(self):
        cfg = load_config(log=lambda *_: None)
        self.assertEqual(
            [level.name for level in cfg.enabled_levels],
            [
                "10m_AGL",
                "800m_AGL",
                "1000m_AMSL",
                "1500m_AMSL",
                "2000m_AMSL",
                "2500m_AMSL",
                "3000m_AMSL",
                "4000m_AMSL",
            ],
        )
        self.assertEqual(cfg.crop["lon_min"], 0.8)
        self.assertEqual(cfg.crop["lon_max"], 16.4)
        self.assertEqual(cfg.crop["lat_min"], 42.4)
        self.assertEqual(cfg.crop["lat_max"], 50.0)
        self.assertEqual(cfg.domain_id, "icon-ch-common-safe")
        self.assertEqual(cfg.domain_label, "ICON-CH Common Safe Domain")
        self.assertEqual(cfg.max_seconds, 0)

    def test_config_can_limit_levels_for_manual_trials(self):
        cfg = load_config(env={"WIND_MAP_LEVELS": "800m_AGL,1500m_AMSL"}, log=lambda *_: None)
        self.assertEqual([level.name for level in cfg.enabled_levels], ["800m_AGL", "1500m_AMSL"])

    def test_export_style_uses_dataset_crop_attrs(self):
        lat = np.asarray([[43.0, 43.0], [43.02, 43.02]], dtype=np.float32)
        lon = np.asarray([[4.0, 4.02], [4.0, 4.02]], dtype=np.float32)

        accumulator = object.__new__(WindMapAccumulator)
        style = accumulator._wind_style_payload(
            lat,
            lon,
            {
                "crop_lon_min": 4.0,
                "crop_lon_max": 16.5,
                "crop_lat_min": 43.0,
                "crop_lat_max": 48.8,
                "domain_id": "alps",
                "domain_label": "Alps",
            },
        )

        self.assertEqual(style["map_bbox"], [4.0, 43.0, 16.5, 48.8])
        self.assertEqual(style["domain"]["id"], "alps")

    def test_interpolation_below_lowest_model_layer_remains_missing(self):
        heights = np.asarray(
            [
                [35.0, 45.0],
                [110.0, 120.0],
                [300.0, 320.0],
            ],
            dtype=np.float32,
        )
        values = np.asarray(
            [
                [2.0, 4.0],
                [6.0, 8.0],
                [10.0, 12.0],
            ],
            dtype=np.float32,
        )

        result = _interpolate_vertical(heights, values, 10.0)

        self.assertTrue(np.all(np.isnan(result)))

    def test_coarse_wind_uses_identical_fine_triangles_and_nan_policy(self):
        x, y = np.meshgrid(np.linspace(-.2, 1.2, 17), np.linspace(-.05, 1.05, 10))
        parent = _HorizontalWeights([0., 0., 1., 1., .6], [0., 1., 0., 1., .4], x, y)
        values = np.array([3., 5., -4., 9., 7.], dtype=np.float32)
        for stride in (1, 2, 3):
            subset = _SubsetWeights(parent, stride)
            for value in (11., np.nan):
                values[0] = value
                expected = parent.apply(values)[::stride, ::stride]
                actual = subset.apply(values[subset.source_indices])
                np.testing.assert_array_equal(actual.view(np.uint32), expected.view(np.uint32))

    def test_vertical_geometry_reused_for_both_components_and_level_orders(self):
        h = np.array([[0, 0, 20], [10, 5, 25], [20, 10, 30]], dtype=np.float32)
        for z in (h, h[::-1]):
            weights = _vertical_weights(z, 8)
            for velocity in (z, z * -2):
                result = weights.apply(velocity)
                np.testing.assert_allclose(result, [8, 8, np.nan] if velocity is z else [-16, -16, np.nan])

    def test_horizontal_weights_do_not_extrapolate_far_outside_domain(self):
        weights = _HorizontalWeights(
            np.asarray([0.0, 1.0, 0.0], dtype=np.float32),
            np.asarray([0.0, 0.0, 1.0], dtype=np.float32),
            np.asarray([[0.25, 10.0]], dtype=np.float32),
            np.asarray([[0.25, 10.0]], dtype=np.float32),
        )

        result = weights.apply(np.asarray([1.0, 2.0, 3.0], dtype=np.float32))

        self.assertTrue(np.isfinite(result[0, 0]))
        self.assertTrue(np.isnan(result[0, 1]))

    def test_horizontal_map_geometry_is_prepared_once_for_shared_products(self):
        config = SimpleNamespace(
            crop={"lon_min": 0.0, "lon_max": 1.0, "lat_min": 0.0, "lat_max": 1.0},
            grid_spacing_deg=1.0,
            source_padding_deg=0.0,
        )
        geometry = HorizontalMapGeometry(config)
        lat = np.asarray([0.0, 0.0, 1.0, 1.0], dtype=np.float32)
        lon = np.asarray([0.0, 1.0, 0.0, 1.0], dtype=np.float32)

        first = geometry.prepare(lat, lon)
        first_weights = geometry.weights
        second = geometry.prepare(lat.copy(), lon.copy())

        self.assertIs(first, geometry)
        self.assertIs(second, geometry)
        self.assertIs(geometry.weights, first_weights)
        self.assertEqual(geometry.target_lat.shape, (2, 2))
        self.assertEqual(geometry.source_indices.tolist(), [0, 1, 2, 3])

        with self.assertRaisesRegex(ValueError, "different native grid shape"):
            geometry.prepare(lat[:3], lon[:3])

    def test_single_level_values_extracts_native_10m_wind(self):
        data = xr.DataArray(
            np.asarray([[1.0, 2.0, 3.0]], dtype=np.float32),
            dims=("heightAboveGround", "values"),
        )

        values = _single_level_values(data, "values")

        np.testing.assert_allclose(values, [1.0, 2.0, 3.0])

    def test_planar_delta_int8_uv_roundtrip_is_lossless_across_extremes(self):
        rng = np.random.default_rng(42)
        u_raw = rng.integers(-128, 128, size=(11, 17), dtype=np.int8)
        v_raw = rng.integers(-128, 128, size=(11, 17), dtype=np.int8)
        u_raw[0, 0], u_raw[0, 1], u_raw[1, 0], u_raw[1, 1] = -128, 127, 127, -128
        v_raw[0, 0], v_raw[0, 1], v_raw[1, 0], v_raw[1, 1] = 127, -128, -128, 127

        encoded = encode_planar_delta_int8_uv(u_raw, v_raw)
        self.assertEqual(len(encoded), u_raw.size * 2)

        decoded = decode_planar_delta_int8_uv(encoded, width=17, height=11)
        expected = np.empty(u_raw.size * 2, dtype=np.int8)
        expected[0::2] = u_raw.ravel()
        expected[1::2] = v_raw.ravel()
        np.testing.assert_array_equal(decoded, expected)

    def test_planar_delta_int8_uv_rejects_non_int8_inputs(self):
        with self.assertRaises(TypeError):
            encode_planar_delta_int8_uv(
                np.zeros((2, 2), dtype=np.int16),
                np.zeros((2, 2), dtype=np.int16),
            )

    def test_wind_web_binary_format_defaults_safely_to_interleaved_and_allows_opt_in(self):
        self.assertEqual(wind_web_binary_format(env={}), "int8-interleaved-u-v")
        self.assertEqual(
            wind_web_binary_format(env={"WIND_MAP_BINARY_FORMAT": "int8-planar-delta-u-v"}),
            "int8-planar-delta-u-v",
        )
        with self.assertRaises(ValueError):
            wind_web_binary_format(env={"WIND_MAP_BINARY_FORMAT": "unknown"})


if __name__ == "__main__":
    unittest.main()
