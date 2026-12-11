import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts.validate_outputs import map_run_set_mismatches, validate_map_encodings


def manifest(ch1: list[str], ch2: list[str]) -> dict:
    return {
        "models": {
            "icon-ch1": {"runs": {run: {} for run in ch1}},
            "icon-ch2": {"runs": {run: {} for run in ch2}},
        }
    }


class ValidateOutputRunSetTests(unittest.TestCase):
    def test_matching_product_run_sets_are_valid(self):
        root = manifest(["20260807_1500", "20260807_1200"], ["20260807_1200"])
        self.assertEqual(
            map_run_set_mismatches(root, {"wind": root, "sunshine": root}),
            [],
        )

    def test_missing_product_history_is_reported(self):
        root = manifest(["20260807_1500", "20260807_1200"], ["20260807_1200"])
        wind = manifest(["20260807_1500"], ["20260807_1200"])
        self.assertEqual(
            map_run_set_mismatches(root, {"wind": wind}),
            [
                "wind/icon-ch1: runs=['20260807_1500'] "
                "expected=['20260807_1500', '20260807_1200']"
            ],
        )


class ValidateMapEncodingVectorizedTests(unittest.TestCase):
    def _build_fixture(self, root: Path, *, sunrain_bytes: bytes, cloud_bytes: bytes,
                       cloud_w: int, cloud_h: int):
        def write_meta(rel_dir: str, payload: dict):
            path = root / rel_dir / "metadata.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")

        write_meta("web_exports/wind_maps/icon-ch1/20261211_0000/10m_AGL", {
            "encoding": {"dtype": "int8", "format": "int8-planar-delta-u-v", "missing_value": -128},
        })
        write_meta("web_exports/sunshine_maps/icon-ch1/20261211_0000/surface", {
            "encoding": {"dtype": "uint8", "format": "uint8-interleaved-components",
                         "components": ["sunshine_fraction_pct"], "missing_value": 255},
        })
        rain_step = root / "web_exports/rain_maps/icon-ch1/20261211_0000/surface/H00.bin"
        rain_step.parent.mkdir(parents=True, exist_ok=True)
        rain_step.write_bytes(b"\x00\x01")
        write_meta("web_exports/rain_maps/icon-ch1/20261211_0000/surface", {
            "encoding": {"dtype": "uint8", "format": "uint8-interleaved-components",
                         "components": ["precipitation_mm"], "units": ["mm"], "missing_value": 255},
            "steps": [{"url": "web_exports/rain_maps/icon-ch1/20261211_0000/surface/H00.bin", "byte_length": 2}],
        })
        sr_step = root / "web_exports/sunrain_maps/icon-ch1/20261211_0000/surface/H00.bin"
        sr_step.parent.mkdir(parents=True, exist_ok=True)
        sr_step.write_bytes(sunrain_bytes)
        write_meta("web_exports/sunrain_maps/icon-ch1/20261211_0000/surface", {
            "encoding": {"dtype": "uint8", "format": "uint8-semantic-sunrain-code",
                         "components": ["sunrain_code"], "units": ["code"],
                         "missing_value": 0, "reserved_values": [251, 252, 253, 254, 255]},
            "grid": {"width": len(sunrain_bytes), "height": 1},
            "steps": [{"url": "web_exports/sunrain_maps/icon-ch1/20261211_0000/surface/H00.bin",
                       "byte_length": len(sunrain_bytes)}],
        })
        cl_step = root / "web_exports/cloud_maps/icon-ch1/20261211_0000/total/H00.bin"
        cl_step.parent.mkdir(parents=True, exist_ok=True)
        cl_step.write_bytes(cloud_bytes)
        write_meta("web_exports/cloud_maps/icon-ch1/20261211_0000/total", {
            "encoding": {"dtype": "uint8", "format": "packed-uint4-cloud-cover",
                         "components": ["cloud_cover_pct"], "units": ["%"],
                         "bits_per_value": 4, "quantization_step_pct": 10, "missing_code": 15},
            "grid": {"width": cloud_w, "height": cloud_h},
            "steps": [{"url": "web_exports/cloud_maps/icon-ch1/20261211_0000/total/H00.bin",
                       "byte_length": len(cloud_bytes)}],
        })

    def _run_in_temp(self, **kwargs):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build_fixture(root, **kwargs)
            prev = os.getcwd()
            os.chdir(root)
            try:
                return validate_map_encodings()
            finally:
                os.chdir(prev)

    def test_valid_even_and_odd_cloud_and_sunrain_pass(self):
        # Even 4 cells: codes [0, 10, 15, 5] -> bytes [0xA0, 0x5F]
        self.assertEqual(
            self._run_in_temp(sunrain_bytes=bytes([0, 1, 250]), cloud_bytes=bytes([0xA0, 0x5F]),
                              cloud_w=2, cloud_h=2),
            (1, 1, 1, 1, 1),
        )
        # Odd 3 cells: codes [0, 10, 7] + padding 15 -> bytes [0xA0, 0xF7]
        self.assertEqual(
            self._run_in_temp(sunrain_bytes=bytes([0, 250]), cloud_bytes=bytes([0xA0, 0xF7]),
                              cloud_w=3, cloud_h=1),
            (1, 1, 1, 1, 1),
        )
        # Odd 1 cell: code [10] + padding 15 -> byte [0xFA]
        self.assertEqual(
            self._run_in_temp(sunrain_bytes=bytes([1]), cloud_bytes=bytes([0xFA]),
                              cloud_w=1, cloud_h=1),
            (1, 1, 1, 1, 1),
        )

    def test_rejects_reserved_sunrain_and_cloud_codes_and_bad_padding(self):
        with self.assertRaisesRegex(ValueError, "reserved values"):
            self._run_in_temp(sunrain_bytes=bytes([0, 251]), cloud_bytes=bytes([0xA0]),
                              cloud_w=2, cloud_h=1)
        # First invalid is high nibble (code 12) at cell 1, before low nibble (code 13) at cell 2
        with self.assertRaisesRegex(ValueError, "reserved code 12"):
            self._run_in_temp(sunrain_bytes=bytes([0]), cloud_bytes=bytes([0xC0, 0x0D]),
                              cloud_w=4, cloud_h=1)
        # Odd-cell padding nibble != 15 must fail with padding error (even if padding is 0..10)
        with self.assertRaisesRegex(ValueError, "odd-cell padding nibble"):
            self._run_in_temp(sunrain_bytes=bytes([0]), cloud_bytes=bytes([0xA0, 0x07]),
                              cloud_w=3, cloud_h=1)


if __name__ == "__main__":
    unittest.main()
