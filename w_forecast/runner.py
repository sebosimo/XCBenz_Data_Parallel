"""One pinned CH1/CH2 run, with bounded disk prefetch and serial decoding."""

import argparse
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
from urllib.parse import urlsplit
import subprocess
import time

import requests

from pipeline_orchestration.forecast_completeness import SEARCH_URL, stac_variable_horizons
from .publication import verified
from .config import Config, MODELS, SECTION_ALTITUDES
from .feed import Feed, utc
from .geometry import decode_w, prepare
from .grib import atomic_json, check_space, download
from .prefetch import downloads


API = "https://data.geo.admin.ch/api/stac/v1"


class Source:
    def __init__(self, model="ch1"):
        self.session = requests.Session()
        self.model = MODELS[model]
        self.catalog = {}
        self.expected = {}

    def json(self, method, endpoint, **kwargs):
        response = self.session.request(method, API + endpoint, timeout=(15, 45), **kwargs)
        if response.status_code != 200:
            raise RuntimeError(f"MeteoSwiss discovery returned HTTP {response.status_code}")
        return response.json()

    def static_urls(self):
        result = self.json("GET", f"/collections/{self.model.collection}/assets")
        assets = result["assets"]
        # The STAC collection-assets endpoint may return a list rather than a map.
        if isinstance(assets, list):
            assets = {a["id"]: a for a in assets}
        return {kind: assets[f"{kind}_constants_icon-{self.model.id}-eps.grib2"]["href"] for kind in ("horizontal", "vertical")}

    def _catalog(self, reference):
        """One shared paginated search per run, including duplicate candidates."""
        matches = {}
        def collect(hour, feature):
            assets = list(feature["assets"].values())
            if len(assets) != 1:
                raise ValueError("ambiguous W source file")
            matches.setdefault(hour, []).append(assets[0]["href"])

        def post(url, payload, timeout):
            if url.split("?")[0] != SEARCH_URL:
                raise ValueError("unexpected STAC pagination endpoint")
            return self.json("POST", url[len(API):], json=payload)

        stac_variable_horizons(collection_id=self.model.collection, reference_datetime=utc(reference),
                               variable="W", post_json=post, timeout=45, on_feature=collect)
        return matches

    def _identity(self, url):
        with self.session.get(url, headers={"Range": "bytes=0-15"}, stream=True,
                              allow_redirects=False, timeout=(15, 30)) as response:
            digest = response.headers.get("x-amz-meta-sha256", "").lower()
            size = re.fullmatch(r"bytes 0-15/([1-9][0-9]*)", response.headers.get("Content-Range", ""))
            if response.status_code != 206 or not size or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("cannot verify duplicate W source")
            return digest, int(size[1])

    def w_url(self, reference, horizon):
        if reference not in self.catalog:
            self.catalog[reference] = self._catalog(reference)
        urls = self.catalog[reference].get(horizon, [])
        if not urls:
            return None
        if len(urls) > 1:
            paths = {urlsplit(url)._replace(query="", fragment="") for url in urls}
            if len(paths) != 1 or any(p.scheme != "https" or p.netloc != "rgw.cscs.ch" for p in paths):
                raise ValueError("ambiguous W asset discovery")
            identities = {self._identity(url) for url in urls}
            if len(identities) != 1:
                raise ValueError("conflicting W source checksums")
            self.expected[reference, horizon] = identities.pop()
        return urls[0]

    def published(self):
        with self.session.get("https://data.xcbenz.com/web_exports/manifest.compact.json",
                              headers={"Cache-Control": "no-cache"}, timeout=(15, 30)) as response:
            response.raise_for_status()
            entry = response.json()["models"]["icon-" + self.model.id]
        tag = entry["latest_run"]
        if not re.fullmatch(r"\d{8}_\d{4}", tag) or tag not in entry["runs"]:
            raise ValueError("missing published forecast run")
        return dt.datetime.strptime(tag, "%Y%m%d_%H%M").replace(tzinfo=dt.timezone.utc)

    def latest(self, end=None):
        now = dt.datetime.now(dt.timezone.utc)
        cadence = self.model.cycle_hours
        nominal = now.replace(hour=now.hour // cadence * cadence, minute=0, second=0, microsecond=0)
        for slot in range(24 // cadence):
            reference = nominal - dt.timedelta(hours=slot * cadence)
            last = end if end is not None else self.model.maximum_horizon(reference)
            if self.w_url(reference, last):
                return reference
        raise RuntimeError(f"no complete {self.model.id.upper()} W run found inside the last 24 hours")


@contextmanager
def writer_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another W prototype writer already holds this lock") from None
        yield


def revision():
    root = Path(__file__).resolve().parents[1]
    try:
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        head = status = None
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    archived_revision = root / "REVISION"
    fallback = archived_revision.read_text().strip() if archived_revision.is_file() else os.environ.get("W_SOURCE_REVISION", "unknown")
    commit = head.stdout.strip() if head is not None and head.returncode == 0 else fallback
    return {"git_commit": commit,
            "working_tree_dirty": bool(status.stdout.strip()) if status is not None else False, "implementation_sha256": digest.hexdigest()}


def yield_to_primary():
    """Briefly release the inherited heavy lock at a durable checkpoint."""
    if "W_HEAVY_LOCK_FD" in os.environ:
        fd = int(os.environ["W_HEAVY_LOCK_FD"])
        fcntl.flock(fd, fcntl.LOCK_UN)
        time.sleep(0.05)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("W checkpoint saved, yielding to production", flush=True)
            raise SystemExit(75) from None


def run(args):
    started = time.monotonic()
    provenance = revision()
    model = MODELS[getattr(args, "model", "ch1")]
    packaging = getattr(args, "packaging", "whole-v1")
    config = Config(bbox=tuple(args.bbox), spacing=args.spacing or model.spacing,
                    altitudes=tuple(args.altitudes), section_altitudes=tuple(getattr(args, "section_altitudes", ())))
    work, output = Path(args.work_dir).resolve(), Path(args.output).resolve()
    if work == output or work.is_relative_to(output) or output.is_relative_to(work):
        raise ValueError("work and output must be separate directories")
    for path in (work, output):
        path.mkdir(parents=True, exist_ok=True)
        check_space(path, 1024**3)
    with writer_lock(work / ".writer.lock"), writer_lock(output / ".writer.lock"):
        source = Source(model.id)
        try:
            if args.run == "published":
                reference = source.published()
            elif args.run == "latest":
                reference = source.latest(args.end)
            else:
                reference = dt.datetime.strptime(args.run, "%Y%m%d_%H%M").replace(tzinfo=dt.timezone.utc)
            if reference.minute != 0 or reference.hour % model.cycle_hours:
                raise ValueError("reference time does not match the model's UTC cycle")
            end = model.maximum_horizon(reference) if args.end is None else args.end
            if not 0 <= args.start <= end <= model.maximum_horizon(reference):
                raise ValueError("horizon range is outside the selected model run")
            horizons = list(range(args.start, end + 1))
            print(f"{model.id.upper()} W {utc(reference)}, horizons {args.start} through {end}, {config.width}x{config.height}, {len(config.all_altitudes)} altitudes", flush=True)
            if args.run == "published" and (output / "latest.json").is_file():
                pointer, manifest, _ = verified(output, model.id, hash_objects=False)
                if pointer["reference_time"] > utc(reference):
                    raise ValueError("published forecast is behind the current W run")
                if (pointer["reference_time"] == utc(reference) and manifest["config_id"] == config.key
                        and manifest["packaging"] == packaging):
                    print("W already complete for the published forecast", flush=True)
                    return {"pointer": pointer, "unchanged": True}
            static_urls = source.static_urls()
            static_files, static_metadata = {}, {}
            for kind, url in static_urls.items():
                path = work / "cache" / f"{kind}_constants_icon-{model.id}-eps.grib2"
                static_metadata[kind] = download(url, path, session=source.session, reuse=True)
                static_files[kind] = path
            hashes = {k: v["sha256"] for k, v in static_metadata.items()}
            plan_path = work / "cache" / f"plan-{model.id}-{config.key}.npz"
            legacy_plan = work / "cache" / f"plan-{config.key}.npz"
            if model.id == "ch1" and not plan_path.exists() and legacy_plan.exists():
                # Its signature still verifies configuration and both static hashes.
                plan_path = legacy_plan
            plan, preparation = prepare(config, static_files["horizontal"], static_files["vertical"], plan_path, hashes)
            print(f"Interpolation plan: {'cached' if preparation['reused'] else 'built'} in {preparation['seconds']:.2f}s", flush=True)
            feed = Feed(output, config, model=model.id, packaging=packaging)
            existing = feed.existing(reference, hashes)
            checkpoint_path = work / "checkpoints" / f"{model.id}-{packaging}-{reference.strftime('%Y%m%d_%H%M')}-{config.key}.json"
            checkpoint_identity = {"reference_time": utc(reference), "config_id": config.key,
                                   "static_sha256": hashes, "output_root": str(output), "model": model.id, "packaging": packaging}
            if checkpoint_path.exists():
                checkpoint = json.loads(checkpoint_path.read_text())
                if checkpoint.get("identity") == checkpoint_identity:
                    existing.update(feed.verified_frames(checkpoint["frames"], reference))
            frames, timings, sources = [], [], {}
            missing = [h for h in horizons if not all((h, a) in existing for a in config.all_altitudes)]

            def fetch(horizon, path, cancelled):
                url = source.w_url(reference, horizon)
                if not url:
                    raise RuntimeError(f"W H+{horizon:03d} is not available; discovery pointer was preserved")
                result = download(url, path, session=source.session, cancelled=cancelled)
                expected = getattr(source, "expected", {}).get((reference, horizon))
                if expected and expected != (result["sha256"], result["bytes"]):
                    raise ValueError("W download differs from verified duplicate source")
                return result

            with downloads(missing, fetch, work / "downloads", prefetch=getattr(args, "prefetch", True)) as pending_downloads:
                for horizon in horizons:
                    if all((horizon, a) in existing for a in config.all_altitudes):
                        frames.extend(existing[(horizon, a)] for a in config.all_altitudes)
                        sample = existing[(horizon, config.altitudes[0])]
                        sources[str(horizon)] = sample["source_file"]
                        timings.append({"horizon": horizon, "resumed": True})
                        print(f"H+{horizon:03d}: reused verified frames", flush=True)
                        continue
                    yield_to_primary()
                    step_start = time.monotonic()
                    path = None
                    try:
                        downloaded_horizon, path, fetched = next(pending_downloads)
                        if downloaded_horizon != horizon:
                            raise RuntimeError("W prefetch horizon mismatch")
                        fetch_wait_seconds = time.monotonic() - step_start
                        decoded_start = time.monotonic()
                        native, decoded = decode_w(path, plan, reference, horizon)
                        decode_seconds = time.monotonic() - decoded_start
                        source_file = {"sha256": fetched["sha256"], "bytes": fetched["bytes"]}
                        sources[str(horizon)] = source_file
                        export_start = time.monotonic()
                        for index, altitude in enumerate(config.all_altitudes):
                            values = plan.regrid(native[index])
                            frame = feed.frame(values, reference, horizon, altitude)
                            frame["source_file"] = source_file
                            frames.append(frame)
                        del native, values
                        checkpoint_path.parent.mkdir(exist_ok=True)
                        atomic_json(checkpoint_path, {"identity": checkpoint_identity, "frames": frames})
                        timings.append({"horizon": horizon, "resumed": False, **decoded,
                                        "download_seconds": fetched["download_seconds"], "download_bytes": fetched["bytes"],
                                        "fetch_wait_seconds": fetch_wait_seconds,
                                        "decode_seconds": decode_seconds, "export_seconds": time.monotonic() - export_start,
                                        "total_seconds": time.monotonic() - step_start})
                        print(f"H+{horizon:03d}: {decoded['decoded_levels']}/81 levels decoded, {timings[-1]['total_seconds']:.2f}s", flush=True)
                    finally:
                        if path is not None:
                            path.unlink(missing_ok=True)
            pointer = feed.publish(frames, reference, horizons, model.maximum_horizon(reference),
                                   {"provider": "MeteoSwiss Open Government Data", "attribution": "Source: MeteoSwiss",
                                    "documentation": "https://opendatadocs.meteoswiss.ch/e-forecast-data/e2-e3-numerical-weather-forecasting-model",
                                    "static_sha256": hashes, "grid_identity": plan.metadata["grid_identity"],
                                    "forecast_files": sources}, provenance, mode=getattr(args, "mode", "prototype_snapshot"))
            feed.prune(keep_runs=args.keep_runs)
            checkpoint_path.unlink(missing_ok=True)
            report = {"model": model.id, "packaging": packaging, "prefetch": getattr(args, "prefetch", True), "reference_time": utc(reference), "config_id": config.key, "static": static_metadata,
                      "plan": preparation, "steps": timings, "wall_seconds": time.monotonic() - started,
                      "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
                      "compressed_frame_bytes": sum(f["artifact"]["bytes"] for f in frames),
                      "decoded_frame_bytes": sum(f["artifact"]["decoded_bytes"] for f in frames),
                      "frames": len(frames), "pointer": pointer}
            atomic_json(output / "run-stats.json", report)
            print(json.dumps(report, sort_keys=True), flush=True)
            return report
        finally:
            source.session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=tuple(MODELS), default="ch1")
    parser.add_argument("--mode", choices=("prototype_snapshot", "scheduled_forecast"), default="prototype_snapshot")
    parser.add_argument("--packaging", choices=("packed-v2", "whole-v1"), default="packed-v2")
    parser.add_argument("--prefetch", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--run", default="latest", help="published, latest, or YYYYMMDD_HHMM UTC")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--end", type=int, default=None, help="default: complete selected model run")
    parser.add_argument("--work-dir", required=True, help="private static/geometry cache and temporary GRIB")
    parser.add_argument("--output", required=True, help="standalone public static feed directory")
    parser.add_argument("--bbox", nargs=4, type=float, default=Config().bbox, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--spacing", type=float, default=None, help="default: CH1 0.01 degrees, CH2 0.02")
    parser.add_argument("--altitudes", nargs="+", type=int, default=Config().altitudes)
    parser.add_argument("--section-altitudes", nargs="*", type=int, default=SECTION_ALTITUDES,
                        help="Additional cross-section heights; pass without values to disable")
    parser.add_argument("--keep-runs", type=int, default=2)
    args = parser.parse_args()
    if args.keep_runs < 2:
        parser.error("keep-runs must be at least two")
    try:
        run(args)
    except requests.RequestException as exc:
        parser.exit(1, f"W prototype network failure: {type(exc).__name__}. Discovery pointer preserved.\n")
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"W prototype failed: {exc}\n")


if __name__ == "__main__":
    main()
