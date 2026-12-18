"""Optional native ICON reduction to portable, run-scoped regional inputs."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from scipy.sparse import csr_matrix


SCHEMA_VERSION = 1
PROFILE_FIELDS = ("T", "P", "QV", "U", "V")
RADIATION_FIELDS = ("ASWDIR_S", "ASWDIFD_S")
ALTITUDES = np.arange(200, 7001, 100, dtype=np.float32)
BANDS = 24
SNOW_EDGES_M = np.array([0, .01, .025, .05, .075, .10, .15, .30], dtype=np.float32)
ATTEMPT_ID = re.compile(r"[0-9a-f]{32}")
RUN_ID = re.compile(r"[0-9]{8}_[0-9]{4}")
MIN_FREE_BYTES = 10 * 1024**3
CAPTURE_RETENTION_SECONDS = 72 * 3600
APPARENT_HORIZON_ZENITH = 90.833


def _solar_zenith(when_utc, lat, lon):
    """NOAA low-precision solar zenith angle in degrees (matches xcthermal.solar)."""
    t = np.asarray(when_utc, dtype="datetime64[s]")
    jd = (t - np.datetime64("2000-01-01T12:00:00")).astype(float) / 86400.0
    g = np.radians((357.529 + 0.98560028 * jd) % 360)
    q = (280.459 + 0.98564736 * jd) % 360
    lam = np.radians(q + 1.915 * np.sin(g) + 0.020 * np.sin(2 * g))
    eps = np.radians(23.439 - 0.00000036 * jd)
    dec = np.arcsin(np.sin(eps) * np.sin(lam))
    ra = np.degrees(np.arctan2(np.cos(eps) * np.sin(lam), np.cos(lam))) % 360
    eot_min = 4 * (((q - ra + 180) % 360) - 180)
    minutes = (t - t.astype("datetime64[D]")).astype(float) / 60.0
    tst = minutes + eot_min + 4 * lon
    ha = np.radians(tst / 4 - 180)
    phi = np.radians(lat)
    cosz = np.sin(phi) * np.sin(dec) + np.cos(phi) * np.cos(dec) * np.cos(ha)
    return np.degrees(np.arccos(np.clip(cosz, -1, 1)))


def _daylight_hours(day, bounds):
    west, south, east, north = (float(v) for v in bounds)
    lat = np.array([south, south, north, north], dtype=np.float64)
    lon = np.array([west, east, west, east], dtype=np.float64)
    minute = np.datetime64(day, "m") + np.arange(1440).astype("timedelta64[m]")
    daylight = np.flatnonzero((_solar_zenith(minute[:, None], lat, lon) <= APPARENT_HORIZON_ZENITH).any(axis=1))
    if not len(daylight):
        return np.empty(0, dtype="datetime64[h]")
    first = minute[daylight[0]].astype("datetime64[h]") - np.timedelta64(1, "h")
    sunset = minute[daylight[-1]]
    last = (sunset + np.timedelta64(59, "m")).astype("datetime64[h]") + np.timedelta64(1, "h")
    return np.arange(first, last + np.timedelta64(1, "h"), dtype="datetime64[h]")


def _capture_hour_masks(run, start, end, bounds):
    count = end - start + 1
    init_dt = dt.datetime.strptime(run, "%Y%m%d_%H%M")
    init = np.datetime64(init_dt, "h")
    times = init + np.arange(start, end + 1).astype("timedelta64[h]")
    first_day = times[0].astype("datetime64[D]") - np.timedelta64(1, "D")
    last_day = times[-1].astype("datetime64[D]") + np.timedelta64(1, "D")
    days = np.arange(first_day, last_day + np.timedelta64(1, "D"), dtype="datetime64[D]")
    active = set()
    for day in days:
        active.update(_daylight_hours(str(day), bounds).tolist())
    if not active:
        all_true = np.ones(count, dtype=bool)
        return all_true, all_true.copy()
    hour = np.timedelta64(1, "h")
    profile = np.array([t in active for t in times], dtype=bool)
    radiation = np.array([(t in active) or ((t - hour) in active) for t in times], dtype=bool)
    return profile, radiation


def grid_sha256(grid):
    digest = hashlib.sha256()
    for key in ("lat", "lon"):
        digest.update(np.asarray(grid[key], dtype="<f8").tobytes())
    return digest.hexdigest()


@contextmanager
def atomic_binary(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".partial", delete=False) as target:
        temporary = Path(target.name)
        try:
            yield target
            target.flush()
            os.fsync(target.fileno())
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            if temporary.exists():
                temporary.unlink()


def capture_directory(root, model, run, attempt):
    directory = root / model / run
    if not attempt:
        return directory
    if not ATTEMPT_ID.fullmatch(attempt):
        raise ValueError("invalid regional capture attempt")
    return directory / attempt


def prepare_capture_directory(root, model, run, attempt):
    directory = capture_directory(root, model, run, attempt)
    try:
        root.mkdir(parents=True)
    except FileExistsError:
        pass
    else:
        root.chmod(0o755)
    parent = root
    for component in directory.relative_to(root).parts:
        parent /= component
        parent.mkdir(exist_ok=True)
        parent.chmod(0o755)
    return directory


def prune_captures(root, *, now=None):
    """Keep recent receipts and give abandoned or replaced attempts one hour."""
    now = time.time() if now is None else now
    for model in ("ch1", "ch2"):
        for directory in (root / model).glob("*"):
            if not RUN_ID.fullmatch(directory.name) or directory.is_symlink() or not directory.is_dir():
                continue
            ready = directory / "ready.json"
            if now - directory.stat().st_mtime > CAPTURE_RETENTION_SECONDS:
                shutil.rmtree(directory)
                continue
            try:
                selected = json.loads(ready.read_bytes()).get("attempt")
            except (FileNotFoundError, ValueError, AttributeError):
                selected = None
            for attempt in directory.iterdir():
                if (ATTEMPT_ID.fullmatch(attempt.name) and attempt.name != selected
                        and not attempt.is_symlink() and attempt.is_dir()
                        and now - attempt.stat().st_mtime > 3600):
                    shutil.rmtree(attempt)


def seal_capture(root, model, run, end, *, attempt):
    """Record a complete set of chunks for a successfully published weather run."""
    path = capture_directory(root, model, run, attempt)
    chunks = sorted(path.glob("H[0-9][0-9][0-9]_H[0-9][0-9][0-9].npz"))
    receipt = {"version": SCHEMA_VERSION, "model": model, "run": run, "attempt": attempt, "chunks": {}}
    next_hour = 0
    grid_identity = None
    for chunk in chunks:
        start, stop = (int(value[1:]) for value in chunk.stem.split("_"))
        if start != next_hour or stop < start:
            return False
        with chunk.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            handle.seek(0)
            with np.load(handle, allow_pickle=False) as data:
                identity = str(data["grid_identity"])
                if (int(data["version"]) != SCHEMA_VERSION or str(data["model"]) != model
                        or str(data["run"]) != run or not np.array_equal(data["horizons"], np.arange(start, stop + 1))
                        or (grid_identity is not None and grid_identity != identity)):
                    return False
                grid_identity = identity
        receipt["chunks"][chunk.name] = digest
        next_hour = stop + 1
    if next_hour != end + 1:
        return False
    receipt["grid_identity"] = grid_identity
    with atomic_binary(root / model / run / "ready.json") as dest:
        dest.write(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    return True


def _load_native_projection(asset_path, expected_rows, expected_cols, expected_sha256, projection_dir_name=None):
    if not expected_sha256:
        raise ValueError("native regional projection requires projection_sha256")
    if projection_dir_name:
        if Path(projection_dir_name).name != projection_dir_name or projection_dir_name in (".", ".."):
            raise ValueError("invalid regional projection directory name")
        projection_dir = asset_path.parent / projection_dir_name
    else:
        projection_dir = asset_path.with_suffix(".projection")
    names = ("offsets", "indices", "weights")
    hashes = {}
    for name in names:
        part = projection_dir / f"{name}.npy"
        with part.open("rb") as handle:
            hashes[name] = hashlib.file_digest(handle, "sha256").hexdigest()
    actual_sha256 = hashlib.sha256(
        json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError("regional projection sidecar does not match grid asset checksum")
    offsets = np.load(projection_dir / "offsets.npy", mmap_mode="r")
    indices = np.load(projection_dir / "indices.npy", mmap_mode="r")
    weights = np.load(projection_dir / "weights.npy", mmap_mode="r")
    if (offsets.dtype != np.int32 or indices.dtype != np.int32 or weights.dtype != np.float32
            or offsets.ndim != 1 or indices.ndim != 1 or weights.ndim != 1
            or len(offsets) != expected_rows + 1 or int(offsets[0]) != 0
            or int(offsets[-1]) != len(indices) or len(indices) != len(weights)):
        raise ValueError("regional projection sidecar has invalid shape or dtype")
    return csr_matrix((weights, indices, offsets), shape=(expected_rows, expected_cols), copy=False)


def _array_sha256(values, dtype):
    arr = np.ascontiguousarray(values, dtype=dtype)
    return hashlib.sha256(memoryview(arr)).hexdigest()


class RegionalColumns:
    def __init__(self, path, output, model, run, start, end, grid, hhl, locations, *,
                 attempt=None, skip_dark_hours=True, log=None):
        self.attempt = attempt
        self._asset_path = Path(path)
        self._log = log
        self.fallback_count = 0
        self.ncells = grid["lat"].size
        directory = prepare_capture_directory(output, model, run, attempt)
        self.output = directory / f"H{start:03d}_H{end:03d}.npz"
        if attempt and shutil.disk_usage(self.output.parent).free < MIN_FREE_BYTES:
            raise OSError("regional capture requires 10 GiB of free disk space")
        with np.load(self._asset_path, allow_pickle=False) as data:
            if (int(data["version"]) != SCHEMA_VERSION or str(data["model"]) != model
                    or str(data["grid_sha256"]) != grid_sha256(grid)
                    or str(data["height_sha256"]) != _array_sha256(hhl, "<f4")):
                raise ValueError("regional grid assets do not match the ICON grid")
            self.ids = data["ids"]
            if len(self.ids) != len(locations) or set(self.ids) != set(locations):
                raise ValueError("regional grid assets do not match locations.json")
            self.geometry_sha256 = str(data["geometry_sha256"])
            with self._asset_path.open("rb") as asset:
                self.grid_identity = hashlib.file_digest(asset, "sha256").hexdigest()
            self.cells = data["cells"]
            self.member = data["member"]
            self.band = data["band"]
            self.band_z = data["band_z"]
            self.band_count = data["band_count"]
            self.levels = data["levels"]
            catalog_bounds = data["catalog_bounds"] if "catalog_bounds" in data else None
            self.lower = None
            self.weight = None
            self.regions = None
            self.projection = None
            nlevels = len(self.levels)
            if "projection_layout" in data and str(data["projection_layout"]) == "native":
                expected_sha256 = str(data["projection_sha256"]) if "projection_sha256" in data else ""
                projection_dir_name = str(data["projection_dir"]) if "projection_dir" in data else None
                self.projection = _load_native_projection(
                    self._asset_path,
                    len(ALTITUDES) * len(self.ids),
                    nlevels * self.ncells,
                    expected_sha256,
                    projection_dir_name,
                )
            elif "projection_offsets" in data:
                # Translate a legacy asset's cell-major columns to native
                # level-major columns. Keep each row's terms in order.
                indices = data["projection_indices"]
                for start_index in range(0, len(indices), 1_000_000):
                    block = indices[start_index:start_index + 1_000_000]
                    block[:] = (block % nlevels) * self.ncells + self.cells[block // nlevels]
                self.projection = csr_matrix(
                    (data["projection_weights"], indices, data["projection_offsets"]),
                    shape=(len(ALTITUDES) * len(self.ids), nlevels * self.ncells),
                    copy=False,
                )
            if self.projection is not None:
                self.projected = (np.diff(self.projection.indptr) > 0).reshape(-1, len(self.ids)).T
            else:
                self.lower = data["lower"]
                self.weight = data["weight"]
                self.regions = self._build_regions()
        self.models = (model, run)
        self.start, self.end = start, end
        self._skip_dark_hours = bool(skip_dark_hours)
        if catalog_bounds is None:
            lat = np.asarray(grid["lat"])[self.cells]
            lon = np.asarray(grid["lon"])[self.cells]
            pad = 0.25
            catalog_bounds = (
                max(-180.0, float(lon.min()) - pad),
                max(-89.9, float(lat.min()) - pad),
                min(180.0, float(lon.max()) + pad),
                min(89.9, float(lat.max()) + pad),
            )
        else:
            catalog_bounds = tuple(float(v) for v in catalog_bounds)
        self.catalog_bounds = catalog_bounds
        count = end - start + 1
        if self._skip_dark_hours:
            self._capture_profile, self._capture_radiation = _capture_hour_masks(run, start, end, catalog_bounds)
        else:
            self._capture_profile = np.ones(count, dtype=bool)
            self._capture_radiation = np.ones(count, dtype=bool)
        shape = (count, len(self.ids))
        self.env = np.full((*shape, len(PROFILE_FIELDS), len(ALTITUDES)), np.nan, np.float32)
        self.rad = np.full((*shape, BANDS, len(RADIATION_FIELDS)), np.nan, np.float32)
        snow_dtype = np.uint16 if self.band_count.max() <= np.iinfo(np.uint16).max else np.int32
        self.snow = np.zeros((*shape, BANDS, len(SNOW_EDGES_M) + 1), snow_dtype)

    def _build_regions(self):
        return csr_matrix(
            (np.ones(len(self.member), np.float32), (self.band // BANDS, self.member)),
            shape=(len(self.ids), len(self.cells)),
        )

    def _fallback_tables(self):
        if self.lower is not None and self.weight is not None and self.regions is not None:
            return self.lower, self.weight, self.regions
        with np.load(self._asset_path, allow_pickle=False) as data:
            lower = data["lower"]
            weight = data["weight"]
        return lower, weight, self._build_regions()

    def needs_profile(self, horizon):
        step = horizon - self.start
        return 0 <= step < len(self._capture_profile) and bool(self._capture_profile[step])

    def needs_radiation(self, horizon):
        step = horizon - self.start
        return 0 <= step < len(self._capture_radiation) and bool(self._capture_radiation[step])

    def needs_snow(self, horizon):
        return self.needs_profile(horizon)

    def _profile(self, field):
        array = field.squeeze()
        cell_dim = array["latitude"].dims[0]
        level_dim, = (dim for dim in array.dims if dim != cell_dim)
        if not np.array_equal(array[level_dim], self.levels):
            raise ValueError(f"unexpected model levels in {field.name}")
        return array.transpose(level_dim, cell_dim).values

    def _reduce_profile(self, values, output, *, pressure):
        if self.projection is not None:
            native = values.ravel(order="C")
            averaged = (self.projection @ native).reshape(-1, len(self.ids)).T
            if np.isfinite(averaged).all():
                if pressure:
                    averaged /= np.float32(100)
                np.copyto(output, averaged, where=self.projected)
                return
            self.fallback_count += 1
            if self._log is not None:
                self._log(
                    f"Regional column NaN fallback triggered for {self.models[0]} {self.models[1]} "
                    f"(count={self.fallback_count})",
                    "WARNING",
                )
        lower, weight, regions = self._fallback_tables()
        selected = values[:, self.cells]
        # Restrict temporaries to a few target altitudes at a time.
        if pressure:
            selected /= np.float32(100)
        cells = np.arange(len(self.cells))[None, :]
        for start in range(0, len(ALTITUDES), 8):
            sl = slice(start, start + 8)
            k, w = lower[sl], weight[sl]
            low, high = selected[k, cells], selected[k - 1, cells]
            interpolated = low + (high - low) * w
            valid = np.isfinite(interpolated)
            counts = regions @ valid.T.astype(np.float32)
            totals = regions @ np.where(valid, interpolated, 0).T
            np.divide(totals, counts, out=output[:, sl], where=counts > 0)

    def _surface_values(self, values):
        flat = np.asarray(values).squeeze()
        if flat.shape != (self.ncells,):
            raise ValueError("surface field does not match the ICON grid")
        return flat[self.cells[self.member]]

    def append(self, horizon, fields, radiation):
        step = horizon - self.start
        if self.needs_profile(horizon):
            for i, name in enumerate(PROFILE_FIELDS):
                if name in fields:
                    values = self._profile(fields[name]).astype(np.float32, copy=False)
                    if name == "P" and fields[name].attrs.get("units") != "Pa":
                        raise ValueError("native pressure must be in Pa")
                    self._reduce_profile(values, self.env[step, :, i], pressure=name == "P")
                    # Packed wind fields materialize here. Release one dense
                    # cube before decoding the next (350 MiB on CH1).
                    del values
        if radiation and self.needs_radiation(horizon):
            size = len(self.ids) * BANDS
            for i, name in enumerate(RADIATION_FIELDS):
                if name in radiation:
                    values = self._surface_values(radiation[name])
                    valid = np.isfinite(values)
                    counts = np.bincount(self.band[valid], minlength=size)
                    totals = np.bincount(self.band[valid], values[valid], minlength=size)
                    result = np.full(size, np.nan, np.float32)
                    np.divide(totals, counts, out=result, where=(counts > 0) & (counts == self.band_count.ravel()))
                    self.rad[step, :, :, i] = result.reshape(len(self.ids), BANDS)

    def append_snow(self, horizon, snow):
        if not self.needs_snow(horizon):
            return
        values = self._surface_values(snow)
        valid = np.isfinite(values) & (values >= 0)
        bins = np.searchsorted(SNOW_EDGES_M, values[valid], side="left")
        nbins = len(SNOW_EDGES_M) + 1
        counts = np.bincount(self.band[valid] * nbins + bins, minlength=len(self.ids) * BANDS * nbins)
        self.snow[horizon - self.start] = counts.reshape(len(self.ids), BANDS, nbins)

    def finalize(self):
        size = self.env.nbytes + self.rad.nbytes + self.snow.nbytes
        if self.attempt and shutil.disk_usage(self.output.parent).free < MIN_FREE_BYTES + size:
            raise OSError("regional capture would exceed its free disk space reserve")
        policy = "daylight-v1" if self._skip_dark_hours else "all-hours-v1"
        with atomic_binary(self.output) as target:
            np.savez(target, version=SCHEMA_VERSION, model=self.models[0], run=self.models[1],
                     ids=self.ids, geometry_sha256=self.geometry_sha256, grid_identity=self.grid_identity,
                     horizons=np.arange(self.start, self.end + 1), altitudes=ALTITUDES,
                     profile_fields=PROFILE_FIELDS, band_count=self.band_count, band_z=self.band_z,
                     env=self.env, rad=self.rad, snow=self.snow, snow_edges_m=SNOW_EDGES_M,
                     capture_policy=policy, catalog_bounds=np.asarray(self.catalog_bounds, dtype=np.float64))
