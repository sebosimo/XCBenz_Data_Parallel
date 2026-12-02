"""Unit tests for scripts/publish_thermal_infomaniak.py."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import publish_thermal_infomaniak as pub  # noqa: E402


def _write_generation(
    stage_root: Path,
    *,
    model: str,
    run: str,
    init_time: str,
    issued_at: str,
    regions_payloads: dict[str, list[dict]],
    band_m: int = 200,
    terrain_min_by_region: dict[str, int] | None = None,
) -> tuple[str, dict[str, dict]]:
    """Create a valid checksummed thermal generation directory under stage_root."""
    tmp_dir = stage_root / model / run / f".staging-{run}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    manifest_regions: dict[str, dict] = {}
    for loc_id, days in regions_payloads.items():
        payload = {
            "schema_version": 1,
            "location_id": loc_id,
            "name": loc_id.replace("_", " ").title(),
            "model": model,
            "init_time": init_time,
            "issued_at": issued_at,
            "band_m": band_m,
            "sink_ms": {"paraglider": 1.16, "glider": 1.05},
            "days": days,
        }
        if terrain_min_by_region and loc_id in terrain_min_by_region:
            payload["terrain_min_m"] = terrain_min_by_region[loc_id]
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
        (tmp_dir / f"{loc_id}.json").write_bytes(body)
        manifest_regions[loc_id] = {
            "sha256": hashlib.sha256(body).hexdigest(),
            "coverage": {d["day"]: d["coverage"] for d in days},
        }
    manifest = {
        "schema_version": 1,
        "provenance": {
            "model": model,
            "run": run,
            "init_time": init_time,
            "issued_at": issued_at,
            "solver": "xcthermal-v3.1",
        },
        "regions": manifest_regions,
    }
    manifest_bytes = (
        json.dumps(manifest, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    (tmp_dir / "manifest.json").write_bytes(manifest_bytes)
    gen_id = hashlib.sha256(manifest_bytes).hexdigest()[:24]
    final_dir = stage_root / model / run / gen_id
    tmp_dir.rename(final_dir)
    return gen_id, manifest_regions


def _make_hour(
    day: str,
    hour_utc: int,
    *,
    status: str = "blue",
    climb: float | None = 0.0,
    top_m: int | None = None,
    ceiling_pg: int | None = None,
    cu_base_m: int | None = None,
    cu_top_m: int | None = None,
    band_base_m: int | None = None,
    updraft_ms: list[float] | None = None,
) -> dict:
    valid_time = f"{day}T{hour_utc:02d}:00:00Z"
    if status == "unavailable":
        return {"status": "unavailable", "reason": "icon_profile_unavailable", "valid_time": valid_time, "lead_h": None}
    return {
        "hour_utc": hour_utc,
        "status": status,
        "top_m": top_m,
        "ceiling_paraglider_m": ceiling_pg,
        "cu_base_m": cu_base_m,
        "cu_top_m": cu_top_m,
        "band_base_m": band_base_m,
        "updraft_ms": updraft_ms or [],
        "climb_paraglider_ms": climb,
        "valid_time": valid_time,
        "lead_h": hour_utc,
    }


def _build_sample_stage(stage_root: Path) -> None:
    """Create a realistic two-model stage mixing two runs on day 1 and a partial day 2."""
    # CH2 older run 0000 covers region_a fully on 2026-12-01.
    gen_ch2_00, _ = _write_generation(
        stage_root,
        model="icon-ch2",
        run="20261201_0000",
        init_time="2026-12-01T00:00:00Z",
        issued_at="2026-12-01T03:30:00+00:00",
        regions_payloads={
            "region_a": [
                {
                    "day": "2026-12-01",
                    "coverage": "full",
                    "summary": {"pfd_km": 42, "best_hour_utc": 12, "best_climb_paraglider_ms": 1.8, "max_top_m": 2100},
                    "hours": [
                        _make_hour("2026-12-01", 10, status="no_thermals", climb=0.0),
                        _make_hour(
                            "2026-12-01",
                            12,
                            status="cumulus",
                            climb=1.8,
                            top_m=2100,
                            ceiling_pg=1950,
                            cu_base_m=2050,
                            cu_top_m=2400,
                            band_base_m=900,
                            updraft_ms=[1.5, 2.2, 2.9],
                        ),
                    ],
                },
            ],
            "region_b": [
                {
                    "day": "2026-12-01",
                    "coverage": "full",
                    "summary": {"pfd_km": 0},
                    "hours": [
                        _make_hour("2026-12-01", 10, status="no_thermals", climb=0.0),
                        _make_hour("2026-12-01", 12, status="no_thermals", climb=0.0),
                    ],
                },
            ],
        },
    )

    # CH2 newer run 0600 covers region_b on 2026-12-01, partial on 2026-12-02, unavailable on 2026-12-03.
    gen_ch2_06, _ = _write_generation(
        stage_root,
        model="icon-ch2",
        run="20261201_0600",
        init_time="2026-12-01T06:00:00Z",
        issued_at="2026-12-01T09:40:00+00:00",
        regions_payloads={
            "region_a": [
                {
                    "day": "2026-12-01",
                    "coverage": "unavailable",
                    "summary": {"pfd_km": None},
                    "hours": [_make_hour("2026-12-01", 10, status="unavailable")],
                },
                {
                    "day": "2026-12-02",
                    "coverage": "partial",
                    "summary": {"pfd_km": None},
                    "hours": [
                        _make_hour("2026-12-02", 11, status="blue", climb=0.7, top_m=1200, band_base_m=700, updraft_ms=[1.8]),
                        _make_hour("2026-12-02", 12, status="unavailable"),
                    ],
                },
                {
                    "day": "2026-12-03",
                    "coverage": "unavailable",
                    "summary": {"pfd_km": None},
                    "hours": [_make_hour("2026-12-03", 10, status="unavailable")],
                },
            ],
            "region_b": [
                {
                    "day": "2026-12-01",
                    "coverage": "full",
                    "summary": {"pfd_km": 15},
                    "hours": [
                        _make_hour("2026-12-01", 11, status="blue", climb=1.1, top_m=1500, ceiling_pg=1400, band_base_m=700, updraft_ms=[2.1]),
                        _make_hour("2026-12-01", 12, status="no_thermals", climb=0.0),
                    ],
                },
                {
                    "day": "2026-12-02",
                    "coverage": "partial",
                    "summary": {"pfd_km": None},
                    "hours": [
                        _make_hour("2026-12-02", 11, status="no_thermals", climb=0.0),
                        _make_hour("2026-12-02", 12, status="unavailable"),
                    ],
                },
                {
                    "day": "2026-12-03",
                    "coverage": "unavailable",
                    "summary": {"pfd_km": None},
                    "hours": [_make_hour("2026-12-03", 10, status="unavailable")],
                },
            ],
        },
    )

    # CH1 run 1200 covers both regions on 2026-12-02.
    gen_ch1_12, _ = _write_generation(
        stage_root,
        model="icon-ch1",
        run="20261201_1200",
        init_time="2026-12-01T12:00:00Z",
        issued_at="2026-12-01T15:00:00+00:00",
        regions_payloads={
            "region_a": [
                {
                    "day": "2026-12-02",
                    "coverage": "full",
                    "summary": {"pfd_km": 55},
                    "hours": [
                        _make_hour("2026-12-02", 12, status="blue", climb=2.1, top_m=1800, ceiling_pg=1650, band_base_m=900, updraft_ms=[3.1]),
                    ],
                }
            ],
            "region_b": [
                {
                    "day": "2026-12-02",
                    "coverage": "full",
                    "summary": {"pfd_km": 0},
                    "hours": [_make_hour("2026-12-02", 12, status="no_thermals", climb=0.0)],
                }
            ],
        },
    )

    staged_index = {
        "schema_version": 1,
        "models": {
            "icon-ch1": {
                "2026-12-02": {
                    "region_a": {
                        "coverage": "full",
                        "run": "20261201_1200",
                        "issued_at": "2026-12-01T15:00:00+00:00",
                        "forecast": f"icon-ch1/20261201_1200/{gen_ch1_12}/region_a.json",
                    },
                    "region_b": {
                        "coverage": "full",
                        "run": "20261201_1200",
                        "issued_at": "2026-12-01T15:00:00+00:00",
                        "forecast": f"icon-ch1/20261201_1200/{gen_ch1_12}/region_b.json",
                    },
                }
            },
            "icon-ch2": {
                "2026-12-01": {
                    "region_a": {
                        "coverage": "full",
                        "run": "20261201_0000",
                        "issued_at": "2026-12-01T03:30:00+00:00",
                        "forecast": f"icon-ch2/20261201_0000/{gen_ch2_00}/region_a.json",
                    },
                    "region_b": {
                        "coverage": "full",
                        "run": "20261201_0600",
                        "issued_at": "2026-12-01T09:40:00+00:00",
                        "forecast": f"icon-ch2/20261201_0600/{gen_ch2_06}/region_b.json",
                    },
                },
                "2026-12-02": {
                    "region_a": {
                        "coverage": "partial",
                        "run": "20261201_0600",
                        "issued_at": "2026-12-01T09:40:00+00:00",
                        "forecast": f"icon-ch2/20261201_0600/{gen_ch2_06}/region_a.json",
                    },
                    "region_b": {
                        "coverage": "partial",
                        "run": "20261201_0600",
                        "issued_at": "2026-12-01T09:40:00+00:00",
                        "forecast": f"icon-ch2/20261201_0600/{gen_ch2_06}/region_b.json",
                    },
                },
                "2026-12-03": {
                    "region_a": {
                        "coverage": "unavailable",
                        "run": "20261201_0600",
                        "issued_at": "2026-12-01T09:40:00+00:00",
                        "forecast": f"icon-ch2/20261201_0600/{gen_ch2_06}/region_a.json",
                    },
                    "region_b": {
                        "coverage": "unavailable",
                        "run": "20261201_0600",
                        "issued_at": "2026-12-01T09:40:00+00:00",
                        "forecast": f"icon-ch2/20261201_0600/{gen_ch2_06}/region_b.json",
                    },
                },
            },
        },
    }
    (stage_root / "index.json").write_bytes(
        json.dumps(staged_index, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    )


class PublishThermalTests(unittest.TestCase):
    def test_validate_and_prepare_builds_expected_bundles_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            _build_sample_stage(stage)

            fixed_now = dt.datetime(2026, 12, 1, 18, 45, 0, tzinfo=dt.timezone.utc)
            prepared = pub.validate_and_prepare(stage, published_at=fixed_now)

            self.assertEqual(set(prepared.public_index["models"].keys()), {"icon-ch1", "icon-ch2"})
            # All-unavailable 2026-12-03 is omitted from publishable day bundles.
            self.assertEqual(sorted(prepared.public_index["models"]["icon-ch2"]["days"].keys()), ["2026-12-01", "2026-12-02"])
            self.assertEqual(sorted(prepared.public_index["models"]["icon-ch1"]["days"].keys()), ["2026-12-02"])

            # Verify mixed-run day 2026-12-01 bundle matches ThermalRun contract.
            b1 = prepared.bundles[("icon-ch2", "2026-12-01")]
            b1_data = json.loads(b1.body)
            self.assertEqual(b1_data["date"], "2026-12-01")
            self.assertEqual(b1_data["hours"], [10, 11, 12])
            self.assertEqual(b1_data["runs"], ["20261201_0600", "20261201_0000"])
            self.assertEqual(b1_data["initTime"], "2026-12-01T06:00:00Z")

            reg_a = b1_data["regions"]["region_a"]
            self.assertEqual(reg_a["pfd"], 42)
            self.assertEqual(reg_a["run"], "20261201_0000")
            # Hour 10 = no_thermals, Hour 11 = absent (None), Hour 12 = cumulus 6-tuple.
            self.assertEqual(reg_a["hours"][0], [None, 0.0, None, None, None, None])
            self.assertIsNone(reg_a["hours"][1])
            self.assertEqual(reg_a["hours"][2], [2050, 1.8, 1950, 2400, [900, [1.5, 2.2, 2.9]], 2100])

            # Verify partial day 2026-12-02 omits unavailable trailing hour 12 and keeps pfd=None.
            b2 = prepared.bundles[("icon-ch2", "2026-12-02")]
            b2_data = json.loads(b2.body)
            self.assertEqual(b2_data["hours"], [11])
            self.assertIsNone(b2_data["regions"]["region_a"]["pfd"])
            self.assertEqual(b2_data["regions"]["region_a"]["coverage"], "partial")
            self.assertEqual(b2_data["regions"]["region_a"]["hours"], [[None, 0.7, None, None, [700, [1.8]], 1200]])

            # Materialize locally and verify all referenced files exist with exact SHA-256.
            out_dir = Path(tmp) / "out"
            pub.materialize_local_tree(prepared, out_dir)
            self.assertTrue((out_dir / ".htaccess").is_file())
            self.assertTrue((out_dir / "index.json").is_file())
            self.assertEqual(
                pub.sha256_file(out_dir / prepared.regions_index_rel_path),
                prepared.source_index_sha256,
            )
            for bundle in prepared.bundles.values():
                self.assertEqual(pub.sha256_file(out_dir / bundle.rel_path), bundle.sha256)

    def test_corrupt_region_checksum_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            _build_sample_stage(stage)
            # Corrupt one region file without updating manifest.json.
            target = next(stage.glob("icon-ch1/*/*/region_a.json"))
            target.write_text('{"tampered": true}\n', encoding="utf-8")
            with self.assertRaises(pub.StageValidationError):
                pub.validate_and_prepare(stage)

    def test_symlink_in_stage_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            _build_sample_stage(stage)
            target = next(stage.glob("icon-ch1/*/*/region_a.json"))
            outside = Path(tmp) / "outside.json"
            outside.write_bytes(target.read_bytes())
            target.unlink()
            os.symlink(outside, target)
            with self.assertRaises(pub.StageValidationError):
                pub.validate_and_prepare(stage)

    def test_freshness_guard_noop_upgrade_and_stale_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            _build_sample_stage(stage)
            prepared = pub.validate_and_prepare(stage)

            # Empty remote -> publish.
            self.assertEqual(pub.check_remote_freshness(prepared, None), "publish")

            # Identical source_index_sha256 and htaccess -> noop.
            self.assertEqual(
                pub.check_remote_freshness(
                    prepared,
                    prepared.public_index,
                    remote_htaccess_sha256=prepared.htaccess_sha256,
                ),
                "noop",
            )

            # Force flag overrides noop.
            self.assertEqual(
                pub.check_remote_freshness(
                    prepared,
                    prepared.public_index,
                    remote_htaccess_sha256=prepared.htaccess_sha256,
                    force=True,
                ),
                "publish",
            )

            # Remote has a newer CH2 run -> stale promotion rejected.
            newer_remote = json.loads(prepared.public_index_bytes)
            newer_remote["source_index_sha256"] = "0" * 64
            newer_remote["models"]["icon-ch2"]["generations"]["20261201_1200/" + "a" * 24] = {
                "run": "20261201_1200",
                "generation": "a" * 24,
                "init_time": "2026-12-01T12:00:00Z",
                "issued_at": "2026-12-01T15:30:00+00:00",
                "manifest": "icon-ch2/20261201_1200/" + "a" * 24 + "/manifest.json",
                "region_url_template": "icon-ch2/20261201_1200/" + "a" * 24 + "/{location_id}.json",
            }
            with self.assertRaises(pub.StalePublishError):
                pub.check_remote_freshness(prepared, newer_remote)

            # Explicit allow_rollback permits it.
            self.assertEqual(
                pub.check_remote_freshness(prepared, newer_remote, allow_rollback=True),
                "publish",
            )

            # Adding a brand-new model (remote only had icon-ch2, candidate has icon-ch1 + icon-ch2) -> publish!
            ch2_only_remote = json.loads(prepared.public_index_bytes)
            ch2_only_remote["source_index_sha256"] = "1" * 64
            del ch2_only_remote["models"]["icon-ch1"]
            self.assertEqual(pub.check_remote_freshness(prepared, ch2_only_remote), "publish")

    def test_cli_build_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            out_dir = Path(tmp) / "public"
            _build_sample_stage(stage)
            rc = pub.main([
                "--stage-root",
                str(stage),
                "--htaccess",
                str(ROOT / "deploy" / "infomaniak-thermal.htaccess"),
                "--build-only",
                str(out_dir),
            ])
            self.assertEqual(rc, 0)
            idx = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx["schema_version"], 1)
            self.assertIn("icon-ch1", idx["models"])
            self.assertIn("icon-ch2", idx["models"])

    def test_propagates_100m_band_sink_and_terrain_min(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            gen_old, _ = _write_generation(
                stage,
                model="icon-ch2",
                run="20261201_0000",
                init_time="2026-12-01T00:00:00Z",
                issued_at="2026-12-01T03:00:00+00:00",
                band_m=200,
                regions_payloads={
                    "legacy_region": [
                        {
                            "day": "2026-12-01",
                            "coverage": "full",
                            "summary": {"pfd_km": 10},
                            "hours": [_make_hour("2026-12-01", 12, climb=0.5, top_m=1500, ceiling_pg=1450, band_base_m=700, updraft_ms=[1.4, 1.7])],
                        }
                    ]
                },
            )
            gen_new, _ = _write_generation(
                stage,
                model="icon-ch2",
                run="20261201_0600",
                init_time="2026-12-01T06:00:00Z",
                issued_at="2026-12-01T09:00:00+00:00",
                band_m=100,
                terrain_min_by_region={"valley_region": 738},
                regions_payloads={
                    "valley_region": [
                        {
                            "day": "2026-12-01",
                            "coverage": "full",
                            "summary": {"pfd_km": 40},
                            "hours": [_make_hour("2026-12-01", 12, climb=1.2, top_m=2100, ceiling_pg=2050, band_base_m=700, updraft_ms=[1.3, 1.8, 2.4])],
                        }
                    ]
                },
            )
            stage_index = {
                "schema_version": 1,
                "models": {
                    "icon-ch2": {
                        "2026-12-01": {
                            "legacy_region": {
                                "coverage": "full",
                                "run": "20261201_0000",
                                "issued_at": "2026-12-01T03:00:00+00:00",
                                "forecast": f"icon-ch2/20261201_0000/{gen_old}/legacy_region.json",
                            },
                            "valley_region": {
                                "coverage": "full",
                                "run": "20261201_0600",
                                "issued_at": "2026-12-01T09:00:00+00:00",
                                "forecast": f"icon-ch2/20261201_0600/{gen_new}/valley_region.json",
                            },
                        }
                    }
                },
            }
            (stage / "index.json").write_text(json.dumps(stage_index), encoding="utf-8")
            prepared = pub.validate_and_prepare(stage)
            self.assertEqual(prepared.public_index["band_m"], 100)
            bundle = json.loads(prepared.bundles[("icon-ch2", "2026-12-01")].body)
            self.assertEqual(bundle["band_m"], 100)
            self.assertAlmostEqual(bundle["sink_ms"], 1.16)
            self.assertEqual(bundle["regions"]["valley_region"]["terrain_min_m"], 738)
            self.assertNotIn("band_m", bundle["regions"]["valley_region"])
            self.assertEqual(bundle["regions"]["legacy_region"]["band_m"], 200)
            self.assertNotIn("terrain_min_m", bundle["regions"]["legacy_region"])


if __name__ == "__main__":
    unittest.main()
