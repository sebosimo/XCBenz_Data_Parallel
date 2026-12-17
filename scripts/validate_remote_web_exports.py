"""Smoke-test a remote web_exports data host."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from compact_manifest import COMPACT_MANIFEST_FILENAME, expand_compact_manifest
from compact_product_manifest import (
    COMPACT_PRODUCT_MANIFEST_FILENAME,
    expand_compact_product_manifest,
    project_product_manifest_for_startup,
)
from value_tiles import (
    canonical_json_bytes,
    capability_declaration,
    parse_xvt,
    sha256_bytes,
)
from pipeline_orchestration.forecast_completeness import (
    expected_step_labels,
    profile_run_errors,
    step_labels,
)
from scripts.precompress_web_exports import decompress_brotli_bytes


BASE_URL = os.environ.get("DATA_BASE_URL", "https://data.xcbenz.com").rstrip("/") + "/"
TIMEOUT = float(os.environ.get("REMOTE_VALIDATE_TIMEOUT", "30"))
RETRIES = int(os.environ.get("REMOTE_VALIDATE_RETRIES", "3"))
RETRY_DELAY = float(os.environ.get("REMOTE_VALIDATE_RETRY_DELAY", "10"))
EXPECTED_VALUE_TILES_STATE = os.environ.get("EXPECTED_VALUE_TILES_STATE", "optional").strip().lower()
REQUIRE_BROTLI_DELIVERY = os.environ.get("REQUIRE_BROTLI_DELIVERY", "false").strip().lower() == "true"


class ValidationError(RuntimeError):
    pass


@dataclass(frozen=True)
class FetchResult:
    url: str
    data: bytes
    headers: Any


def log(message: str) -> None:
    print(f"[remote-validate] {message}", flush=True)


def fail(message: str) -> int:
    print(f"[remote-validate] ERROR: {message}", file=sys.stderr, flush=True)
    return 1


def resolve_url(path: str, context_url: str | None = None) -> str:
    if path.startswith(("http://", "https://")):
        return path
    if path.startswith("web_exports/"):
        return urljoin(BASE_URL, path)
    if context_url:
        return urljoin(context_url, path)
    return urljoin(BASE_URL, path)


def fetch(
    url: str,
    *,
    max_bytes: int | None = None,
    extra_headers: dict[str, str] | None = None,
) -> FetchResult:
    headers = {"User-Agent": "xcbenz-remote-validator/1.0"}
    if extra_headers:
        headers.update(extra_headers)
    if max_bytes is not None:
        headers["Range"] = f"bytes=0-{max_bytes - 1}"
    request = Request(url, headers=headers)
    last_error: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            with urlopen(request, timeout=TIMEOUT) as response:
                data = response.read()
                return FetchResult(url=url, data=data, headers=response.headers)
        except HTTPError as exc:
            if 400 <= exc.code < 500:
                raise ValidationError(f"{url} returned HTTP {exc.code}") from exc
            last_error = exc
        except URLError as exc:
            last_error = exc

        if attempt < RETRIES:
            log(f"{url} failed on attempt {attempt}/{RETRIES}: {last_error}; retrying in {RETRY_DELAY:g}s")
            time.sleep(RETRY_DELAY)

    raise ValidationError(f"{url} failed after {RETRIES} attempt(s): {last_error}") from last_error


def fetch_json(path_or_url: str, *, context_url: str | None = None) -> tuple[dict[str, Any], str, Any]:
    url = resolve_url(path_or_url, context_url=context_url)
    result = fetch(url)
    try:
        return json.loads(result.data.decode("utf-8")), url, result.headers
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{url} is not valid JSON: {exc}") from exc


def require_missing(path_or_url: str) -> None:
    url = resolve_url(path_or_url)
    request = Request(url, headers={"User-Agent": "xcbenz-remote-validator/1.0"})
    try:
        with urlopen(request, timeout=TIMEOUT):
            pass
    except HTTPError as exc:
        if exc.code == 404:
            return
        raise ValidationError(f"{url} returned HTTP {exc.code}; expected HTTP 404") from exc
    except URLError as exc:
        raise ValidationError(f"{url} could not be checked for absence: {exc}") from exc
    raise ValidationError(f"{url} is still published; expected HTTP 404")


def choose_first(mapping: dict[str, Any], label: str) -> tuple[str, Any]:
    if not mapping:
        raise ValidationError(f"no entries for {label}")
    key = sorted(mapping.keys(), reverse=True)[0]
    return key, mapping[key]


def validate_models(
    manifest: dict[str, Any], *, expected_locations: Any = None,
) -> list[tuple[str, str, str]]:
    models = manifest.get("models") or {}
    selected: list[tuple[str, str, str]] = []
    for model_key in ("icon-ch1", "icon-ch2"):
        model = models.get(model_key) or {}
        runs = model.get("runs") or {}
        if not runs:
            raise ValidationError(f"manifest has no runs for {model_key}")
        latest = model.get("latest_run")
        if latest and latest not in runs:
            raise ValidationError(f"{model_key} latest_run {latest!r} is missing from runs")
        run_key = latest or sorted(runs.keys(), reverse=True)[0]
        run_entry = runs[run_key]
        errors = profile_run_errors(
            model_key, run_key, run_entry, expected_locations=expected_locations,
        )
        if errors:
            raise ValidationError(f"{model_key} {run_key} is incomplete: {errors[0]}")
        locations = run_entry.get("locations") or {}
        if not locations:
            raise ValidationError(f"{model_key} {run_key} has no locations")
        location_id, location_entry = choose_first(locations, f"{model_key} {run_key} locations")
        if not location_entry.get("emagram_bundle"):
            raise ValidationError(f"{model_key} {run_key} {location_id} has no emagram_bundle")
        selected.append((model_key, run_key, location_id))
    return selected


def _header_values(headers: Any, name: str) -> list[str]:
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name) or []
    else:
        raw = headers.get(name)
        values = [raw] if raw is not None else []
    tokens: list[str] = []
    for value in values:
        for part in str(value).split(","):
            cleaned = part.strip().lower()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def validate_brotli_response(
    url: str,
    *,
    expected_plain: bytes,
    expected_content_type: str,
    expected_cache_token: str | None = None,
    required: bool = False,
) -> bool:
    """Exercise the Accept-Encoding: br delivery path and verify single-encoding integrity."""
    result = fetch(url, extra_headers={"Accept-Encoding": "br"})
    encodings = _header_values(result.headers, "Content-Encoding")
    if not encodings:
        if required:
            raise ValidationError(f"{url} did not return Content-Encoding: br when requested")
        log(f"brotli not active: {url} returned uncompressed (Content-Encoding absent)")
        return False
    if encodings != ["br"]:
        raise ValidationError(f"{url} returned unexpected Content-Encoding {encodings!r}; expected ['br']")

    content_type = str(result.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if content_type != expected_content_type.lower():
        raise ValidationError(
            f"{url} (br) returned Content-Type {content_type!r}; expected {expected_content_type!r}"
        )

    vary_tokens = _header_values(result.headers, "Vary")
    if "accept-encoding" not in vary_tokens:
        raise ValidationError(f"{url} (br) Vary header lacks 'Accept-Encoding': {vary_tokens!r}")

    if expected_cache_token:
        _require_cache_header(result.headers, expected_cache_token, url)

    try:
        decoded = decompress_brotli_bytes(result.data)
    except Exception as exc:
        raise ValidationError(f"{url} (br) failed Brotli decompression: {exc}") from exc

    if sha256_bytes(decoded) != sha256_bytes(expected_plain):
        raise ValidationError(
            f"{url} (br) decoded payload SHA-256 differs from uncompressed fetch "
            f"(br_decoded={len(decoded)}B plain={len(expected_plain)}B)"
        )
    log(
        f"brotli OK: {url} plain={len(expected_plain)}B br={len(result.data)}B "
        f"type={content_type}"
    )
    return True


def validate_compact_manifest(manifest: dict[str, Any]) -> str:
    compact, compact_url, _headers = fetch_json(f"web_exports/{COMPACT_MANIFEST_FILENAME}")
    try:
        expanded = expand_compact_manifest(compact)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f"{compact_url} is invalid: {exc}") from exc
    if expanded != manifest:
        raise ValidationError(f"{compact_url} does not expand to web_exports/manifest.json")
    log(f"compact manifest OK: bytes={len(json.dumps(compact, separators=(',', ':')))}")
    return compact_url


def validate_bundle(manifest: dict[str, Any], model_key: str, run_key: str, location_id: str) -> None:
    location_entry = manifest["models"][model_key]["runs"][run_key]["locations"][location_id]
    bundle_path = location_entry["emagram_bundle"]
    bundle, bundle_url, _headers = fetch_json(bundle_path)
    if bundle.get("product") != "emagram_bundle":
        raise ValidationError(f"{bundle_url} product is not emagram_bundle")
    encoding = bundle.get("encoding") or {}
    variables = encoding.get("variables") or []
    step_count = int(encoding.get("step_count") or len(bundle.get("steps") or []))
    expected_steps = expected_step_labels(model_key, run_key)
    actual_steps = step_labels(bundle.get("steps"))
    if actual_steps != expected_steps or step_count != len(expected_steps):
        raise ValidationError(
            f"{bundle_url} has incomplete profile steps: "
            f"bundle={len(actual_steps)} encoding={step_count} expected={len(expected_steps)}"
        )
    level_count = int(encoding.get("level_count") or len(bundle.get("height") or []))
    expected = step_count * len(variables) * level_count * 4
    declared = int(encoding.get("byte_length") or -1)
    if expected <= 0 or declared != expected:
        raise ValidationError(f"{bundle_url} byte length mismatch: expected={expected} declared={declared}")
    data_url = resolve_url(str(encoding.get("data") or "profiles.bin"), context_url=bundle_url)
    profile = fetch(data_url)
    content_length = profile.headers.get("Content-Length")
    actual = int(content_length) if content_length else len(profile.data)
    if actual != expected:
        raise ValidationError(f"{data_url} byte length is {actual}, expected {expected}")
    range_len = min(64, expected)
    profile_range = fetch(data_url, max_bytes=range_len, extra_headers={"Accept-Encoding": "br"})
    range_encodings = _header_values(profile_range.headers, "Content-Encoding")
    if range_encodings:
        raise ValidationError(
            f"{data_url} Range request returned Content-Encoding {range_encodings!r}; expected raw bytes"
        )
    if len(profile_range.data) != range_len or profile_range.data != profile.data[:range_len]:
        raise ValidationError(f"{data_url} Range slice mismatch (len={len(profile_range.data)}, expected={range_len})")
    log(f"bundle OK: {model_key}/{run_key}/{location_id} bytes={actual}")


def validate_map_product(manifest: dict[str, Any], product: str) -> tuple[str, bytes]:
    map_path = ((manifest.get("products") or {}).get("maps") or {}).get(product)
    if not map_path:
        raise ValidationError(f"manifest has no {product} map product")
    map_manifest, map_manifest_url, _headers = fetch_json(map_path)
    compact_manifest_url = map_manifest_url.rsplit("/", 1)[0] + "/" + COMPACT_PRODUCT_MANIFEST_FILENAME
    compact_product, _compact_url, _compact_headers = fetch_json(compact_manifest_url)
    try:
        expanded_product = expand_compact_product_manifest(compact_product)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f"{compact_manifest_url} is invalid: {exc}") from exc
    if expanded_product != project_product_manifest_for_startup(map_manifest):
        raise ValidationError(f"{compact_manifest_url} does not match the startup contract for {map_manifest_url}")
    models = map_manifest.get("models") or {}
    model_key, model_entry = choose_first(models, f"{product} models")
    run_key, run_entry = choose_first(model_entry.get("runs") or {}, f"{product} runs")

    if product == "wind":
        level_key, product_entry = choose_first(run_entry.get("levels") or {}, "wind levels")
    else:
        level_key, product_entry = choose_first(run_entry.get("products") or {}, "sunshine products")

    metadata_path = product_entry.get("metadata")
    if not metadata_path:
        raise ValidationError(f"{product} {model_key}/{run_key}/{level_key} has no metadata path")
    metadata, metadata_url, _headers = fetch_json(metadata_path)
    steps = metadata.get("steps") or []
    if not steps:
        raise ValidationError(f"{metadata_url} has no steps")
    step = steps[0]
    step_url = resolve_url(str(step.get("url") or ""), context_url=metadata_url)
    if not step.get("url"):
        raise ValidationError(f"{metadata_url} first step has no url")
    expected = int(step.get("byte_length") or 0)
    payload = fetch(step_url)
    content_length = payload.headers.get("Content-Length")
    actual = int(content_length) if content_length else len(payload.data)
    if expected and actual != expected:
        raise ValidationError(f"{step_url} byte length is {actual}, expected {expected}")
    if step.get("zoom_v1"):
        digest = step["zoom_v1"]
        zoom_url = step_url.removesuffix(".bin") + f".{digest[:16]}.xvz"
        size = 8 + 40 * (70 if model_key == "icon-ch1" else 20)
        index = fetch(zoom_url, max_bytes=size, extra_headers={"Accept-Encoding": "br"})
        if (hashlib.sha256(index.data).hexdigest() != digest
                or not index.headers.get("Content-Range", "").startswith(f"bytes 0-{size - 1}/")
                or "content-range" not in index.headers.get("Access-Control-Expose-Headers", "").lower()
                or index.headers.get("Content-Encoding")):
            raise ValidationError(f"{zoom_url} returned an invalid zoom range")
    log(f"{product} OK: {model_key}/{run_key}/{level_key}/{step.get('step')} bytes={actual}")
    return step_url, payload.data


def validate_wind_directions(root_manifest: dict[str, Any]) -> None:
    from wind_directions import ALTITUDES_M, MISSING, SCALE
    from pipeline_orchestration.job_plan import expected_horizon_count

    manifest, _, _ = fetch_json("web_exports/wind_maps/directions.json")
    if manifest.get("purpose") != "vertical_air_arrows":
        raise ValidationError("unexpected wind direction purpose")
    for model, model_entry in root_manifest["models"].items():
        run = model_entry["latest_run"]
        levels = manifest.get("models", {}).get(model, {}).get("runs", {}).get(run, {}).get("levels", {})
        if set(levels) != {f"{h}m_AMSL" for h in ALTITUDES_M}:
            raise ValidationError(f"incomplete wind direction levels for {model}/{run}")
        for name, entry in levels.items():
            metadata, metadata_url, _ = fetch_json(entry["metadata"])
            encoding = metadata["encoding"]
            if (metadata["model"] != model or metadata["run"] != run
                    or encoding["dtype"] != "int16" or encoding["scale_factor"] != SCALE
                    or encoding["missing_value"] != MISSING):
                raise ValidationError(f"invalid wind direction metadata: {metadata_url}")
            steps = metadata["steps"]
            if {s["horizon"] for s in steps} != set(range(expected_horizon_count(model, run))):
                raise ValidationError(f"incomplete wind direction hours: {metadata_url}")
            for step in (steps[0], steps[-1]):
                payload = fetch(resolve_url(step["url"], context_url=metadata_url))
                if len(payload.data) != step["byte_length"]:
                    raise ValidationError(f"invalid wind direction bytes: {payload.url}")
        log(f"wind directions OK: {model}/{run}, ten altitudes, first and last hours")


def _require_cache_header(headers: Any, token: str, url: str) -> None:
    cache_control = str(headers.get("Cache-Control") or "").lower()
    if token not in cache_control:
        raise ValidationError(f"{url} Cache-Control lacks {token!r}: {cache_control!r}")


def validate_expected_value_tile_state(manifest: dict[str, Any], expected_state: str) -> None:
    if expected_state not in {"optional", "enabled", "disabled"}:
        raise ValidationError("EXPECTED_VALUE_TILES_STATE must be optional, enabled, or disabled")
    capability = ((manifest.get("capabilities") or {}).get("spatial_value_tiles"))
    if expected_state == "enabled" and not capability:
        raise ValidationError("spatial value tiles were expected but the capability is absent")
    if expected_state == "disabled" and capability:
        raise ValidationError("spatial value tiles were expected to be disabled but the capability is present")


def validate_value_tiles(manifest: dict[str, Any]) -> None:
    capability = ((manifest.get("capabilities") or {}).get("spatial_value_tiles"))
    if not capability:
        return
    if capability != capability_declaration():
        raise ValidationError("spatial value-tile capability differs from contract v1")
    tile_manifest, tile_manifest_url, tile_manifest_headers = fetch_json(str(capability["manifest"]))
    _require_cache_header(tile_manifest_headers, "no-cache", tile_manifest_url)
    if (
        tile_manifest.get("contract") != capability["contract"]
        or tile_manifest.get("contract_version") != capability["contract_version"]
        or tile_manifest.get("package") != capability["package"]
    ):
        raise ValidationError(f"{tile_manifest_url} contract declaration is invalid")
    model_key, model_entry = choose_first(tile_manifest.get("models") or {}, "value-tile models")
    run_key, run_entry = choose_first(model_entry.get("runs") or {}, "value-tile runs")
    revision, revision_url, _revision_headers = fetch_json(str(run_entry.get("revision_record") or ""))
    record = revision.get("record") or {}
    digest = sha256_bytes(canonical_json_bytes(record))
    if (
        run_entry.get("revision") != digest[:12]
        or run_entry.get("revision_sha256") != digest
        or revision.get("revision") != digest[:12]
        or revision.get("revision_sha256") != digest
    ):
        raise ValidationError(f"{revision_url} revision digest is invalid")
    variant_key, variant_entry = choose_first(run_entry.get("variants") or {}, "value-tile variants")
    metadata, metadata_url, metadata_headers = fetch_json(str(variant_entry.get("metadata") or ""))
    _require_cache_header(metadata_headers, "immutable", metadata_url)
    steps = metadata.get("steps") or []
    if not steps:
        raise ValidationError(f"{metadata_url} has no steps")
    step = steps[0]
    tile_matrices = [(None, metadata.get("tile_matrix") or {})]
    tile_matrices.extend(
        (str(tier.get("id") or ""), tier) for tier in (metadata.get("tile_tiers") or [])
    )
    validated_bytes = 0
    for tier_id, tile_matrix in tile_matrices:
        template = str(tile_matrix.get("url_template") or "")
        if not template:
            raise ValidationError(f"{metadata_url} has no tile URL template")
        relative_tile = template.format(step=step["step"], tile_y=0, tile_x=0)
        tile_url = resolve_url(relative_tile, context_url=metadata_url)
        tile_result = fetch(tile_url)
        _require_cache_header(tile_result.headers, "immutable", tile_url)
        content_type = (
            str(tile_result.headers.get("Content-Type") or "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if content_type not in {"application/octet-stream", "application/vnd.xcbenz.xvt"}:
            raise ValidationError(f"{tile_url} has unexpected Content-Type {content_type!r}")
        parse_xvt(tile_result.data)
        tier_path = "" if tier_id is None else f"tiers/{tier_id}/"
        logical_path = f"{variant_key}/{tier_path}{step['step']}/t0_0.xvt"
        tile_record = next(
            (item for item in (record.get("tiles") or []) if item.get("logical_path") == logical_path),
            None,
        )
        if not tile_record:
            raise ValidationError(f"{revision_url} does not record {logical_path}")
        if (
            int(tile_record.get("byte_length") or -1) != len(tile_result.data)
            or tile_record.get("sha256") != sha256_bytes(tile_result.data)
        ):
            raise ValidationError(f"{tile_url} differs from its revision record")
        validated_bytes += len(tile_result.data)
    log(
        f"value tiles OK: {model_key}/{run_key}/{variant_key}/{step['step']} "
        f"tiers={len(tile_matrices)} bytes={validated_bytes}"
    )


def main() -> int:
    try:
        manifest, manifest_url, headers = fetch_json("web_exports/manifest.json")
        locations, _locations_url, _locations_headers = fetch_json("web_exports/locations.json")
        if "models" not in manifest or "products" not in manifest:
            raise ValidationError(f"{manifest_url} does not look like a web_exports manifest")
        compact_url = validate_compact_manifest(manifest)
        validate_brotli_response(
            compact_url,
            expected_plain=fetch(compact_url).data,
            expected_content_type="application/json",
            expected_cache_token="no-cache",
            required=REQUIRE_BROTLI_DELIVERY,
        )
        validate_expected_value_tile_state(manifest, EXPECTED_VALUE_TILES_STATE)
        if EXPECTED_VALUE_TILES_STATE == "disabled":
            require_missing(capability_declaration()["manifest"])
        cors = headers.get("Access-Control-Allow-Origin")
        if cors not in ("*", None):
            raise ValidationError(f"unexpected CORS header on manifest: {cors!r}")
        selected_bundles = validate_models(manifest, expected_locations=locations)
        for model_key, run_key, location_id in selected_bundles:
            validate_bundle(manifest, model_key, run_key, location_id)
        wind_step_url, wind_step_plain = validate_map_product(manifest, "wind")
        validate_brotli_response(
            wind_step_url,
            expected_plain=wind_step_plain,
            expected_content_type="application/octet-stream",
            expected_cache_token="max-age=86400",
            required=REQUIRE_BROTLI_DELIVERY,
        )
        if os.environ.get("REQUIRE_WIND_DIRECTIONS", "false").lower() == "true":
            validate_wind_directions(manifest)
        validate_map_product(manifest, "sunshine")
        validate_map_product(manifest, "rain")
        validate_map_product(manifest, "sunrain")
        validate_value_tiles(manifest)
    except Exception as exc:  # noqa: BLE001 - CI smoke guard.
        return fail(str(exc))

    log(f"OK: {BASE_URL}web_exports/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
