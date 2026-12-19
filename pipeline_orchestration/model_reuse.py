"""Reuse validated model exports without copying forecast data into a cache.

Two private receipts describe the last validated CH1/CH2 outputs. Reuse hashes
the retained files again, so missing, changed, or additional files cause a miss.
Receipts are written only after the ordinary combined-output validation passes.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.metadata
import json
import multiprocessing
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .static_grid_digest import static_grid_digest

PRODUCT_ROOTS = (
    "region_forecasts", "emagrams", "wind_maps", "sunshine_maps", "rain_maps",
    "sunrain_maps", "cloud_maps", "thermal_panels", "value_tiles/v1",
)
REQUIRED_ROOTS = PRODUCT_ROOTS[:7]
MAX_RECEIPT_BYTES = 32 * 1024 * 1024
# A full CH2 run currently includes about 112,500 value tiles plus other
# products. Keep the independent 32 MiB serialized receipt limit as well.
# Keep PRECOMPRESS_VALUE_TILES=false so tile sidecars cannot push CH2 past MAX_FILES.
MAX_FILES = 200000
MODEL_FIELDS = {"ch1": "runs", "ch2": "runs_ch2"}


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def generation_identities(
    repo: Path, env: dict[str, str], settings: dict,
    *, on_identity: Callable[[str, dict[str, str]], None] | None = None,
) -> dict[str, str]:
    """Bind each model to shared generation inputs and its own reference files.

    Only the known default model assets are separated. Unknown static files,
    including alternate static directories, remain fully byte-hashed shared
    dependencies. Unknown GRIB layouts also retain the full file digest.
    Diagnostics contain component digests, never private environment values.
    """
    sources = set(repo.glob("*.py"))
    for name in ("wind_kernels.c", "_wind_kernels.so"):
        kernel = repo / "forecast_fetch" / name
        if kernel.is_file():
            sources.add(kernel)
    for directory in ("forecast_fetch", "pipeline_orchestration", "scripts"):
        sources.update((repo / directory).rglob("*.py"))
    for name in ("locations.json", "requirements.txt", "pyproject.toml", "uv.lock"):
        if (repo / name).is_file():
            sources.add(repo / name)
    static_files = set()
    for directory in repo.glob("static_data*"):
        if directory.is_dir():
            static_files.update(path for path in directory.rglob("*.grib2") if path.is_file())
    static_owners = {
        f"static_data/{kind}_constants_icon-{model}-eps.grib2": model
        for model in MODEL_FIELDS for kind in ("horizontal", "vertical")
    }
    static_by_model: dict[str, dict[str, str]] = {model: {} for model in MODEL_FIELDS}
    for path in sorted(static_files):
        name = path.relative_to(repo).as_posix()
        owner = static_owners.get(name)
        file_hash = None
        if owner is not None:
            file_hash = static_grid_digest(path, horizontal=path.name.startswith("horizontal_"))
        if file_hash is None:
            file_hash = file_digest(path)
        for model in MODEL_FIELDS:
            if owner is None or owner == model:
                static_by_model[model][name] = file_hash
    prefixes = (
        "CH1_", "CH2_", "ENABLE_", "WIND_", "RAIN_", "SUNRAIN_", "SUNSHINE_",
        "CLOUD_", "VALUE_", "REQUIRE_", "WEB_", "EMAGRAM_", "GRIB_", "ECCODES_",
        "PRECOMPRESS_",
    )
    policy = {key: value for key, value in env.items() if key.startswith(prefixes)}
    for key in ("CH1_RUN_TAG", "CH2_RUN_TAG"):
        policy.pop(key, None)

    def digest(value: object) -> str:
        return hashlib.sha256(_json_bytes(value)).hexdigest()

    shared = {
        "source": digest({str(path.relative_to(repo)): file_digest(path) for path in sorted(sources)}),
        "runtime": digest({
            "python": sys.version,
            "dependencies": sorted(
                (distribution.metadata.get("Name", ""), distribution.version)
                for distribution in importlib.metadata.distributions()
            ),
        }),
        "policy": digest(policy),
        "settings": digest(settings),
    }
    identities = {}
    for model in MODEL_FIELDS:
        components = {**shared, "static": digest(static_by_model[model])}
        # Version 2 deliberately invalidates the former combined fingerprint.
        identity = digest({"version": 2, "model": model, "components": components})
        identities[model] = identity
        if on_identity is not None:
            on_identity(model, {**components, "identity": identity})
    return identities


def _validate_model_run(model: str, run: str) -> None:
    if model not in MODEL_FIELDS or not re.fullmatch(r"\d{8}_\d{4}", run):
        raise ValueError("invalid model reuse identity")


def _hash_inventory_entry(path: str) -> list:
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("model reuse does not accept symlinks")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("model reuse does not accept symlinks") from exc
        raise
    digest = hashlib.sha256()
    try:
        # Most files are small tiles. Avoid creating a Python file wrapper
        # and a MiB-sized buffer per tile, but always read through EOF.
        block_size = min(before.st_size + 1, 256 * 1024)
        while chunk := os.read(fd, block_size):
            digest.update(chunk)
    finally:
        os.close(fd)
    after = os.lstat(path)
    if stat.S_ISLNK(after.st_mode):
        raise ValueError("model reuse does not accept symlinks")
    if any(getattr(before, key) != getattr(after, key) for key in (
        "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
    )):
        raise ValueError("model output changed during verification")
    return [before.st_size, digest.hexdigest()]


def _hash_batch(root: Path, keys: list[str]) -> dict:
    return {key: _hash_inventory_entry(os.path.join(root, key)) for key in keys}


def _inventory(root: Path, model: str, run: str) -> dict:
    _validate_model_run(model, run)
    resolved_root = root.resolve()
    candidates: list[str] = []
    for product in PRODUCT_ROOTS:
        prefix = f"{product}/icon-{model}/{run}"
        directory = root / prefix
        if not directory.exists():
            if product in REQUIRED_ROOTS:
                raise ValueError(f"missing model product: {product}")
            continue
        if directory.is_symlink() or not directory.resolve().is_relative_to(resolved_root):
            raise ValueError("model reuse directory escapes export root")
        files = 0
        # Carry the relative key from scandir through hashing. Reconstructing
        # it twice per file with Path.relative_to dominates large inventories.
        pending = [prefix]
        while pending:
            relative = pending.pop()
            with os.scandir(root / relative) as entries:
                for entry in entries:
                    key = f"{relative}/{entry.name}"
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(key)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        raise ValueError("model reuse does not accept symlinks or special files")
                    candidates.append(key)
                    files += 1
                    if len(candidates) > MAX_FILES:
                        raise ValueError("model reuse inventory exceeds its file budget")
        if not files and product in REQUIRED_ROOTS:
            raise ValueError(f"empty model product: {product}")

    # Preserve both complete SHA passes. Coarse batches amortize process IPC.
    workers = max(1, min(4, int(os.getenv("XCBENZ_HASH_WORKERS") or "4")))
    if workers == 1 or len(candidates) < 4096:
        inventory = _hash_batch(root, candidates)
    else:
        inventory = {}
        # The runner has a resource monitor thread, so avoid forking it.
        with ProcessPoolExecutor(max_workers=workers,
                                 mp_context=multiprocessing.get_context("spawn")) as pool:
            batches = [pool.submit(_hash_batch, root, candidates[i:i+1024])
                       for i in range(0, len(candidates), 1024)]
            for batch in batches:
                inventory.update(batch.result())
    # Bind the receipt to the encoder's checksums, including unsampled tiles.
    for key in inventory:
        if key.startswith("value_tiles/v1/") and key.endswith("/revision.json"):
            revision = root / key
            for tile in json.loads(revision.read_bytes())["record"]["tiles"]:
                name = key.removesuffix("revision.json") + tile["logical_path"]
                if inventory.get(name) != [tile["byte_length"], tile["sha256"]]:
                    raise ValueError(f"{name} differs from encoded tile digest")
    return inventory


class ModelReuseStore:
    def __init__(self, state_root: Path, web_root: Path):
        self.state_root = state_root.resolve()
        self.web_root = web_root.resolve()
        if (
            self.state_root.is_relative_to(self.web_root)
            or self.web_root.is_relative_to(self.state_root)
        ):
            raise ValueError("model reuse receipts must be outside public exports")

    def load(
        self, model: str, run: str, identity: str,
        *, on_miss: Callable[[str], None] | None = None,
    ) -> dict | None:
        _validate_model_run(model, run)
        path = self.state_root / f"{model}.json"

        def miss(reason: str) -> None:
            if on_miss is not None:
                on_miss(reason)

        try:
            if path.is_symlink() or path.stat().st_size > MAX_RECEIPT_BYTES:
                return miss("unsafe_or_oversized_receipt")
            receipt = json.loads(path.read_bytes())
            if (
                receipt["version"] != 1 or receipt["model"] != model
                or not isinstance(receipt["profile_steps"], dict) or not receipt["profile_steps"]
            ):
                return miss("invalid_receipt_metadata")
            if receipt["run"] != run:
                return miss("different_model_run")
            if receipt["identity"] != identity:
                return miss("different_generation_inputs")
            if receipt["files"] != _inventory(self.web_root, model, run):
                return miss("changed_output_inventory")
            return receipt
        except FileNotFoundError:
            return miss("missing_receipt_or_output")
        except (OSError, ValueError, KeyError, TypeError) as error:
            # Exception messages can contain private paths or receipt contents.
            return miss(f"unverifiable_receipt_or_output:{type(error).__name__}")

    def record_validated(self, model: str, run: str, identity: str, source_manifest: dict) -> None:
        _validate_model_run(model, run)
        steps = source_manifest[MODEL_FIELDS[model]][run]
        if not isinstance(steps, dict) or not steps:
            raise ValueError("validated source manifest has no profile steps")
        payload = _json_bytes({
            "version": 1, "identity": identity, "model": model, "run": run,
            "profile_steps": steps, "files": _inventory(self.web_root, model, run),
        })
        if len(payload) > MAX_RECEIPT_BYTES:
            raise ValueError("model reuse receipt exceeds its byte budget")
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = None
        try:
            descriptor, name = tempfile.mkstemp(dir=self.state_root, prefix=f".{model}.")
            temporary = Path(name)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_root / f"{model}.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def merge_reused_profiles(manifest_path: Path, receipts: dict[str, dict]) -> None:
    """Keep validated profile provenance; export only freshly computed maps.

    apply_web_retention merges the partial export with retained validated runs
    and rebuilds the browser manifests before the ordinary full validation.
    """
    if not receipts:
        return
    manifest = json.loads(manifest_path.read_bytes())
    for model, receipt in receipts.items():
        manifest[MODEL_FIELDS[model]] = {receipt["run"]: receipt["profile_steps"]}
        for product in ("wind_maps", "wind_directions", "sunshine_maps", "rain_maps", "sunrain_maps", "cloud_maps"):
            manifest.get(product, {}).pop(model, None)
    manifest_path.write_bytes(_json_bytes(manifest))
