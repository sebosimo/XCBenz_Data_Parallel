#!/usr/bin/env python3
"""Validate staged thermal forecasts, build compact day bundles, and publish to Infomaniak.

Publishes into ``<INFOMANIAK_DATA_ROOT>/thermal/v1/`` (sibling of ``web_exports/``)
using an independent remote lock, content-addressed immutable day bundles and
generations, pre-promotion remote checksum verification, atomic ``index.json``
promotion, and grace-window pruning.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


EXIT_DATA_ERROR = 65  # EX_DATAERR: corrupt/invalid local stage (non-retryable)
EXIT_STALE_ERROR = 66  # Stale promotion rejected against newer remote index

SCHEMA_VERSION = 1
ALLOWED_MODELS = ("icon-ch1", "icon-ch2")
RUN_ID_RE = re.compile(r"^[0-9]{8}_[0-9]{4}$")
GENERATION_ID_RE = re.compile(r"^[0-9a-f]{24}$")
LOCATION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
COVERAGE_VALUES = ("unavailable", "partial", "full")

DEFAULT_HTACCESS_CONTENT = """Options -Indexes

<IfModule mod_setenvif.c>
  SetEnvIf Request_URI "^/thermal/v1/index\\.json(?:\\.br)?$" xcbenz_thermal_index=1
  SetEnvIf Request_URI "^/thermal/v1/(?:days|icon-ch[12])/" xcbenz_thermal_immutable=1
  SetEnvIf Request_URI "^/thermal/v1/regions-index\\.[0-9a-f]{16}\\.json(?:\\.br)?$" xcbenz_thermal_immutable=1
</IfModule>

<IfModule mod_headers.c>
  <FilesMatch "\\.json(?:\\.br)?$">
    Header set Cache-Control "public, max-age=31536000, immutable" env=xcbenz_thermal_immutable
    Header set Cache-Control "no-cache, must-revalidate" env=xcbenz_thermal_index
  </FilesMatch>
</IfModule>
"""


class StageValidationError(ValueError):
    """Raised when the local staged thermal directory fails validation."""


class StalePublishError(RuntimeError):
    """Raised when attempting to overwrite a newer remote thermal index."""


def _reject_json_constant(token: str) -> Any:
    raise StageValidationError(f"non-finite JSON constant not allowed: {token}")


def _loads_strict(raw: bytes | str) -> Any:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_constant=_reject_json_constant)


def _dumps_canonical(obj: Any) -> bytes:
    return (
        json.dumps(obj, allow_nan=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        + b"\n"
    )


def _dumps_compact(obj: Any) -> bytes:
    return json.dumps(obj, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_regular_file(path: Path, root: Path, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise StageValidationError(f"{label} is missing or not a regular file: {path}")
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise StageValidationError(f"{label} escapes stage root: {path}") from exc


def _parse_iso_utc(value: str, label: str) -> dt.datetime:
    if not isinstance(value, str):
        raise StageValidationError(f"{label} must be an ISO-8601 string")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StageValidationError(f"invalid ISO-8601 timestamp for {label}: {value!r}") from exc
    if parsed.utcoffset() is None:
        raise StageValidationError(f"{label} lacks timezone offset: {value!r}")
    return parsed.astimezone(dt.timezone.utc)


def _validate_date(value: str) -> str:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise StageValidationError(f"invalid ISO date: {value!r}")
    if dt.date.fromisoformat(value).isoformat() != value:
        raise StageValidationError(f"non-canonical ISO date: {value!r}")
    return value


def _parse_forecast_relpath(relpath: str, expected_model: str, expected_location: str) -> tuple[str, str, str]:
    if not isinstance(relpath, str):
        raise StageValidationError(f"forecast path must be a string: {relpath!r}")
    parts = relpath.split("/")
    if len(parts) != 4 or any(part in ("", ".", "..") for part in parts):
        raise StageValidationError(f"malformed forecast path: {relpath!r}")
    model, run, generation, filename = parts
    if model != expected_model or model not in ALLOWED_MODELS:
        raise StageValidationError(f"forecast model mismatch in {relpath!r}")
    if not RUN_ID_RE.fullmatch(run):
        raise StageValidationError(f"invalid run ID in {relpath!r}")
    if not GENERATION_ID_RE.fullmatch(generation):
        raise StageValidationError(f"invalid generation ID in {relpath!r}")
    if filename != f"{expected_location}.json":
        raise StageValidationError(f"forecast filename mismatch in {relpath!r} (expected {expected_location}.json)")
    return model, run, generation


@dataclass(frozen=True)
class ValidatedGeneration:
    model: str
    run: str
    generation: str
    rel_dir: str
    local_dir: Path
    manifest_sha256: str
    init_time: str
    issued_at: str
    solver: str | None
    region_hashes: dict[str, str]


@dataclass(frozen=True)
class BuiltBundle:
    model: str
    day: str
    rel_path: str
    sha256: str
    body: bytes
    hours: list[int]
    runs: list[str]
    latest_run: str
    init_time: str
    issued_at: str
    coverage: dict[str, int]


@dataclass(frozen=True)
class PreparedPublish:
    source_index_sha256: str
    source_index_bytes: bytes
    regions_index_rel_path: str
    generations: dict[tuple[str, str, str], ValidatedGeneration]
    bundles: dict[tuple[str, str], BuiltBundle]
    public_index: dict[str, Any]
    public_index_bytes: bytes
    htaccess_bytes: bytes
    htaccess_sha256: str


def _hour_utc_from_record(hour_record: dict[str, Any]) -> int:
    if isinstance(hour_record.get("hour_utc"), int):
        return int(hour_record["hour_utc"])
    valid_time = hour_record.get("valid_time")
    if isinstance(valid_time, str) and len(valid_time) >= 13:
        parsed = _parse_iso_utc(valid_time, "hour.valid_time")
        return parsed.hour
    raise StageValidationError(f"hour entry lacks hour_utc and valid_time: {hour_record!r}")


def _encode_thermal_hour(hour_record: dict[str, Any]) -> list[Any] | None:
    if hour_record.get("status") == "unavailable":
        return None
    band_base = hour_record.get("band_base_m")
    updraft = hour_record.get("updraft_ms")
    profile = [band_base, updraft] if (band_base is not None and updraft) else None
    return [
        hour_record.get("cu_base_m"),
        hour_record.get("climb_paraglider_ms"),
        hour_record.get("ceiling_paraglider_m"),
        hour_record.get("cu_top_m"),
        profile,
        hour_record.get("top_m"),
    ]


def validate_and_prepare(
    stage_root: Path,
    *,
    htaccess_bytes: bytes | None = None,
    published_at: dt.datetime | None = None,
) -> PreparedPublish:
    """Validate staged ``index.json`` and all referenced generations, then build public artifacts."""
    if not stage_root.is_dir():
        raise StageValidationError(f"stage root does not exist: {stage_root}")
    index_path = stage_root / "index.json"
    _ensure_regular_file(index_path, stage_root, "stage index.json")
    source_index_bytes = index_path.read_bytes()
    source_index_sha256 = sha256_bytes(source_index_bytes)
    try:
        staged_index = _loads_strict(source_index_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StageValidationError(f"invalid JSON in stage index.json: {exc}") from exc

    if not isinstance(staged_index, dict) or staged_index.get("schema_version") != SCHEMA_VERSION:
        raise StageValidationError("stage index.json has missing or unsupported schema_version")
    raw_models = staged_index.get("models")
    if not isinstance(raw_models, dict) or not raw_models:
        raise StageValidationError("stage index.json contains no models")

    # 1. Discover and validate every generation referenced by index.json.
    referenced_gens: dict[tuple[str, str, str], set[str]] = collections.defaultdict(set)
    for model, model_days in raw_models.items():
        if model not in ALLOWED_MODELS or not isinstance(model_days, dict):
            raise StageValidationError(f"invalid model entry in stage index: {model!r}")
        for day, day_regions in model_days.items():
            _validate_date(day)
            if not isinstance(day_regions, dict) or not day_regions:
                raise StageValidationError(f"empty or invalid day entry {model}/{day}")
            for location_id, entry in day_regions.items():
                if not isinstance(location_id, str) or not LOCATION_ID_RE.fullmatch(location_id):
                    raise StageValidationError(f"invalid location_id: {location_id!r}")
                if not isinstance(entry, dict):
                    raise StageValidationError(f"invalid region index entry {model}/{day}/{location_id}")
                cov = entry.get("coverage")
                if cov not in COVERAGE_VALUES:
                    raise StageValidationError(f"invalid coverage {cov!r} for {model}/{day}/{location_id}")
                rel_forecast = entry.get("forecast")
                m_part, run, gen = _parse_forecast_relpath(rel_forecast, model, location_id)
                if entry.get("run") != run:
                    raise StageValidationError(f"run mismatch in index for {model}/{day}/{location_id}")
                _parse_iso_utc(entry.get("issued_at"), f"index issued_at {model}/{day}/{location_id}")
                referenced_gens[(m_part, run, gen)].add(location_id)

    if not referenced_gens:
        raise StageValidationError("stage index.json references zero generations")

    validated_gens: dict[tuple[str, str, str], ValidatedGeneration] = {}
    for (model, run, gen), ref_locations in sorted(referenced_gens.items()):
        gen_dir = stage_root / model / run / gen
        if gen_dir.is_symlink() or not gen_dir.is_dir():
            raise StageValidationError(f"referenced generation directory missing: {gen_dir}")
        manifest_path = gen_dir / "manifest.json"
        _ensure_regular_file(manifest_path, stage_root, f"manifest for {model}/{run}/{gen}")
        manifest_bytes = manifest_path.read_bytes()
        manifest_sha = sha256_bytes(manifest_bytes)
        if manifest_sha[:24] != gen:
            raise StageValidationError(
                f"manifest checksum prefix mismatch for {model}/{run}/{gen}: got {manifest_sha[:24]}"
            )
        try:
            manifest = _loads_strict(manifest_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StageValidationError(f"invalid JSON in manifest {manifest_path}: {exc}") from exc

        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise StageValidationError(f"unsupported manifest schema_version in {manifest_path}")
        provenance = manifest.get("provenance")
        if not isinstance(provenance, dict):
            raise StageValidationError(f"missing provenance in {manifest_path}")
        if provenance.get("model") != model or provenance.get("run") != run:
            raise StageValidationError(f"provenance identity mismatch in {manifest_path}")
        init_time = provenance.get("init_time")
        issued_at = provenance.get("issued_at")
        _parse_iso_utc(init_time, f"{model}/{run}/{gen} init_time")
        _parse_iso_utc(issued_at, f"{model}/{run}/{gen} issued_at")

        manifest_regions = manifest.get("regions")
        if not isinstance(manifest_regions, dict) or not manifest_regions:
            raise StageValidationError(f"manifest has no regions: {manifest_path}")
        missing_refs = ref_locations - set(manifest_regions.keys())
        if missing_refs:
            raise StageValidationError(
                f"index references locations absent from manifest {model}/{run}/{gen}: {sorted(missing_refs)[:5]}"
            )

        region_hashes: dict[str, str] = {}
        for loc_id, loc_meta in manifest_regions.items():
            if not isinstance(loc_id, str) or not LOCATION_ID_RE.fullmatch(loc_id):
                raise StageValidationError(f"invalid region ID {loc_id!r} in {manifest_path}")
            expected_sha = loc_meta.get("sha256") if isinstance(loc_meta, dict) else None
            if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
                raise StageValidationError(f"invalid sha256 for {loc_id} in {manifest_path}")
            region_file = gen_dir / f"{loc_id}.json"
            _ensure_regular_file(region_file, stage_root, f"region forecast {model}/{run}/{gen}/{loc_id}")
            actual_sha = sha256_file(region_file)
            if actual_sha != expected_sha:
                raise StageValidationError(
                    f"checksum mismatch for {model}/{run}/{gen}/{loc_id}.json: expected {expected_sha}, got {actual_sha}"
                )
            region_hashes[loc_id] = expected_sha

        validated_gens[(model, run, gen)] = ValidatedGeneration(
            model=model,
            run=run,
            generation=gen,
            rel_dir=f"{model}/{run}/{gen}",
            local_dir=gen_dir,
            manifest_sha256=manifest_sha,
            init_time=init_time,
            issued_at=issued_at,
            solver=provenance.get("solver"),
            region_hashes=region_hashes,
        )

    # 2. Load parsed region JSONs once per referenced (model, run, gen, location_id) and build compact day bundles.
    region_cache: dict[
        tuple[str, str, str, str],
        tuple[int, float | None, int | None, dict[str, dict[str, Any]]],
    ] = {}

    def get_region_day(
        model: str, run: str, gen: str, location_id: str, day: str
    ) -> tuple[int, float | None, int | None, dict[str, Any]]:
        cache_key = (model, run, gen, location_id)
        cached = region_cache.get(cache_key)
        if cached is None:
            path = stage_root / model / run / gen / f"{location_id}.json"
            payload = _loads_strict(path.read_bytes())
            if payload.get("location_id") != location_id or payload.get("model") != model:
                raise StageValidationError(f"region payload identity mismatch in {path}")
            raw_band_m = payload.get("band_m", 200)
            if not isinstance(raw_band_m, int) or isinstance(raw_band_m, bool) or raw_band_m <= 0:
                raise StageValidationError(f"invalid band_m in {path}: {raw_band_m!r}")
            raw_sink = payload.get("sink_ms")
            sink_pg: float | None = None
            if isinstance(raw_sink, dict) and isinstance(raw_sink.get("paraglider"), (int, float)):
                sink_pg = float(raw_sink["paraglider"])
            raw_terrain_min = payload.get("terrain_min_m")
            terrain_min_m: int | None = None
            if raw_terrain_min is not None:
                if not isinstance(raw_terrain_min, (int, float)) or isinstance(raw_terrain_min, bool):
                    raise StageValidationError(f"invalid terrain_min_m in {path}: {raw_terrain_min!r}")
                terrain_min_m = int(round(float(raw_terrain_min)))
            days_map = {d["day"]: d for d in payload.get("days", []) if isinstance(d, dict) and "day" in d}
            cached = (raw_band_m, sink_pg, terrain_min_m, days_map)
            region_cache[cache_key] = cached
        reg_band_m, sink_pg, terrain_min_m, days_map = cached
        if day not in days_map:
            raise StageValidationError(f"day {day} missing in {model}/{run}/{gen}/{location_id}.json")
        return reg_band_m, sink_pg, terrain_min_m, days_map[day]

    bundles: dict[tuple[str, str], BuiltBundle] = {}
    public_models: dict[str, Any] = {}
    index_band_m = 200
    newest_index_rank: tuple[str, dt.datetime, str] | None = None

    for model in sorted(raw_models.keys()):
        model_days = raw_models[model]
        public_days: dict[str, Any] = {}
        model_gens_used: dict[str, dict[str, Any]] = {}

        for day in sorted(model_days.keys()):
            day_entries = model_days[day]
            coverage_counts = {"full": 0, "partial": 0, "unavailable": 0}
            for entry in day_entries.values():
                coverage_counts[entry["coverage"]] += 1

            # Skip days that have zero evaluated regions (e.g. a brand-new model starting after sunset).
            if coverage_counts["full"] == 0 and coverage_counts["partial"] == 0:
                continue

            evaluated_hours_union: set[int] = set()
            all_hours_union: set[int] = set()
            per_region_raw: dict[
                str,
                tuple[str, str, str, int, float | None, int | None, dict[str, Any], dict[int, dict[str, Any]]],
            ] = {}
            distinct_runs: set[str] = set()
            newest_rank: tuple[str, dt.datetime, str] | None = None
            newest_meta: tuple[str, str, str, str, int, float | None] | None = None

            for location_id in sorted(day_entries.keys()):
                entry = day_entries[location_id]
                _, run, gen = _parse_forecast_relpath(entry["forecast"], model, location_id)
                gen_info = validated_gens[(model, run, gen)]
                distinct_runs.add(run)
                issued_dt = _parse_iso_utc(gen_info.issued_at, "issued_at")
                rank = (run, issued_dt, gen)

                gen_key = f"{run}/{gen}"
                if gen_key not in model_gens_used:
                    model_gens_used[gen_key] = {
                        "run": run,
                        "generation": gen,
                        "init_time": gen_info.init_time,
                        "issued_at": gen_info.issued_at,
                        "solver": gen_info.solver,
                        "manifest": f"{model}/{run}/{gen}/manifest.json",
                        "region_url_template": f"{model}/{run}/{gen}/{{location_id}}.json",
                    }

                reg_band_m, sink_pg, terrain_min_m, day_obj = get_region_day(model, run, gen, location_id, day)
                if newest_rank is None or rank > newest_rank:
                    newest_rank = rank
                    newest_meta = (run, gen_info.init_time, gen_info.issued_at, gen, reg_band_m, sink_pg)
                if newest_index_rank is None or rank > newest_index_rank:
                    newest_index_rank = rank
                    index_band_m = reg_band_m
                hour_by_utc: dict[int, dict[str, Any]] = {}
                for hrec in day_obj.get("hours", []):
                    hr = _hour_utc_from_record(hrec)
                    hour_by_utc[hr] = hrec
                    all_hours_union.add(hr)
                    if hrec.get("status") != "unavailable":
                        evaluated_hours_union.add(hr)
                per_region_raw[location_id] = (
                    entry["coverage"],
                    run,
                    gen,
                    reg_band_m,
                    sink_pg,
                    terrain_min_m,
                    day_obj,
                    hour_by_utc,
                )

            assert newest_meta is not None
            latest_run, newest_init_time, newest_issued_at, newest_gen, day_band_m, day_sink_pg = newest_meta

            day_hours = sorted(evaluated_hours_union or all_hours_union)
            bundle_regions: dict[str, Any] = {}
            for location_id, (
                cov,
                run,
                gen,
                reg_band_m,
                _sink_pg,
                terrain_min_m,
                day_obj,
                hour_by_utc,
            ) in per_region_raw.items():
                summary = day_obj.get("summary") or {}
                pfd = summary.get("pfd_km") if cov == "full" else None
                aligned_hours = [
                    _encode_thermal_hour(hour_by_utc[hr]) if hr in hour_by_utc else None
                    for hr in day_hours
                ]
                region_entry: dict[str, Any] = {
                    "pfd": pfd,
                    "coverage": cov,
                    "run": run,
                    "gen": gen,
                    "hours": aligned_hours,
                }
                if reg_band_m != day_band_m:
                    region_entry["band_m"] = reg_band_m
                if terrain_min_m is not None:
                    region_entry["terrain_min_m"] = terrain_min_m
                bundle_regions[location_id] = region_entry

            sorted_runs = sorted(distinct_runs, reverse=True)
            bundle_obj: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "model": model,
                "date": day,
                "band_m": day_band_m,
                "initTime": newest_init_time,
                "generation": newest_gen,
                "runs": sorted_runs,
                "issued_at": newest_issued_at,
                "coverage": coverage_counts,
                "hours": day_hours,
                "regions": bundle_regions,
            }
            if day_sink_pg is not None:
                bundle_obj["sink_ms"] = day_sink_pg
            bundle_bytes = _dumps_compact(bundle_obj)
            bundle_sha = sha256_bytes(bundle_bytes)
            rel_bundle_path = f"days/{model}/{day}.{bundle_sha[:16]}.json"

            bundles[(model, day)] = BuiltBundle(
                model=model,
                day=day,
                rel_path=rel_bundle_path,
                sha256=bundle_sha,
                body=bundle_bytes,
                hours=day_hours,
                runs=sorted_runs,
                latest_run=latest_run,
                init_time=newest_init_time,
                issued_at=newest_issued_at,
                coverage=coverage_counts,
            )
            public_days[day] = {
                "bundle": rel_bundle_path,
                "sha256": bundle_sha,
                "bytes": len(bundle_bytes),
                "hours": day_hours,
                "runs": sorted_runs,
                "latest_run": latest_run,
                "init_time": newest_init_time,
                "issued_at": newest_issued_at,
                "coverage": coverage_counts,
            }

        if public_days:
            public_models[model] = {
                "days": public_days,
                "generations": dict(sorted(model_gens_used.items(), reverse=True)),
            }

    if not public_models:
        raise StageValidationError("no publishable forecast days with full or partial coverage")

    now_utc = (published_at or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    published_at_iso = now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    regions_index_rel_path = f"regions-index.{source_index_sha256[:16]}.json"

    public_index = {
        "schema_version": SCHEMA_VERSION,
        "published_at": published_at_iso,
        "source_index_sha256": source_index_sha256,
        "band_m": index_band_m,
        "regions_index": regions_index_rel_path,
        "models": public_models,
    }
    public_index_bytes = _dumps_canonical(public_index)

    final_htaccess = (
        htaccess_bytes if htaccess_bytes is not None else DEFAULT_HTACCESS_CONTENT.encode("utf-8")
    )
    # Keep only validated generations actually referenced by publishable models/days.
    used_gen_keys = {
        (model, g["run"], g["generation"])
        for model, mdata in public_models.items()
        for g in mdata["generations"].values()
    }
    used_generations = {k: v for k, v in validated_gens.items() if k in used_gen_keys}

    return PreparedPublish(
        source_index_sha256=source_index_sha256,
        source_index_bytes=source_index_bytes,
        regions_index_rel_path=regions_index_rel_path,
        generations=used_generations,
        bundles=bundles,
        public_index=public_index,
        public_index_bytes=public_index_bytes,
        htaccess_bytes=final_htaccess,
        htaccess_sha256=sha256_bytes(final_htaccess),
    )


def _model_freshness_watermarks(public_index: dict[str, Any]) -> dict[str, tuple[str, dt.datetime]]:
    """Return ``{model: (max_run, max_issued_at)}`` across all generations in a public index."""
    watermarks: dict[str, tuple[str, dt.datetime]] = {}
    for model, mdata in (public_index.get("models") or {}).items():
        if not isinstance(mdata, dict):
            continue
        best: tuple[str, dt.datetime] | None = None
        for gdata in (mdata.get("generations") or {}).values():
            if not isinstance(gdata, dict):
                continue
            run = gdata.get("run")
            issued_raw = gdata.get("issued_at")
            if isinstance(run, str) and isinstance(issued_raw, str):
                pair = (run, _parse_iso_utc(issued_raw, f"remote {model} issued_at"))
                if best is None or pair > best:
                    best = pair
        if best is not None:
            watermarks[model] = best
    return watermarks


def check_remote_freshness(
    candidate: PreparedPublish,
    remote_index: dict[str, Any] | None,
    *,
    remote_htaccess_sha256: str | None = None,
    force: bool = False,
    allow_rollback: bool = False,
) -> str:
    """Return ``'noop'`` or ``'publish'``; raise ``StalePublishError`` if candidate is stale."""
    if remote_index is None:
        return "publish"
    if (
        not force
        and remote_index.get("source_index_sha256") == candidate.source_index_sha256
        and (remote_htaccess_sha256 is None or remote_htaccess_sha256 == candidate.htaccess_sha256)
    ):
        return "noop"
    if allow_rollback:
        return "publish"

    remote_wm = _model_freshness_watermarks(remote_index)
    cand_wm = _model_freshness_watermarks(candidate.public_index)

    # Reject if any model present in remote is strictly older in candidate, or if remote
    # has a model that disappeared completely while candidate adds nothing newer.
    regressed_models: list[str] = []
    for model, r_pair in remote_wm.items():
        c_pair = cand_wm.get(model)
        if c_pair is None or c_pair < r_pair:
            regressed_models.append(
                f"{model} (remote={r_pair[0]}/{r_pair[1].isoformat()} vs candidate={c_pair})"
            )
    if regressed_models:
        raise StalePublishError(
            "refusing stale thermal index promotion; regressions: " + ", ".join(regressed_models)
        )
    return "publish"


def materialize_local_tree(prepared: PreparedPublish, out_dir: Path) -> None:
    """Write the complete ``thermal/v1`` tree locally (for inspection or testing)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".htaccess").write_bytes(prepared.htaccess_bytes)
    for gen in prepared.generations.values():
        dst = out_dir / gen.rel_dir
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(gen.local_dir, dst)
    for bundle in prepared.bundles.values():
        dst = out_dir / bundle.rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(bundle.body)
    (out_dir / prepared.regions_index_rel_path).write_bytes(prepared.source_index_bytes)
    (out_dir / "index.json").write_bytes(prepared.public_index_bytes)


class InfomaniakSSHPublisher:
    """SSH + rsync publisher targeting ``<remote_root>/thermal/v1`` on Infomaniak."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        key_path: Path,
        known_hosts_path: Path,
        remote_root: str,
        remote_subdir: str = "thermal/v1",
        lock_wait_seconds: int = 180,
        lock_lease_seconds: int = 300,
        prune_grace_seconds: int = 7200,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.key_path = key_path
        self.known_hosts_path = known_hosts_path
        self.remote_root = remote_root.rstrip("/")
        self.remote_subdir = remote_subdir.strip("/")
        self.remote_target_dir = f"{self.remote_root}/{self.remote_subdir}"
        self.remote_lock = f"{self.remote_root}/.xcbenz_thermal_v1_publish.lock"
        self.remote_lock_guard = f"{self.remote_root}/.xcbenz_thermal_v1_publish.lock.guard"
        self.lock_wait_seconds = lock_wait_seconds
        self.lock_lease_seconds = lock_lease_seconds
        self.prune_grace_seconds = prune_grace_seconds
        self.lock_id = f"thermal-{int(time.time())}-{os.getpid()}-{socket.gethostname()}"
        self._lock_held = False

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.host}"

    def _ssh_base(self) -> list[str]:
        return [
            "ssh",
            "-i",
            str(self.key_path),
            "-p",
            str(self.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self.known_hosts_path}",
            "-o",
            "ConnectTimeout=20",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
        ]

    def _rsync_ssh_cmd(self) -> str:
        return " ".join(shlex.quote(arg) for arg in self._ssh_base())

    def _run_ssh(self, remote_cmd: str, *, stdin_data: bytes | None = None, timeout: int = 120) -> str:
        cmd = [*self._ssh_base(), self.ssh_target, remote_cmd]
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            stdout = proc.stdout.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"SSH command failed (rc={proc.returncode}): stderr={stderr[-1500:]} stdout={stdout[-500:]}"
            )
        return proc.stdout.decode("utf-8", errors="replace")

    def _run_rsync(self, src: str, remote_dst: str, *, delete: bool = False, timeout: int = 300) -> None:
        cmd = [
            "rsync",
            "-az",
            "--no-owner",
            "--no-group",
            "--chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r",
            "-e",
            self._rsync_ssh_cmd(),
        ]
        if delete:
            cmd.append("--delete")
        cmd.extend([src, f"{self.ssh_target}:{remote_dst}"])
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"rsync to {remote_dst} failed (rc={proc.returncode}): {stderr[-1500:]}")

    def acquire_lock(self) -> None:
        script = f"""
set -eu
mkdir -p {shlex.quote(self.remote_root)} {shlex.quote(self.remote_target_dir)}
exec 9>{shlex.quote(self.remote_lock_guard)}
deadline=$(($(date +%s) + {self.lock_wait_seconds}))
while true; do
  now=$(date +%s)
  flock -w 30 9
  if mkdir {shlex.quote(self.remote_lock)} 2>/dev/null; then
    printf '%s\\n' {shlex.quote(self.lock_id)} > {shlex.quote(self.remote_lock)}/owner
    printf '%s\\n' "$now" > {shlex.quote(self.remote_lock)}/acquired_at_epoch
    printf '%s\\n' {self.lock_lease_seconds} > {shlex.quote(self.remote_lock)}/lease_seconds
    flock -u 9
    exit 0
  fi
  acq=$(cat {shlex.quote(self.remote_lock)}/acquired_at_epoch 2>/dev/null || echo 0)
  lease=$(cat {shlex.quote(self.remote_lock)}/lease_seconds 2>/dev/null || echo {self.lock_lease_seconds})
  case "$acq" in ''|*[!0-9]*) acq=0 ;; esac
  case "$lease" in ''|*[!0-9]*) lease={self.lock_lease_seconds} ;; esac
  if [ "$acq" -gt 0 ] && [ "$now" -gt $((acq + lease + 30)) ]; then
    rm -rf {shlex.quote(self.remote_lock)}
    flock -u 9
    continue
  fi
  if [ "$now" -ge "$deadline" ]; then
    flock -u 9
    echo "Timed out waiting for thermal publish lock" >&2
    exit 42
  fi
  flock -u 9
  sleep 3
done
"""
        self._run_ssh(script, timeout=self.lock_wait_seconds + 60)
        self._lock_held = True

    def release_lock(self) -> None:
        if not self._lock_held:
            return
        script = f"""
set -eu
exec 9>{shlex.quote(self.remote_lock_guard)}
flock -w 30 9
owner=$(cat {shlex.quote(self.remote_lock)}/owner 2>/dev/null || true)
if [ -d {shlex.quote(self.remote_lock)} ] && [ "$owner" = {shlex.quote(self.lock_id)} ]; then
  rm -rf {shlex.quote(self.remote_lock)}
fi
flock -u 9
"""
        try:
            self._run_ssh(script, timeout=60)
        finally:
            self._lock_held = False

    def inspect_remote(self, prepared: PreparedPublish) -> dict[str, Any]:
        """Inspect remote index, .htaccess, and which immutable objects already exist with valid hashes."""
        probe_payload = {
            "target_dir": self.remote_target_dir,
            "generations": {
                gen.rel_dir: {
                    "manifest_sha256": gen.manifest_sha256,
                    "region_count": len(gen.region_hashes),
                }
                for gen in prepared.generations.values()
            },
            "files": {
                **{b.rel_path: b.sha256 for b in prepared.bundles.values()},
                prepared.regions_index_rel_path: prepared.source_index_sha256,
            },
        }
        remote_py = r"""
import hashlib, json, os, sys

def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            c = f.read(1048576)
            if not c:
                break
            h.update(c)
    return h.hexdigest()

req = json.loads(sys.stdin.read())
root = req["target_dir"]
os.makedirs(root, exist_ok=True)
for sub in ("days/icon-ch1", "days/icon-ch2", "icon-ch1", "icon-ch2"):
    os.makedirs(os.path.join(root, sub), mode=0o755, exist_ok=True)

index_path = os.path.join(root, "index.json")
remote_index = None
if os.path.isfile(index_path):
    with open(index_path, "rb") as f:
        remote_index = json.loads(f.read().decode("utf-8"))

htaccess_path = os.path.join(root, ".htaccess")
htaccess_sha = sha256_file(htaccess_path) if os.path.isfile(htaccess_path) else None

existing_gens = []
for rel_dir, meta in req["generations"].items():
    gdir = os.path.join(root, rel_dir)
    mpath = os.path.join(gdir, "manifest.json")
    if os.path.isfile(mpath) and sha256_file(mpath) == meta["manifest_sha256"]:
        # Also verify every region json listed in manifest exists.
        with open(mpath, "rb") as f:
            mdata = json.loads(f.read().decode("utf-8"))
        regions = mdata.get("regions") or {}
        if len(regions) == meta["region_count"] and all(
            os.path.isfile(os.path.join(gdir, loc + ".json")) for loc in regions
        ):
            existing_gens.append(rel_dir)

existing_files = []
for rel_path, expected_sha in req["files"].items():
    fpath = os.path.join(root, rel_path)
    if os.path.isfile(fpath) and sha256_file(fpath) == expected_sha:
        existing_files.append(rel_path)

print(json.dumps({
    "remote_index": remote_index,
    "htaccess_sha256": htaccess_sha,
    "existing_generations": existing_gens,
    "existing_files": existing_files,
}))
"""
        out = self._run_ssh(
            f"python3 -c {shlex.quote(remote_py)}",
            stdin_data=json.dumps(probe_payload).encode("utf-8"),
            timeout=120,
        )
        return json.loads(out)

    def publish(
        self,
        prepared: PreparedPublish,
        *,
        force: bool = False,
        allow_rollback: bool = False,
    ) -> dict[str, Any]:
        pid_tag = f"{int(time.time())}-{os.getpid()}"
        self.acquire_lock()
        try:
            remote_state = self.inspect_remote(prepared)
            decision = check_remote_freshness(
                prepared,
                remote_state.get("remote_index"),
                remote_htaccess_sha256=remote_state.get("htaccess_sha256"),
                force=force,
                allow_rollback=allow_rollback,
            )
            if decision == "noop":
                return {
                    "action": "noop",
                    "source_index_sha256": prepared.source_index_sha256,
                    "uploaded_generations": 0,
                    "uploaded_bundles": 0,
                    "pruned": [],
                }

            existing_gens = set(remote_state.get("existing_generations") or [])
            existing_files = set(remote_state.get("existing_files") or [])

            with tempfile.TemporaryDirectory(prefix="xcbenz-thermal-pub-") as tmp_root:
                tmp_path = Path(tmp_root)

                # 1. Upload .htaccess if needed (via atomic temp + mv).
                if remote_state.get("htaccess_sha256") != prepared.htaccess_sha256:
                    ht_local = tmp_path / ".htaccess"
                    ht_local.write_bytes(prepared.htaccess_bytes)
                    ht_local.chmod(0o644)
                    ht_remote_tmp = f"{self.remote_target_dir}/.htaccess.tmp.{pid_tag}"
                    self._run_rsync(str(ht_local), ht_remote_tmp)
                    self._run_ssh(
                        f"set -eu; chmod 0644 {shlex.quote(ht_remote_tmp)}; "
                        f"mv -f {shlex.quote(ht_remote_tmp)} {shlex.quote(self.remote_target_dir + '/.htaccess')}"
                    )

                # 2. Upload missing immutable generations into temp dir then atomically mv into place.
                uploaded_gens: list[str] = []
                for gen in prepared.generations.values():
                    if gen.rel_dir in existing_gens:
                        continue
                    remote_run_dir = f"{self.remote_target_dir}/{gen.model}/{gen.run}"
                    remote_tmp_dir = f"{remote_run_dir}/.tmp-{gen.generation}-{pid_tag}"
                    remote_final_dir = f"{remote_run_dir}/{gen.generation}"
                    self._run_ssh(f"set -eu; mkdir -p {shlex.quote(remote_tmp_dir)}")
                    self._run_rsync(f"{gen.local_dir}/", f"{remote_tmp_dir}/", delete=True, timeout=600)
                    # Atomically place generation (handle concurrent/partial leftover cleanly).
                    place_script = f"""
set -eu
if [ -d {shlex.quote(remote_final_dir)} ]; then
  rm -rf {shlex.quote(remote_tmp_dir)}
else
  chmod 0755 {shlex.quote(remote_tmp_dir)}
  mv {shlex.quote(remote_tmp_dir)} {shlex.quote(remote_final_dir)}
fi
"""
                    self._run_ssh(place_script)
                    uploaded_gens.append(gen.rel_dir)

                # 3. Upload missing day bundles and regions-index into a temp staging dir, then move atomically.
                uploaded_files: list[str] = []
                to_upload: list[tuple[str, bytes]] = []
                for bundle in prepared.bundles.values():
                    if bundle.rel_path not in existing_files:
                        to_upload.append((bundle.rel_path, bundle.body))
                if prepared.regions_index_rel_path not in existing_files:
                    to_upload.append((prepared.regions_index_rel_path, prepared.source_index_bytes))

                if to_upload:
                    local_stage = tmp_path / "files"
                    local_stage.mkdir()
                    for rel_path, body in to_upload:
                        dst = local_stage / rel_path
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(body)
                        dst.chmod(0o644)
                        uploaded_files.append(rel_path)

                    remote_files_tmp = f"{self.remote_target_dir}/.tmp-files-{pid_tag}"
                    self._run_ssh(f"set -eu; mkdir -p {shlex.quote(remote_files_tmp)}")
                    self._run_rsync(f"{local_stage}/", f"{remote_files_tmp}/", delete=True)
                    move_py = r"""
import json, os, shutil, sys
req = json.loads(sys.stdin.read())
root = req["target_dir"]
tmp_dir = req["tmp_dir"]
for rel_path in req["rel_paths"]:
    src = os.path.join(tmp_dir, rel_path)
    dst = os.path.join(root, rel_path)
    os.makedirs(os.path.dirname(dst), mode=0o755, exist_ok=True)
    os.chmod(src, 0o644)
    os.replace(src, dst)
shutil.rmtree(tmp_dir, ignore_errors=True)
"""
                    self._run_ssh(
                        f"python3 -c {shlex.quote(move_py)}",
                        stdin_data=json.dumps(
                            {
                                "target_dir": self.remote_target_dir,
                                "tmp_dir": remote_files_tmp,
                                "rel_paths": uploaded_files,
                            }
                        ).encode("utf-8"),
                    )

                # 4. Upload candidate index.json to a temp file beside live index.json.
                idx_local = tmp_path / "index.json"
                idx_local.write_bytes(prepared.public_index_bytes)
                idx_local.chmod(0o644)
                remote_idx_tmp = f"{self.remote_target_dir}/.index.json.tmp.{pid_tag}"
                self._run_rsync(str(idx_local), remote_idx_tmp)

            # 5. Verify lock ownership, verify all referenced remote artifacts, promote index.json, and prune old artifacts.
            commit_req = {
                "target_dir": self.remote_target_dir,
                "lock_dir": self.remote_lock,
                "lock_id": self.lock_id,
                "index_tmp": remote_idx_tmp,
                "index_sha256": sha256_bytes(prepared.public_index_bytes),
                "htaccess_sha256": prepared.htaccess_sha256,
                "generations": {
                    gen.rel_dir: {
                        "manifest_sha256": gen.manifest_sha256,
                        "region_hashes": gen.region_hashes,
                        "verify_all_regions": gen.rel_dir in uploaded_gens,
                    }
                    for gen in prepared.generations.values()
                },
                "files": {
                    **{b.rel_path: b.sha256 for b in prepared.bundles.values()},
                    prepared.regions_index_rel_path: prepared.source_index_sha256,
                },
                "prune_grace_seconds": self.prune_grace_seconds,
            }
            commit_py = r"""
import hashlib, json, os, re, shutil, sys, time

def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            c = f.read(1048576)
            if not c:
                break
            h.update(c)
    return h.hexdigest()

req = json.loads(sys.stdin.read())
root = req["target_dir"]
lock_owner_path = os.path.join(req["lock_dir"], "owner")
if not os.path.isfile(lock_owner_path):
    raise SystemExit("remote thermal publish lock missing before commit")
with open(lock_owner_path, "r", encoding="utf-8") as f:
    if f.read().strip() != req["lock_id"]:
        raise SystemExit("remote thermal publish lock ownership lost before commit")

ht_path = os.path.join(root, ".htaccess")
if not os.path.isfile(ht_path) or sha256_file(ht_path) != req["htaccess_sha256"]:
    raise SystemExit("remote .htaccess verification failed")

idx_tmp = req["index_tmp"]
if not os.path.isfile(idx_tmp) or sha256_file(idx_tmp) != req["index_sha256"]:
    raise SystemExit("remote candidate index.json checksum mismatch")

# Verify all referenced immutable files (day bundles + regions-index).
for rel_path, expected_sha in req["files"].items():
    fpath = os.path.join(root, rel_path)
    if not os.path.isfile(fpath) or sha256_file(fpath) != expected_sha:
        raise SystemExit("remote file verification failed: " + rel_path)

# Verify all referenced generations.
for rel_dir, gmeta in req["generations"].items():
    gdir = os.path.join(root, rel_dir)
    mpath = os.path.join(gdir, "manifest.json")
    if not os.path.isfile(mpath) or sha256_file(mpath) != gmeta["manifest_sha256"]:
        raise SystemExit("remote generation manifest verification failed: " + rel_dir)
    for loc_id, expected_sha in gmeta["region_hashes"].items():
        rpath = os.path.join(gdir, loc_id + ".json")
        if not os.path.isfile(rpath):
            raise SystemExit("remote region file missing: " + rel_dir + "/" + loc_id)
        if gmeta["verify_all_regions"] and sha256_file(rpath) != expected_sha:
            raise SystemExit("remote region checksum mismatch: " + rel_dir + "/" + loc_id)

# Atomic index promotion.
os.chmod(idx_tmp, 0o644)
with open(idx_tmp, "r+b") as f:
    os.fsync(f.fileno())
os.replace(idx_tmp, os.path.join(root, "index.json"))

# Grace-window pruning of unreferenced old generations, day bundles, regions-index, and stale tmp files.
now = time.time()
grace = int(req["prune_grace_seconds"])
keep_gens = set(req["generations"].keys())
keep_files = set(req["files"].keys())
pruned = []

# Prune unreferenced regions-index.*.json and leftover temp files at root.
for name in os.listdir(root):
    full = os.path.join(root, name)
    is_old_regions_index = re.fullmatch(r"regions-index\.[0-9a-f]{16}\.json", name) and name not in keep_files
    is_stale_tmp = name.startswith(".tmp-") or name.startswith(".index.json.tmp.") or name.startswith(".htaccess.tmp.")
    if not (is_old_regions_index or is_stale_tmp):
        continue
    try:
        age = now - os.stat(full).st_mtime
    except OSError:
        continue
    if age >= grace:
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full, ignore_errors=True)
        else:
            try:
                os.unlink(full)
            except OSError:
                pass
        pruned.append(name)

# Prune unreferenced day bundles.
for model in ("icon-ch1", "icon-ch2"):
    ddir = os.path.join(root, "days", model)
    if not os.path.isdir(ddir):
        continue
    for name in os.listdir(ddir):
        rel = "days/" + model + "/" + name
        if rel in keep_files:
            continue
        full = os.path.join(ddir, name)
        try:
            age = now - os.stat(full).st_mtime
        except OSError:
            continue
        if age >= grace and os.path.isfile(full):
            try:
                os.unlink(full)
                pruned.append(rel)
            except OSError:
                pass

# Prune unreferenced generations and empty run dirs.
for model in ("icon-ch1", "icon-ch2"):
    mdir = os.path.join(root, model)
    if not os.path.isdir(mdir):
        continue
    for run in os.listdir(mdir):
        rdir = os.path.join(mdir, run)
        if not os.path.isdir(rdir) or os.path.islink(rdir):
            continue
        for gen in os.listdir(rdir):
            rel = model + "/" + run + "/" + gen
            if rel in keep_gens:
                continue
            gdir = os.path.join(rdir, gen)
            try:
                age = now - os.stat(gdir).st_mtime
            except OSError:
                continue
            if age >= grace and os.path.isdir(gdir) and not os.path.islink(gdir):
                shutil.rmtree(gdir, ignore_errors=True)
                pruned.append(rel)
        try:
            if not os.listdir(rdir):
                os.rmdir(rdir)
        except OSError:
            pass

print(json.dumps({"promoted": True, "pruned": pruned}))
"""
            commit_out = self._run_ssh(
                f"python3 -c {shlex.quote(commit_py)}",
                stdin_data=json.dumps(commit_req).encode("utf-8"),
                timeout=300,
            )
            commit_res = json.loads(commit_out)
            return {
                "action": "published",
                "source_index_sha256": prepared.source_index_sha256,
                "uploaded_generations": len(uploaded_gens),
                "uploaded_generation_paths": uploaded_gens,
                "uploaded_bundles": len(uploaded_files),
                "models": {
                    m: sorted(md["days"].keys())
                    for m, md in prepared.public_index["models"].items()
                },
                "pruned": commit_res.get("pruned", []),
            }
        finally:
            self.release_lock()


def verify_public_https(base_url: str, prepared: PreparedPublish, *, timeout: int = 20) -> dict[str, Any]:
    """Verify the published ``index.json`` and one day bundle over live HTTPS."""
    base = base_url.rstrip("/")
    idx_url = f"{base}/thermal/v1/index.json"
    req = urllib.request.Request(
        idx_url,
        headers={"Cache-Control": "no-cache", "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = resp.status
        cache_control = resp.headers.get("Cache-Control", "")
        cors = resp.headers.get("Access-Control-Allow-Origin", "")
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            import gzip

            raw = gzip.decompress(raw)
        data = _loads_strict(raw)
    if status != 200 or data.get("source_index_sha256") != prepared.source_index_sha256:
        raise RuntimeError(
            f"live HTTPS index mismatch at {idx_url}: status={status} got={data.get('source_index_sha256')}"
        )

    # Also verify one day bundle's headers and SHA-256.
    sample_bundle = next(iter(prepared.bundles.values()))
    bundle_url = f"{base}/thermal/v1/{sample_bundle.rel_path}"
    breq = urllib.request.Request(bundle_url, headers={"Accept-Encoding": "identity"})
    with urllib.request.urlopen(breq, timeout=timeout) as bresp:
        bundle_cc = bresp.headers.get("Cache-Control", "")
        bundle_cors = bresp.headers.get("Access-Control-Allow-Origin", "")
        braw = bresp.read()
    if sha256_bytes(braw) != sample_bundle.sha256:
        raise RuntimeError(f"live HTTPS bundle checksum mismatch at {bundle_url}")
    return {
        "index_url": idx_url,
        "index_cache_control": cache_control,
        "index_cors": cors,
        "sample_bundle_url": bundle_url,
        "sample_bundle_cache_control": bundle_cc,
        "sample_bundle_cors": bundle_cors,
    }


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-root", type=Path, required=True, help="Local staged thermal volume root")
    parser.add_argument("--htaccess", type=Path, help="Optional .htaccess file for thermal/v1/")
    parser.add_argument(
        "--build-only",
        type=Path,
        help="Materialize thermal/v1/ into this local directory instead of publishing to Infomaniak",
    )
    parser.add_argument("--force", action="store_true", help="Publish even if source_index_sha256 matches remote")
    parser.add_argument("--allow-rollback", action="store_true", help="Allow overwriting a newer remote index")
    parser.add_argument("--skip-https-verify", action="store_true", help="Skip post-publish HTTPS smoke verification")
    parser.add_argument("--expected-index-sha256", help="Optional informational trigger hash logged for traceability")
    args = parser.parse_args(argv)

    htaccess_bytes = args.htaccess.read_bytes() if args.htaccess else None
    try:
        prepared = validate_and_prepare(args.stage_root, htaccess_bytes=htaccess_bytes)
    except StageValidationError as exc:
        print(json.dumps({"event": "thermal_publish_invalid_stage", "error": str(exc)}), file=sys.stderr)
        return EXIT_DATA_ERROR

    if args.build_only is not None:
        materialize_local_tree(prepared, args.build_only)
        print(
            json.dumps(
                {
                    "event": "thermal_publish_built_local",
                    "out_dir": str(args.build_only),
                    "source_index_sha256": prepared.source_index_sha256,
                    "generations": len(prepared.generations),
                    "bundles": len(prepared.bundles),
                    "index_bytes": len(prepared.public_index_bytes),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        return 0

    required_env = ("INFOMANIAK_HOST", "INFOMANIAK_USER", "INFOMANIAK_DATA_ROOT", "INFOMANIAK_SSH_KEY_PATH", "INFOMANIAK_KNOWN_HOSTS_PATH")
    missing = [name for name in required_env if not os.environ.get(name)]
    if missing:
        print(json.dumps({"event": "thermal_publish_missing_env", "missing": missing}), file=sys.stderr)
        return 2

    publisher = InfomaniakSSHPublisher(
        host=os.environ["INFOMANIAK_HOST"],
        port=_env_int("INFOMANIAK_PORT", 22),
        user=os.environ["INFOMANIAK_USER"],
        key_path=Path(os.environ["INFOMANIAK_SSH_KEY_PATH"]),
        known_hosts_path=Path(os.environ["INFOMANIAK_KNOWN_HOSTS_PATH"]),
        remote_root=os.environ["INFOMANIAK_DATA_ROOT"],
        remote_subdir=os.environ.get("INFOMANIAK_THERMAL_SUBDIR", "thermal/v1"),
        lock_wait_seconds=_env_int("THERMAL_PUBLISH_LOCK_WAIT_SECONDS", 180),
        lock_lease_seconds=_env_int("THERMAL_PUBLISH_LOCK_LEASE_SECONDS", 300),
        prune_grace_seconds=_env_int("THERMAL_PUBLISH_PRUNE_GRACE_SECONDS", 7200),
    )

    try:
        result = publisher.publish(prepared, force=args.force, allow_rollback=args.allow_rollback)
    except StalePublishError as exc:
        print(json.dumps({"event": "thermal_publish_stale_rejected", "error": str(exc)}), file=sys.stderr)
        return EXIT_STALE_ERROR

    https_check = None
    base_url = os.environ.get("DATA_HOST_BASE_URL")
    if base_url and not args.skip_https_verify and result["action"] == "published":
        https_check = verify_public_https(base_url, prepared)

    summary = {
        "event": "thermal_publish_completed",
        "trigger_index_sha256": args.expected_index_sha256,
        **result,
        "https_verify": https_check,
    }
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
