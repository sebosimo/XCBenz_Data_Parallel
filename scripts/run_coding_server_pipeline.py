#!/usr/bin/env python3
"""Prototype local forecast runner for the Hetzner coding server.

This mirrors the GitHub Actions workflow shape without requiring GitHub-hosted
runners. It starts the same fetch job families locally, adds CH1 map chunks, and
uses a lightweight /proc resource monitor to avoid launching new heavy jobs when
the coding server is already saturated.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline_orchestration.job_plan import PlannedChunk, build_job_plan, expected_horizon_count  # noqa: E402
from pipeline_orchestration.model_reuse import (  # noqa: E402
    MODEL_FIELDS,
    ModelReuseStore,
    generation_identities,
    merge_reused_profiles,
)

DEFAULT_REPOSITORY = "sebosimo/XCBenz_Data_Parallel"
DEFAULT_DATA_BRANCH = "data-web"
DEFAULT_DATA_HOST_BASE_URL = "https://data.xcbenz.com"
STATIC_ASSETS = (
    (
        "ch1",
        "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-forecasting-icon-ch1/assets",
        ("vertical_constants_icon-ch1-eps.grib2", "horizontal_constants_icon-ch1-eps.grib2"),
    ),
    (
        "ch2",
        "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-forecasting-icon-ch2/assets",
        ("vertical_constants_icon-ch2-eps.grib2", "horizontal_constants_icon-ch2-eps.grib2"),
    ),
)
RUN_MODE_CHOICES = (
    "force-refresh",
    "standard",
    "deploy-data-host",
    "standard-deploy-data-host",
)
TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Job:
    name: str
    command: list[str]
    env: dict[str, str]


@dataclass
class ResourceSnapshot:
    cpu_percent: float | None
    load1: float | None
    mem_available_mb: float | None
    mem_total_mb: float | None
    disk_used_mb: float | None
    disk_total_mb: float | None
    active_jobs: int


def now_label() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    print(f"{now_label()} [local-pipeline] {message}", flush=True)


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise SystemExit(f"{name} must be boolean-like, got {raw!r}")


def parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from exc


def parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} must be a number, got {raw!r}") from exc


def python_command(raw: str) -> list[str]:
    parts = shlex.split(raw)
    if not parts:
        raise SystemExit("Python command is empty")
    return parts


def safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value)


def is_deploy_mode(run_mode: str) -> bool:
    return run_mode in {"deploy-data-host", "standard-deploy-data-host"}


def is_force_refresh(run_mode: str) -> bool:
    return run_mode in {"force-refresh", "deploy-data-host"}


def raw_data_branch_url(repository: str, data_branch: str) -> str:
    return f"https://raw.githubusercontent.com/{repository}/{data_branch}"


@contextlib.contextmanager
def local_lock(lock_file: str):
    if os.name != "posix":
        yield
        return

    import fcntl

    path = Path(lock_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"another local forecast pipeline is already running; lock={lock_file}")
            raise SystemExit(0)
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        yield


class ResourceMonitor:
    def __init__(
        self,
        *,
        sample_seconds: float,
        max_cpu_percent: float,
        max_load_percent: float,
        min_available_mb: float,
        job_reserve_mb: int = 0,
    ) -> None:
        self.sample_seconds = sample_seconds
        self.max_cpu_percent = max_cpu_percent
        self.max_load_percent = max_load_percent
        self.min_available_mb = min_available_mb
        if job_reserve_mb < 0:
            raise ValueError("job reserve cannot be negative")
        self.job_reserve_mb = job_reserve_mb
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cpu_times: tuple[int, int] | None = None
        self._snapshot = ResourceSnapshot(None, None, None, None, None, None, 0)
        self._disk_baseline_mb: float | None = None
        self._disk_peak_mb: float | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="resource-monitor", daemon=True)
        self._thread.start()
        self.sample_once(log_sample=True)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.sample_once(log_sample=False)

    def disk_high_water(self) -> tuple[float | None, float | None, float | None]:
        with self._lock:
            baseline = self._disk_baseline_mb
            peak = self._disk_peak_mb
        delta = None if baseline is None or peak is None else max(0.0, peak - baseline)
        return baseline, peak, delta

    def log_disk_high_water(self) -> None:
        baseline, peak, delta = self.disk_high_water()
        if baseline is None or peak is None or delta is None:
            log("resource high_water filesystem disk measurement unavailable")
            return
        log(
            "resource high_water "
            f"filesystem_used_baseline={baseline:.0f} MB "
            f"filesystem_used_peak={peak:.0f} MB "
            f"filesystem_used_delta={delta:.0f} MB"
        )

    def set_active_jobs(self, count: int) -> None:
        with self._lock:
            self._snapshot.active_jobs = count

    def snapshot(self) -> ResourceSnapshot:
        with self._lock:
            return ResourceSnapshot(**self._snapshot.__dict__)

    @staticmethod
    def _container_available_mb(root: Path = Path("/sys/fs/cgroup")) -> float | None:
        # A private cgroup v2 namespace exposes the worker's own limit here.
        limit = (root / "memory.max").read_text().strip()
        if limit == "max":
            return None
        current = int((root / "memory.current").read_text())
        stats = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
        reclaimable = min(current, int(stats.get("inactive_file", 0)))
        return (int(limit) - current + reclaimable) / 2**20

    def _growth_mb(self, pids: list[int]) -> float:
        # Charge one full launch and any unallocated part of active jobs.
        required = float(self.job_reserve_mb)
        for pid in pids:
            try:
                status = Path(f"/proc/{pid}/status").read_text()
                rss = next(float(line.split()[1]) / 1024 for line in status.splitlines()
                           if line.startswith("VmRSS:"))
            except (OSError, StopIteration, ValueError, IndexError):
                rss = 0.0
            required += max(0.0, self.job_reserve_mb - rss)
        return required

    def can_start_job(self, pids: list[int]) -> tuple[bool, list[str]]:
        snap = self.snapshot()
        reasons: list[str] = []
        # Refresh only RAM here. Back-to-back CPU samples corrupt the interval estimate.
        growth = self._growth_mb(pids) if self.job_reserve_mb else 0
        available, _ = self._read_memory_mb()
        required = self.min_available_mb + growth
        if available is None and self.job_reserve_mb:
            reasons.append("host memory unavailable")
        elif available is not None and available < required:
            reasons.append(f"available RAM {available:.0f} MiB < floor plus growth {required:.0f} MiB")
        if self.job_reserve_mb:
            try:
                room = self._container_available_mb()
                if room is not None and room < growth:
                    reasons.append(f"container headroom {room:.0f} MiB < growth {growth:.0f} MiB")
            except (OSError, ValueError):
                reasons.append("cannot read cgroup v2 memory budget")
        if snap.cpu_percent is not None and snap.cpu_percent > self.max_cpu_percent:
            reasons.append(f"CPU {snap.cpu_percent:.1f}% > limit {self.max_cpu_percent:.1f}%")
        if snap.load1 is not None:
            cpus = max(1, os.cpu_count() or 1)
            load_percent = 100.0 * snap.load1 / cpus
            if load_percent > self.max_load_percent:
                reasons.append(f"load {load_percent:.1f}% of CPU count > limit {self.max_load_percent:.1f}%")
        return not reasons, reasons

    def _loop(self) -> None:
        while not self._stop.wait(self.sample_seconds):
            self.sample_once(log_sample=True)

    def sample_once(self, *, log_sample: bool) -> None:
        cpu_percent = self._read_cpu_percent()
        load1 = self._read_load1()
        mem_available_mb, mem_total_mb = self._read_memory_mb()
        disk_used_mb, disk_total_mb = self._read_disk_mb()
        with self._lock:
            active_jobs = self._snapshot.active_jobs
            if disk_used_mb is not None:
                if self._disk_baseline_mb is None:
                    self._disk_baseline_mb = disk_used_mb
                self._disk_peak_mb = max(self._disk_peak_mb or disk_used_mb, disk_used_mb)
            self._snapshot = ResourceSnapshot(
                cpu_percent=cpu_percent,
                load1=load1,
                mem_available_mb=mem_available_mb,
                mem_total_mb=mem_total_mb,
                disk_used_mb=disk_used_mb,
                disk_total_mb=disk_total_mb,
                active_jobs=active_jobs,
            )
        if log_sample:
            parts = [f"active_jobs={active_jobs}"]
            if cpu_percent is not None:
                parts.append(f"cpu={cpu_percent:.1f}%")
            if load1 is not None:
                parts.append(f"load1={load1:.2f}")
            if mem_available_mb is not None and mem_total_mb is not None:
                parts.append(f"ram_available={mem_available_mb:.0f}/{mem_total_mb:.0f} MB")
            if disk_used_mb is not None and disk_total_mb is not None:
                parts.append(f"disk_used={disk_used_mb:.0f}/{disk_total_mb:.0f} MB")
            log("resource " + " ".join(parts))

    def _read_cpu_percent(self) -> float | None:
        stat_path = Path("/proc/stat")
        if not stat_path.exists():
            return None
        try:
            first = stat_path.read_text(encoding="utf-8").splitlines()[0]
            parts = [int(value) for value in first.split()[1:]]
        except Exception:
            return None
        if len(parts) < 5:
            return None
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        previous = self._last_cpu_times
        self._last_cpu_times = (idle, total)
        if previous is None:
            return None
        prev_idle, prev_total = previous
        total_delta = total - prev_total
        idle_delta = idle - prev_idle
        if total_delta <= 0:
            return None
        return max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))

    @staticmethod
    def _read_load1() -> float | None:
        try:
            return float(os.getloadavg()[0])
        except (AttributeError, OSError):
            return None

    @staticmethod
    def _read_memory_mb() -> tuple[float | None, float | None]:
        meminfo = Path("/proc/meminfo")
        if not meminfo.exists():
            return None, None
        values: dict[str, float] = {}
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                key, rest = line.split(":", 1)
                values[key] = float(rest.strip().split()[0]) / 1024.0
        except Exception:
            return None, None
        return values.get("MemAvailable"), values.get("MemTotal")

    @staticmethod
    def _read_disk_mb() -> tuple[float | None, float | None]:
        try:
            usage = shutil.disk_usage(REPO_ROOT)
        except OSError:
            return None, None
        divisor = 1024.0 * 1024.0
        return usage.used / divisor, usage.total / divisor


def run_checked(
    label: str,
    command: list[str],
    *,
    env: dict[str, str],
    log_dir: Path,
    allow_failure: bool = False,
) -> subprocess.CompletedProcess[str]:
    log_path = log_dir / f"{safe_name(label)}.log"
    log(f"start {label}; log={log_path}")
    completed = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    log_path.write_text(completed.stdout or "", encoding="utf-8")
    if label == "deploy-data-host":
        for line in (completed.stdout or "").splitlines():
            if line.startswith(("[publish-time] ", '{"account_used_bytes":')):
                log(line)
    if completed.returncode != 0 and not allow_failure:
        raise SystemExit(f"{label} failed with exit {completed.returncode}; see {log_path}")
    if completed.returncode != 0:
        log(f"{label} failed with exit {completed.returncode}; continuing by request")
    else:
        log(f"done {label}")
    return completed


def safe_rmtree(path: Path) -> None:
    resolved = path.resolve()
    repo = REPO_ROOT.resolve()
    if resolved == repo or repo not in resolved.parents:
        raise RuntimeError(f"refusing to remove path outside repository: {resolved}")
    if path.exists():
        shutil.rmtree(path)


def parse_output_file(path: Path) -> dict[str, str]:
    outputs: dict[str, str] = {}
    if not path.exists():
        return outputs
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        outputs[key.strip()] = value.strip()
    return outputs


def run_preflight(args: argparse.Namespace, env: dict[str, str], log_dir: Path, py: list[str]) -> dict[str, str]:
    if args.ch1_run_tag and args.ch2_run_tag:
        return {
            "should_run": "true",
            "should_run_ch1": "true",
            "should_run_ch2": "true",
            "reason": "manual_run_tags",
            "latest_ch1": args.ch1_run_tag,
            "latest_ch2": args.ch2_run_tag,
        }

    output_file = log_dir / "preflight_outputs.txt"
    preflight_env = dict(env)
    preflight_env.update(
        {
            "FORCE_REFRESH": "true" if is_force_refresh(args.run_mode) else "false",
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_REPOSITORY": args.repository,
            "DATA_BRANCH": args.data_branch,
        }
    )
    run_checked(
        "preflight",
        [*py, "scripts/preflight_runs.py"],
        env=preflight_env,
        log_dir=log_dir,
    )
    return parse_output_file(output_file)


def order_combined_jobs(ch1_jobs: list[Job], ch2_jobs: list[Job], order: str) -> list[Job]:
    if order == "interleave":
        return [*ch1_jobs[:2], *ch2_jobs[:2], *ch1_jobs[2:], *ch2_jobs[2:]]
    return [*ch1_jobs, *ch2_jobs]


def map_output_roots(model: str, chunk: PlannedChunk) -> dict[str, str]:
    prefix = "CH1" if model == "ch1" else "CH2"
    roots = chunk.roots()
    return {
        f"{prefix}_WIND_MAP_OUT_ROOT": roots["wind_root"],
        f"{prefix}_SUNSHINE_MAP_OUT_ROOT": roots["sunshine_root"],
        f"{prefix}_RAIN_MAP_OUT_ROOT": roots["rain_root"],
        f"{prefix}_SUNRAIN_MAP_OUT_ROOT": roots["sunrain_root"],
        f"{prefix}_CLOUD_MAP_OUT_ROOT": roots["cloud_root"],
    }


def base_pipeline_env(args: argparse.Namespace, deploy: bool) -> dict[str, str]:
    env = os.environ.copy()
    web_data_root = args.web_export_data_root
    if not web_data_root:
        web_data_root = args.data_host_base_url if deploy else raw_data_branch_url(args.repository, args.data_branch)
    env.update(
        {
            "FORCE_REFRESH": "true" if is_force_refresh(args.run_mode) else "false",
            "DATA_BRANCH": args.data_branch,
            "DATA_HOST_BASE_URL": args.data_host_base_url,
            "WEB_EXPORT_DATA_ROOT": web_data_root,
            "DOWNLOAD_WORKERS": str(args.download_workers),
            # The exporter must expect the same profile chunks as the fetch
            # plan, including CLI overrides of inherited environment values.
            "XCBENZ_CH1_CHUNK_SIZE": str(args.ch1_chunk_size if args.job_layout == "combined" else 0),
            "XCBENZ_CH2_CHUNK_SIZE": str(args.ch2_chunk_size),
            "XCBENZ_FETCH_HORIZON_BATCH": "true",
            "XCBENZ_PREFETCH_NEXT_HORIZON": "true" if args.prefetch_next_horizon else "false",
            "XCBENZ_RELEASE_PROFILE_ONLY_FIELDS": "true" if args.release_profile_only_fields else "false",
            "ENABLE_WIND_MAPS": "true",
            "ENABLE_WIND_MAPS_CH1": "true",
            "ENABLE_WIND_MAPS_CH2": "true",
            "ENABLE_SUNSHINE_MAPS": "true",
            "ENABLE_RAIN_MAPS": "true",
            "ENABLE_RAIN_MAPS_CH1": "true",
            "ENABLE_RAIN_MAPS_CH2": "true",
            "ENABLE_SUNRAIN_MAPS": "true",
            "ENABLE_SUNRAIN_MAPS_CH1": "true",
            "ENABLE_SUNRAIN_MAPS_CH2": "true",
            "ENABLE_CLOUD_MAPS": "true",
            "ENABLE_CLOUD_MAPS_CH1": "true",
            "ENABLE_CLOUD_MAPS_CH2": "true",
            "WIND_MAP_MAX_SECONDS": "0",
        }
    )
    return env


def disable_maps(env: dict[str, str], model: str) -> None:
    env.update(
        {
            "ENABLE_WIND_MAPS": "false",
            f"ENABLE_WIND_MAPS_{model.upper()}": "false",
            "ENABLE_SUNSHINE_MAPS": "false",
            "ENABLE_RAIN_MAPS": "false",
            "ENABLE_SUNRAIN_MAPS": "false",
            "ENABLE_CLOUD_MAPS": "false",
            f"ENABLE_CLOUD_MAPS_{model.upper()}": "false",
        }
    )


def job_env(base: dict[str, str], run_dir: Path, name: str) -> dict[str, str]:
    env = dict(base)
    env["XCBENZ_FETCH_TMP_DIR"] = str(run_dir / "tmp" / safe_name(name))
    # Concurrent first imports in an empty container race on the default
    # Earthkit configuration and can leave a worker with a private umask.
    if not (Path.home() / ".config/earthkit/data/config.yaml").exists():
        env.setdefault("EARTHKIT_DATA_CONFIG_FILE", str(
            run_dir / "earthkit" / safe_name(name) / "config.yaml"
        ))
    return env


def build_jobs(
    *,
    args: argparse.Namespace,
    base: dict[str, str],
    run_dir: Path,
    py: list[str],
    latest_ch1: str,
    latest_ch2: str,
) -> list[Job]:
    jobs: list[Job] = []
    plan = build_job_plan(
        latest_ch1,
        latest_ch2,
        ch1_chunk_size=args.ch1_chunk_size,
        ch2_chunk_size=args.ch2_chunk_size,
    )

    if args.job_layout == "combined":
        ch1_jobs: list[Job] = []
        ch2_jobs: list[Job] = []
        for chunk in plan.ch1.coding_server.map_chunks:
            start, end, cid = chunk.start, chunk.end, chunk.id
            name = f"ch1-combined-{cid}"
            env = job_env(base, run_dir, name)
            env.update(
                {
                    "CH1_RUN_TAG": latest_ch1,
                    "CH1_PROFILE_MODE": "direct-chunk",
                    "CH1_PROFILE_CHUNK_ID": cid,
                    "CH1_HORIZON_START": str(start),
                    "CH1_HORIZON_END": str(end),
                    "CH1_REQUIRE_FULL_HORIZON_RUN": "true",
                    **map_output_roots("ch1", chunk),
                }
            )
            ch1_jobs.append(Job(name, [*py, "fetch_data.py"], env))

        for chunk in plan.ch2.coding_server.map_chunks:
            start, end, cid = chunk.start, chunk.end, chunk.id
            name = f"ch2-combined-{cid}"
            env = job_env(base, run_dir, name)
            env.update(
                {
                    "CH2_RUN_TAG": latest_ch2,
                    "CH2_PROFILE_MODE": "direct-chunk",
                    "CH2_PROFILE_CHUNK_ID": cid,
                    "CH2_HORIZON_START": str(start),
                    "CH2_HORIZON_END": str(end),
                    "CH2_REQUIRE_FULL_HORIZON_RUN": "true",
                    **map_output_roots("ch2", chunk),
                }
            )
            ch2_jobs.append(Job(name, [*py, "fetch_data_ch2.py"], env))

        return order_combined_jobs(ch1_jobs, ch2_jobs, args.combined_job_order)

    for chunk in plan.ch1.coding_server.map_chunks:
        start, end, cid = chunk.start, chunk.end, chunk.id
        name = f"ch1-map-{cid}"
        env = job_env(base, run_dir, name)
        env.update(
            {
                "CH1_RUN_TAG": latest_ch1,
                "CH1_PROFILE_MODE": "none",
                "CH1_HORIZON_START": str(start),
                "CH1_HORIZON_END": str(end),
                "CH1_REQUIRE_FULL_HORIZON_RUN": "true",
                **map_output_roots("ch1", chunk),
            }
        )
        jobs.append(Job(name, [*py, "fetch_data.py"], env))

    for chunk in plan.ch1.coding_server.profile_chunks:
        start, end, cid = chunk.start, chunk.end, chunk.id
        name = f"ch1-profile-{cid}"
        env = job_env(base, run_dir, name)
        env.update(
            {
                "CH1_RUN_TAG": latest_ch1,
                "CH1_PROFILE_MODE": "direct-chunk",
                "CH1_PROFILE_CHUNK_ID": cid,
                "CH1_HORIZON_START": str(start),
                "CH1_HORIZON_END": str(end),
                "CH1_REQUIRE_FULL_HORIZON_RUN": "true",
            }
        )
        disable_maps(env, "CH1")
        jobs.append(Job(name, [*py, "fetch_data.py"], env))

    for chunk in plan.ch2.coding_server.map_chunks:
        start, end, cid = chunk.start, chunk.end, chunk.id
        name = f"ch2-map-{cid}"
        env = job_env(base, run_dir, name)
        env.update(
            {
                "CH2_RUN_TAG": latest_ch2,
                "CH2_PROFILE_MODE": "none",
                "CH2_HORIZON_START": str(start),
                "CH2_HORIZON_END": str(end),
                "CH2_REQUIRE_FULL_HORIZON_RUN": "true",
                **map_output_roots("ch2", chunk),
            }
        )
        jobs.append(Job(name, [*py, "fetch_data_ch2.py"], env))

    for chunk in plan.ch2.coding_server.profile_chunks:
        start, end, cid = chunk.start, chunk.end, chunk.id
        name = f"ch2-profile-{cid}"
        env = job_env(base, run_dir, name)
        env.update(
            {
                "CH2_RUN_TAG": latest_ch2,
                "CH2_PROFILE_MODE": "direct-chunk",
                "CH2_PROFILE_CHUNK_ID": cid,
                "CH2_HORIZON_START": str(start),
                "CH2_HORIZON_END": str(end),
                "CH2_REQUIRE_FULL_HORIZON_RUN": "true",
            }
        )
        disable_maps(env, "CH2")
        jobs.append(Job(name, [*py, "fetch_data_ch2.py"], env))

    return jobs


def auto_max_jobs(job_count: int) -> int:
    cpus = os.cpu_count() or 2
    return min(job_count, max(2, cpus - 1))


def run_parallel_jobs(
    jobs: list[Job],
    *,
    max_jobs: int,
    max_ch1_jobs: int = 0,
    monitor: ResourceMonitor,
    log_dir: Path,
) -> None:
    pending = list(jobs)
    running: dict[str, tuple[subprocess.Popen[Any], Any, Path]] = {}
    failures: list[tuple[str, int, Path]] = []
    last_wait_reason = ""
    idle_since = None

    while pending or running:
        for name, (proc, handle, job_log) in list(running.items()):
            rc = proc.poll()
            if rc is None:
                continue
            handle.close()
            running.pop(name)
            monitor.set_active_jobs(len(running))
            if rc == 0:
                log(f"done {name}; log={job_log}")
            else:
                log(f"failed {name} exit={rc}; log={job_log}")
                failures.append((name, rc, job_log))

        if failures:
            pending.clear()

        while pending and len(running) < max_jobs:
            ok, reasons = monitor.can_start_job([proc.pid for proc, _, _ in running.values()])
            if not ok:
                if not running and monitor.job_reserve_mb:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= 600:
                        raise SystemExit("Resource admission blocked for 10 minutes: " + "; ".join(reasons))
                reason = "; ".join(reasons)
                if reason != last_wait_reason:
                    log(f"waiting to start more jobs: {reason}")
                    last_wait_reason = reason
                break
            last_wait_reason = ""
            idle_since = None
            job_index = 0
            if max_ch1_jobs > 0:
                active_ch1 = sum(1 for name in running if name.startswith("ch1-"))
                if active_ch1 >= max_ch1_jobs:
                    job_index = next(
                        (idx for idx, candidate in enumerate(pending) if not candidate.name.startswith("ch1-")),
                        -1,
                    )
                    if job_index < 0:
                        reason = f"active CH1 jobs {active_ch1} >= cap {max_ch1_jobs}"
                        if reason != last_wait_reason:
                            log(f"waiting to start more jobs: {reason}")
                            last_wait_reason = reason
                        break
            job = pending.pop(job_index)
            job_log = log_dir / f"{safe_name(job.name)}.log"
            handle = job_log.open("w", encoding="utf-8")
            handle.write(f"{now_label()} command: {' '.join(job.command)}\n")
            handle.flush()
            log(f"start {job.name}; log={job_log}")
            proc = subprocess.Popen(
                job.command,
                cwd=REPO_ROOT,
                env=job.env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                text=True,
            )
            running[job.name] = (proc, handle, job_log)
            monitor.set_active_jobs(len(running))

        if pending or running:
            time.sleep(2)

    if failures:
        details = ", ".join(f"{name}=exit{rc}" for name, rc, _path in failures)
        raise SystemExit(f"fetch job failure(s): {details}")


def restore_web_exports(args: argparse.Namespace, env: dict[str, str], log_dir: Path) -> None:
    run_checked(
        "restore-data-branch-fetch",
        ["git", "fetch", "--depth=1", "origin", args.data_branch],
        env=env,
        log_dir=log_dir,
        allow_failure=True,
    )
    run_checked(
        "restore-web-exports",
        ["git", "checkout", "FETCH_HEAD", "--", "web_exports/"],
        env=env,
        log_dir=log_dir,
        allow_failure=True,
    )
    run_checked(
        "restore-web-exports-reset-index",
        ["git", "reset", "HEAD", "--", "web_exports/"],
        env=env,
        log_dir=log_dir,
        allow_failure=True,
    )


def load_asset_index(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "XCBenz_Data_Parallel/local-runner"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8")).get("assets", {})


def find_asset_url(assets: Any, filename: str) -> str | None:
    if isinstance(assets, dict):
        payload = assets.get(filename) or {}
        href = payload.get("href") if isinstance(payload, dict) else None
        return str(href) if href else None
    if isinstance(assets, list):
        for item in assets:
            if isinstance(item, dict) and item.get("id") == filename:
                href = item.get("href")
                return str(href) if href else None
    return None


def download_asset(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "XCBenz_Data_Parallel/local-runner"})
    with urllib.request.urlopen(request, timeout=60) as response, tmp.open("wb") as handle:
        shutil.copyfileobj(response, handle, length=1024 * 1024)
    tmp.replace(target)


def prewarm_static_data(log_dir: Path) -> None:
    static_dir = REPO_ROOT / "static_data"
    static_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "prewarm-static-data.log"
    with log_path.open("w", encoding="utf-8") as handle:
        for model, assets_url, filenames in STATIC_ASSETS:
            handle.write(f"{now_label()} {model} assets {assets_url}\n")
            assets = load_asset_index(assets_url)
            for filename in filenames:
                target = static_dir / filename
                if target.exists() and target.stat().st_size > 0:
                    handle.write(f"{now_label()} exists {target}\n")
                    continue
                href = find_asset_url(assets, filename)
                if not href:
                    raise SystemExit(f"Could not find static asset {filename} in {assets_url}; see {log_path}")
                handle.write(f"{now_label()} downloading {href} -> {target}\n")
                handle.flush()
                download_asset(href, target)
                handle.write(f"{now_label()} wrote {target} bytes={target.stat().st_size}\n")
    log(f"static data prewarmed; log={log_path}")


def value_tile_run_selection(ch1_run: str, ch2_run: str) -> str:
    return f"icon-ch1={ch1_run},icon-ch2={ch2_run}"


def validation_signature(components: dict[str, str]) -> str:
    """Static GRIB headers rotate independently of generator and format changes."""
    return json.dumps({key: components[key] for key in ("source", "runtime", "policy", "settings")},
                      sort_keys=True)


def hydrate_forecast_history(
    env: dict[str, str],
    log_dir: Path,
    *,
    latest_ch1: str,
    latest_ch2: str,
) -> None:
    run_checked(
        "hydrate-forecast-history",
        [
            "bash",
            "scripts/hydrate_forecast_history_infomaniak.sh",
            latest_ch1,
            latest_ch2,
        ],
        env=env,
        log_dir=log_dir,
    )


def serial_publish_steps(
    args: argparse.Namespace,
    env: dict[str, str],
    log_dir: Path,
    py: list[str],
    *,
    latest_ch1: str,
    latest_ch2: str,
    reused_models: dict[str, dict] | None = None,
) -> None:
    run_checked("merge-map-chunks", [*py, "scripts/merge_map_chunks.py"], env=env, log_dir=log_dir)
    run_checked("apply-retention", [*py, "scripts/apply_retention.py"], env=env, log_dir=log_dir)
    run_checked("generate-combined-manifest", [*py, "generate_combined_manifest.py"], env=env, log_dir=log_dir)
    if reused_models:
        merge_reused_profiles(REPO_ROOT / "manifest.json", reused_models)

    staging = ("web_exports/web_exports_staging"
               if env.get("XCBENZ_VOLUME_STAGING", "true").lower() == "true" else "web_exports_staging")
    generate_env = dict(env)
    generate_env.setdefault("XCBENZ_TILE_WORKERS", "4")
    generate_env.update(
        {
            "WIND_WEB_LEVELS": "10m_AGL,800m_AGL,1000m_AMSL,1500m_AMSL,2000m_AMSL,2500m_AMSL,3000m_AMSL,4000m_AMSL",
            "WEB_EXPORT_DIR": staging,
            "WEB_EXPORT_URL_PREFIX": "web_exports",
            "VALUE_TILE_GENERATE_RUNS": value_tile_run_selection(latest_ch1, latest_ch2),
            "VALUE_TILE_VALIDATE_GENERATED": "false",
        }
    )
    if reused_models:
        generate_env["VALUE_TILE_GENERATE_RUNS"] = ",".join(
            f"icon-{model}={run}" for model, run in (("ch1", latest_ch1), ("ch2", latest_ch2))
            if model not in reused_models
        )
    if len(reused_models or {}) == 2:
        # A retry after successful local validation can reuse both models.
        # No map sources exist in this case, so do not invoke tile generation.
        staging_root = REPO_ROOT / staging
        staging_root.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "locations.json", staging_root / "locations.json")
    else:
        run_checked("generate-web-exports", [*py, "generate_web_exports.py"], env=generate_env, log_dir=log_dir)

    retention_env = dict(env)
    retention_env.update(
        {
            "WEB_EXPORT_STAGING_DIR": staging,
            "WEB_EXPORT_DIR": "web_exports",
        }
    )
    run_checked("apply-web-retention", [*py, "scripts/apply_web_retention.py"], env=retention_env, log_dir=log_dir)

    validate_env = dict(env)
    validate_env["EXPECTED_WEB_EXPORT_DATA_ROOT"] = env["WEB_EXPORT_DATA_ROOT"]
    validate_env["VALUE_TILE_FULL_VALIDATION_RUNS"] = value_tile_run_selection(latest_ch1, latest_ch2)
    if env.get("VALUE_TILE_VALIDATION_MODE") == "full":
        validate_env.pop("VALUE_TILE_FULL_VALIDATION_RUNS")
    run_checked("validate-outputs", [*py, "scripts/validate_outputs.py"], env=validate_env, log_dir=log_dir)


def deploy_outputs(args: argparse.Namespace, env: dict[str, str], log_dir: Path, py: list[str]) -> None:
    deploy_env = dict(env)
    deploy_env["DATA_HOST_BASE_URL"] = args.data_host_base_url
    run_checked(
        "deploy-data-host",
        ["bash", "scripts/deploy_data_infomaniak.sh"],
        env=deploy_env,
        log_dir=log_dir,
    )
    if not args.skip_remote_validate:
        validate_env = dict(env)
        validate_env["DATA_BASE_URL"] = args.data_host_base_url
        run_checked(
            "validate-remote-web-exports",
            [*py, "scripts/validate_remote_web_exports.py"],
            env=validate_env,
            log_dir=log_dir,
        )


def seal_regional_captures(env: dict[str, str], runs: dict[str, str], attempt: str) -> None:
    root = env.get("XCBENZ_THERMAL_COLUMNS_DIR", "").strip()
    if not root or not env.get("XCBENZ_THERMAL_GRID_DIR", "").strip():
        return
    models = {part.strip() for part in env.get("XCBENZ_THERMAL_MODELS", "ch2").split(",")}
    try:
        from forecast_fetch.regional_columns import seal_capture
    except Exception as exc:
        log(f"Regional capture sealing unavailable: {exc}")
        return
    for model, run in runs.items():
        if model in models:
            try:
                if seal_capture(Path(root), model, run, expected_horizon_count(model, run) - 1, attempt=attempt):
                    log(f"Regional capture ready: {model} {run}")
                else:
                    log(f"Regional capture incomplete: {model} {run}")
            except Exception as exc:
                log(f"Regional capture could not be sealed: {model} {run}: {exc}")


def push_data_branch_snapshot(args: argparse.Namespace, env: dict[str, str], log_dir: Path, run_dir: Path) -> None:
    source = REPO_ROOT / "web_exports"
    if not (source / "manifest.json").exists():
        raise SystemExit("Cannot push data branch: web_exports/manifest.json is missing")

    remote = subprocess.check_output(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=REPO_ROOT,
        text=True,
    ).strip()
    if not remote:
        raise SystemExit("Cannot push data branch: remote.origin.url is not configured")

    push_dir = run_dir / "data-branch-push"
    safe_rmtree(push_dir) if push_dir.exists() else None
    push_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, push_dir / "web_exports")

    push_env = dict(env)
    commands = [
        ("push-init", ["git", "init"]),
        ("push-remote", ["git", "remote", "add", "origin", remote]),
        ("push-branch", ["git", "checkout", "-b", "data-snapshot"]),
        ("push-user-name", ["git", "config", "user.name", "XCBenz Coding Server"]),
        ("push-user-email", ["git", "config", "user.email", "coding-server@xcbenz.local"]),
        ("push-add", ["git", "add", "-f", "web_exports/"]),
        (
            "push-commit",
            ["git", "commit", "-m", f"Web export snapshot: {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC"],
        ),
        ("push-data-branch", ["git", "push", "origin", f"HEAD:{args.data_branch}", "--force"]),
    ]
    for label, command in commands:
        log_path = log_dir / f"{label}.log"
        completed = subprocess.run(
            command,
            cwd=push_dir,
            env=push_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        log_path.write_text(completed.stdout or "", encoding="utf-8")
        if completed.returncode != 0:
            raise SystemExit(f"{label} failed with exit {completed.returncode}; see {log_path}")
    log(f"pushed web_exports snapshot to {args.data_branch}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the XCBenz forecast pipeline locally.")
    parser.add_argument("--run-mode", choices=RUN_MODE_CHOICES, default=os.getenv("XCBENZ_RUN_MODE", "standard-deploy-data-host"))
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY", DEFAULT_REPOSITORY))
    parser.add_argument("--data-branch", default=os.getenv("DATA_BRANCH", DEFAULT_DATA_BRANCH))
    parser.add_argument("--data-host-base-url", default=os.getenv("DATA_HOST_BASE_URL", DEFAULT_DATA_HOST_BASE_URL))
    parser.add_argument("--web-export-data-root", default=os.getenv("WEB_EXPORT_DATA_ROOT"))
    parser.add_argument("--python-cmd", default=os.getenv("XCBENZ_PYTHON_CMD", "uv run python"))
    parser.add_argument("--download-workers", type=int, default=parse_int_env("DOWNLOAD_WORKERS", 6))
    parser.add_argument("--max-jobs", type=int, default=parse_int_env("XCBENZ_LOCAL_MAX_JOBS", 0))
    parser.add_argument(
        "--max-ch1-jobs",
        type=int,
        default=parse_int_env("XCBENZ_LOCAL_MAX_CH1_JOBS", 0),
        help="Experimental cap for concurrently active CH1 fetch jobs; 0 disables the cap.",
    )
    parser.add_argument(
        "--ch1-chunk-size",
        type=int,
        default=parse_int_env("XCBENZ_CH1_CHUNK_SIZE", 0),
        help="Experimental CH1 horizon chunk size; 0 keeps the legacy CH1 chunks.",
    )
    parser.add_argument(
        "--ch2-chunk-size",
        type=int,
        default=parse_int_env("XCBENZ_CH2_CHUNK_SIZE", 0),
        help="Experimental CH2 horizon chunk size; 0 keeps the legacy four CH2 chunks.",
    )
    parser.add_argument(
        "--job-layout",
        choices=("split", "combined"),
        default=os.getenv("XCBENZ_JOB_LAYOUT", "split"),
        help="Use split map/profile workers or combined workers that write both products per horizon chunk.",
    )
    parser.add_argument(
        "--combined-job-order",
        choices=("ch1-first", "interleave"),
        default=os.getenv("XCBENZ_COMBINED_JOB_ORDER", "ch1-first"),
        help="Experimental ordering for combined-layout fetch jobs.",
    )
    parser.add_argument(
        "--prefetch-next-horizon",
        action="store_true",
        default=env_bool("XCBENZ_PREFETCH_NEXT_HORIZON", False),
        help="Experimentally download the next horizon while decoding the current horizon.",
    )
    parser.add_argument(
        "--release-profile-only-fields",
        action="store_true",
        default=env_bool("XCBENZ_RELEASE_PROFILE_ONLY_FIELDS", False),
        help="Experimentally free direct-profile-only fields before map accumulation.",
    )
    parser.add_argument("--max-cpu-percent", type=float, default=parse_float_env("XCBENZ_LOCAL_MAX_CPU_PERCENT", 88.0))
    parser.add_argument("--max-load-percent", type=float, default=parse_float_env("XCBENZ_LOCAL_MAX_LOAD_PERCENT", 110.0))
    parser.add_argument("--min-available-mb", type=float, default=parse_float_env("XCBENZ_LOCAL_MIN_AVAILABLE_MB", 4096.0))
    parser.add_argument("--job-reserve-mb", type=int, default=parse_int_env("XCBENZ_LOCAL_JOB_RESERVE_MB", 0),
                        help="Expected resident MiB per fetch job. Positive values require Linux cgroup v2.")
    parser.add_argument("--resource-sample-seconds", type=float, default=parse_float_env("XCBENZ_RESOURCE_SAMPLE_SECONDS", 15.0))
    parser.add_argument("--run-dir", default=os.getenv("XCBENZ_LOCAL_RUN_DIR"))
    parser.add_argument("--lock-file", default=os.getenv("XCBENZ_LOCAL_LOCK_FILE", "/run/lock/xcbenz-coding-server-forecast.lock"))
    parser.add_argument("--ch1-run-tag", default=os.getenv("CH1_RUN_TAG"))
    parser.add_argument("--ch2-run-tag", default=os.getenv("CH2_RUN_TAG"))
    parser.add_argument("--plan-only", action="store_true", help="Print the local job plan and exit before running jobs.")
    parser.add_argument("--skip-deploy", action="store_true", help="Generate and validate web_exports but do not publish them.")
    parser.add_argument("--skip-static-prewarm", action="store_true")
    parser.add_argument("--skip-remote-validate", action="store_true")
    parser.add_argument(
        "--model-reuse", action=argparse.BooleanOptionalAction,
        default=env_bool("XCBENZ_MODEL_REUSE", True),
        help="Reuse retained model exports only after receipt and SHA-256 verification.",
    )
    parser.add_argument(
        "--model-reuse-state-dir",
        default=os.getenv("XCBENZ_MODEL_REUSE_STATE_DIR", ".local_pipeline/model-reuse"),
    )
    parser.add_argument("--restore-web-exports", dest="restore_web_exports", action="store_true", default=env_bool("XCBENZ_RESTORE_WEB_EXPORTS", True))
    parser.add_argument("--no-restore-web-exports", dest="restore_web_exports", action="store_false")
    parser.add_argument("--push-data-branch", dest="push_data_branch", action="store_true", default=None)
    parser.add_argument("--no-push-data-branch", dest="push_data_branch", action="store_false")
    return parser


def run_pipeline(args: argparse.Namespace) -> int:
    py = python_command(args.python_cmd)
    deploy = is_deploy_mode(args.run_mode) and not args.skip_deploy
    if args.push_data_branch is None:
        args.push_data_branch = env_bool("XCBENZ_PUSH_DATA_BRANCH", deploy)

    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.run_dir) if args.run_dir else Path(".local_pipeline") / "runs" / timestamp
    if not run_dir.is_absolute():
        run_dir = REPO_ROOT / run_dir
    log_dir = run_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    base_env = base_pipeline_env(args, deploy)
    outputs = run_preflight(args, base_env, log_dir, py)
    should_run = outputs.get("should_run", "false").lower() == "true"
    latest_ch1 = outputs.get("latest_ch1") or args.ch1_run_tag
    latest_ch2 = outputs.get("latest_ch2") or args.ch2_run_tag
    log(f"preflight should_run={should_run} reason={outputs.get('reason', '')}")

    if not should_run and not args.plan_only:
        log("No forecast update needed.")
        return 0
    if not latest_ch1 or not latest_ch2:
        raise SystemExit(f"Preflight did not provide both run tags: ch1={latest_ch1!r} ch2={latest_ch2!r}")

    jobs = build_jobs(
        args=args,
        base=base_env,
        run_dir=run_dir,
        py=py,
        latest_ch1=latest_ch1,
        latest_ch2=latest_ch2,
    )
    max_jobs = args.max_jobs if args.max_jobs > 0 else auto_max_jobs(len(jobs))
    log(
        f"job plan: {len(jobs)} fetch jobs, max_jobs={max_jobs}, layout={args.job_layout}, "
        f"max_ch1_jobs={args.max_ch1_jobs}, job_reserve_mb={args.job_reserve_mb}, "
        f"ch1_chunk_size={args.ch1_chunk_size}, ch2_chunk_size={args.ch2_chunk_size}, "
        f"prefetch_next_horizon={args.prefetch_next_horizon}, "
        f"release_profile_only_fields={args.release_profile_only_fields}, "
        f"latest_ch1={latest_ch1}, latest_ch2={latest_ch2}, deploy={deploy}, "
        f"push_data_branch={args.push_data_branch}"
    )
    for job in jobs:
        log(f"plan {job.name}")
    if args.plan_only:
        return 0

    if not args.skip_static_prewarm:
        prewarm_static_data(log_dir)

    if deploy:
        hydrate_forecast_history(
            base_env,
            log_dir,
            latest_ch1=latest_ch1,
            latest_ch2=latest_ch2,
        )

    reuse_store = None
    reused_models = {}
    identities = None
    reuse_settings = {
        "job_layout": args.job_layout,
        "ch1_chunk_size": args.ch1_chunk_size,
        "ch2_chunk_size": args.ch2_chunk_size,
        "prefetch_next_horizon": args.prefetch_next_horizon,
        "release_profile_only_fields": args.release_profile_only_fields,
    }
    audit_signature = ""
    sampled = False
    if args.model_reuse and not args.restore_web_exports:
        state_root = Path(args.model_reuse_state_dir)
        if not state_root.is_absolute():
            state_root = REPO_ROOT / state_root
        reuse_store = ModelReuseStore(state_root, REPO_ROOT / "web_exports")
        def capture_identity(model, components):
            nonlocal audit_signature
            audit_signature = validation_signature(components)
            log("model reuse identity: " + json.dumps({"model": model, **components}, sort_keys=True))

        identities = generation_identities(REPO_ROOT, base_env, reuse_settings, on_identity=capture_identity)
        audit_file = state_root / "tile-audit.json"
        if audit_signature and audit_file.is_file():
            sampled = audit_file.read_bytes() == audit_signature.encode()
        sampled = sampled and base_env.get("VALUE_TILE_VALIDATION_MODE", "sampled") == "sampled"
        if not is_force_refresh(args.run_mode):
            for model, run in (("ch1", latest_ch1), ("ch2", latest_ch2)):
                receipt = reuse_store.load(
                    model, run, identities[model],
                    on_miss=lambda reason, model=model, run=run: log(
                        f"model reuse miss: model={model}, run={run}, reason={reason}"
                    ),
                )
                if receipt is not None:
                    reused_models[model] = receipt
        jobs = [job for job in jobs if job.name.split("-", 1)[0] not in reused_models]
        log(f"model reuse: verified={','.join(sorted(reused_models)) or 'none'}, fetch_jobs={len(jobs)}")

    for staging in ("map_chunks", "web_profile_chunks", "web_exports_staging", "web_exports/web_exports_staging"):
        safe_rmtree(REPO_ROOT / staging)

    capture_attempt = uuid4().hex
    columns_root = base_env.get("XCBENZ_THERMAL_COLUMNS_DIR", "").strip()
    if jobs and columns_root and base_env.get("XCBENZ_THERMAL_GRID_DIR", "").strip():
        try:
            from forecast_fetch.regional_columns import prune_captures

            prune_captures(Path(columns_root))
        except Exception as exc:
            log(f"Regional capture cleanup failed: {exc}")
        for job in jobs:
            job.env["XCBENZ_THERMAL_CAPTURE_ATTEMPT"] = capture_attempt

    monitor = ResourceMonitor(
        sample_seconds=args.resource_sample_seconds,
        max_cpu_percent=args.max_cpu_percent,
        max_load_percent=args.max_load_percent,
        min_available_mb=args.min_available_mb,
        job_reserve_mb=args.job_reserve_mb,
    )
    monitor.start()
    try:
        run_parallel_jobs(
            jobs,
            max_jobs=max_jobs,
            max_ch1_jobs=args.max_ch1_jobs,
            monitor=monitor,
            log_dir=log_dir,
        )
        if args.restore_web_exports:
            restore_web_exports(args, base_env, log_dir)
        validation_mode = "sampled" if sampled else "latest"
        if base_env.get("VALUE_TILE_VALIDATION_MODE") == "full":
            validation_mode = "full"
        log(f"Value tile validation mode: {validation_mode}")
        serial_publish_steps(
            args,
            {**base_env, "VALUE_TILE_VALIDATION_MODE": validation_mode},
            log_dir,
            py,
            latest_ch1=latest_ch1,
            latest_ch2=latest_ch2,
            reused_models=reused_models,
        )
        if reuse_store is not None and identities is not None:
            reverified_receipts: dict[str, dict] = {}
            for model, receipt in reused_models.items():
                reverified = reuse_store.load(model, receipt["run"], identities[model])
                if reverified is None:
                    raise RuntimeError(f"reused {model} output changed during generation")
                reverified_receipts[model] = reverified
            if generation_identities(REPO_ROOT, base_env, reuse_settings) != identities:
                raise RuntimeError("generation inputs changed during execution; retry before publication")
            source_manifest = json.loads((REPO_ROOT / "manifest.json").read_bytes())
            for model, run in (("ch1", latest_ch1), ("ch2", latest_ch2)):
                try:
                    # Keep the verified receipt on disk when the reused model just
                    # passed pre-publish SHA-256 verification with matching metadata,
                    # avoiding a redundant third full-tree hash pass.
                    if (
                        model in reverified_receipts
                        and reverified_receipts[model]["run"] == run
                        and reverified_receipts[model]["identity"] == identities[model]
                        and reverified_receipts[model]["profile_steps"] == source_manifest[MODEL_FIELDS[model]][run]
                    ):
                        continue
                    reuse_store.record_validated(model, run, identities[model], source_manifest)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    if sampled:
                        raise RuntimeError(f"unable to verify {model} output inventory") from error
                    log(f"model reuse receipt skipped for {model}: {type(error).__name__}")
            if audit_signature and not sampled and (REPO_ROOT / "web_exports/value_tiles/v1/manifest.json").is_file():
                reuse_store.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                audit_file.write_text(audit_signature)
        if deploy:
            deploy_outputs(args, base_env, log_dir, py)
            fetched = {"ch1": latest_ch1, "ch2": latest_ch2}
            seal_regional_captures(base_env, {model: run for model, run in fetched.items()
                                             if model not in reused_models}, capture_attempt)
        if args.push_data_branch:
            push_data_branch_snapshot(args, base_env, log_dir, run_dir)
    finally:
        monitor.stop()
        monitor.log_disk_high_water()

    log(f"Complete. Logs: {log_dir}")
    return 0


def main() -> int:
    args = build_parser().parse_args()
    if args.plan_only and args.ch1_run_tag and args.ch2_run_tag:
        plan = build_job_plan(
            args.ch1_run_tag,
            args.ch2_run_tag,
            ch1_chunk_size=args.ch1_chunk_size,
            ch2_chunk_size=args.ch2_chunk_size,
        )
        print(plan.to_json())
        return 0
    with local_lock(args.lock_file):
        return run_pipeline(args)


if __name__ == "__main__":
    raise SystemExit(main())
