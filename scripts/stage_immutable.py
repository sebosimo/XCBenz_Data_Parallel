"""Pin unchanged forecast revisions before rsync. Standard library on both hosts."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


REVISION = re.compile(r"value_tiles/v1/icon-ch[12]/\d{8}_\d{4}/[0-9a-f]{12}")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plan(root):
    """Send only checksums of the validated revision records and metadata."""
    manifest = json.loads((root / "value_tiles/v1/manifest.json").read_bytes())
    result = {}
    for model, entry in manifest["models"].items():
        for run, item in entry["runs"].items():
            key = f"value_tiles/v1/{model}/{run}/{item['revision']}"
            if not REVISION.fullmatch(key) or item["revision_record"] != f"web_exports/{key}/revision.json":
                raise ValueError("invalid tile revision path")
            folder = root / key
            files = [folder / "revision.json", *folder.glob("*/*/metadata.json")]
            result[key] = {str(f.relative_to(folder)): digest(f) for f in files}
    return result


def check_snapshot(root, checksums):
    wrapper = json.loads((root / "revision.json").read_bytes())
    sizes = {t["logical_path"]: t["byte_length"] for t in wrapper["record"]["tiles"]}
    pending = checksums.copy()
    prefix = len(str(root)) + 1
    def fail(error):
        raise error

    for directory, children, files in os.walk(root, onerror=fail):
        if any(os.path.islink(os.path.join(directory, name)) for name in children):
            raise ValueError("unexpected symlink")
        for name in files:
            path = os.path.join(directory, name)
            key = path[prefix:]
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("unexpected file type")
            if key in pending:
                if digest(Path(path)) != pending.pop(key):
                    raise ValueError("metadata differs")
            elif info.st_size != sizes.pop(key, None):
                raise ValueError("unexpected tile or size")
    if sizes or pending:
        raise ValueError("incomplete revision")


def stage(current, candidate, revisions):
    """Validate the pinned snapshot, even if a concurrent publisher rotated live."""
    for key, checksums in revisions.items():
        if not REVISION.fullmatch(key):
            raise ValueError("unsafe tile directory")
        source, target = current / key, candidate / key
        if not source.is_dir() or target.exists():
            continue
        with tempfile.TemporaryDirectory(dir=candidate.parent) as temp:
            snapshot = Path(temp) / "snapshot"
            try:
                if source.resolve() != current.resolve() / key:
                    raise ValueError("unexpected source link")
                subprocess.run(["cp", "-al", "--", str(source), str(snapshot)], check=True)
                if snapshot.is_symlink() or digest(snapshot / "revision.json") != checksums["revision.json"]:
                    raise ValueError("revision differs")
                check_snapshot(snapshot, checksums)
            except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                print(f"Using ordinary upload for {key} ({type(error).__name__})", file=sys.stderr)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            snapshot.rename(target)
            print(key, flush=True)


LIVE = ("live_stations", "webcams", "radar_maps", "airspace", "fai_records",
        "satellite_cloud_maps", "w_forecast")


def inventory(root):
    """One local pass. Count allocated space conservatively even for hard links."""
    total = files = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        total += os.lstat(directory).st_blocks * 512
        with os.scandir(directory) as entries:
            for entry in entries:
                if directory == root and entry.name in LIVE:
                    if not entry.is_dir(follow_symlinks=False):
                        raise ValueError(f"unsafe live directory: {entry.path}")
                    continue
                if directory == root and entry.name == "web_exports_staging":
                    raise ValueError("unfinished forecast staging directory")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode) and not entry.name.endswith(".nc"):
                    total += max(info.st_blocks * 512, info.st_size)
                    files += 1
                else:
                    raise ValueError(f"unsafe or NetCDF publication file: {entry.path}")
    return total, files


def preserve(current, candidate, link):
    for name in LIVE:
        source, target = current / name, candidate / name
        if target.is_symlink() or source.is_symlink():
            raise ValueError("unexpected live directory symlink")
        if target.exists():
            shutil.rmtree(target)
        if source.is_dir():
            copy_live(source, target, link)


def copy_live(source, target, link):
    """The six retired feeds froze on 2026-10-08. Keep mutable indexes independent."""
    from datetime import datetime, timezone
    frozen_before = datetime(2026, 10, 9, tzinfo=timezone.utc).timestamp()

    def copy(src, dst):
        name = Path(src).relative_to(source).as_posix()
        if name.endswith(".nc"):
            raise ValueError("unexpected NetCDF file in retained feed")
        if source.name == "w_forecast":
            immutable = re.fullmatch(r"ch[12]/(objects/[0-9a-f]{64}\.wvp|runs/\d{8}_\d{4}/[0-9a-f]{64}\.json)", name)
        else:
            immutable = ("/" in name and Path(src).name not in
                         {"latest.json", "manifest.json", "index.json", "current.json", "catalog.json"}
                         and os.stat(src).st_mtime < frozen_before)
        if link and immutable:
            try:
                os.link(src, dst)
                return dst
            except OSError:
                pass
        return shutil.copy2(src, dst)
    shutil.copytree(source, target, symlinks=True, copy_function=copy)


if __name__ == "__main__":
    if sys.argv[1] == "plan":
        print(base64.b64encode(json.dumps(plan(Path(sys.argv[2]))).encode()).decode())
    elif sys.argv[1] == "stage":
        stage(Path(sys.argv[2]), Path(sys.argv[3]), json.loads(base64.b64decode(sys.argv[4])))
    elif sys.argv[1] == "preserve":
        preserve(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4] == "true")
    elif sys.argv[1] == "inventory":
        print(*inventory(Path(sys.argv[2])))
    else:
        raise SystemExit("unknown operation")
