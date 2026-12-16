"""Shared web hosting quota estimate. Sent over pinned SSH, standard library only."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

QUOTA = 250_000_000_000
RESERVE = 5 * 1024**3
MAX_AGE = 6 * 3600
REFRESH_AFTER = 5 * 3600
# A scan can overlap uploads. Carry recent reservations across a refresh.
UPLOAD_GRACE = 2 * 3600


def measure(account):
    result = subprocess.run(["nice", "-n", "19", "du", "-sxk", str(account)],
                            check=True, capture_output=True, text=True, timeout=600)
    used = int(result.stdout.split()[0]) * 1024
    if used <= 0:
        raise ValueError("invalid account size")
    return used


def read_state(path, now):
    try:
        data = json.loads(path.read_bytes())
        stamp, used, charges = data["at"], data["bytes"], data["charges"]
        if (data["version"] == 1 and type(stamp) is int and 0 <= stamp <= now
                and type(used) is int and used > 0 and isinstance(charges, dict)
                and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                        and 0 <= pair[0] <= now and type(pair[1]) is int and pair[1] >= 0
                        for pair in charges.values())):
            return stamp, used, charges
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return 0, 0, {}


def write_state(path, stamp, used, charges):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        json.dump(dict(version=1, at=stamp, bytes=used, charges=charges), out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def check(root, incoming, quota, reserve, token, *, account=None, maintenance=False):
    if min(incoming, reserve) < 0 or quota <= 0 or (not maintenance and not token):
        raise ValueError("invalid storage budget")
    account = (account or Path.home()).resolve()
    if not maintenance and shutil.disk_usage(root).free < incoming + reserve:
        raise ValueError("filesystem reserve would be crossed")
    path = account / ".xcbenz-quota-v1.json"
    # Maintenance can take minutes on a cold account. Do not block a publisher
    # with a valid reading while scanning. Merge concurrent reservations below.
    started = int(time.time())
    if maintenance:
        stamp, used, _ = read_state(path, started)
        if used and started - stamp < REFRESH_AFTER:
            return
        measured = measure(account)
    with path.with_suffix(".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        now = int(time.time())
        stamp, used, charges = read_state(path, now)
        if maintenance and stamp >= started:
            return
        # A retry with a lost SSH reply must not charge the same attempt twice.
        previous = charges.pop(token, (0, 0))[1]
        incoming = max(incoming, previous)
        pending = sum(size for _, size in charges.values())
        scan = (maintenance or not used or now - stamp >= MAX_AGE
                or used + pending + incoming + reserve >= quota * 4 // 5)
        if scan:
            used = measured if maintenance else measure(account)
            stamp = started if maintenance else now
            charges = {k: v for k, v in charges.items() if stamp - v[0] < UPLOAD_GRACE}
            pending = sum(size for _, size in charges.values())
        if not maintenance:
            if used + pending + incoming + reserve > quota:
                raise ValueError("account quota reserve would be crossed")
            charges[token] = (now, incoming)
        write_state(path, stamp, used, charges)
        print(json.dumps(dict(account_used_bytes=used, reserved_bytes=pending,
                              incoming_bytes=incoming, quota_bytes=quota, scan=scan,
                              measurement_age_s=now-stamp)), flush=True)


def maintain(root):
    # Only the generation older than rollback, fenced by the rotation lock.
    retired = root / ".xcbenz_retired_forecast"
    with (root / ".xcbenz_retired_forecast.guard").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if retired.is_symlink():
            raise ValueError("unexpected retirement symlink")
        if retired.exists():
            shutil.rmtree(retired)
            print("Retired old forecast generation", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--maintain", action="store_true")
    parser.add_argument("--quota", type=int, default=QUOTA)
    parser.add_argument("--reserve", type=int, default=RESERVE)
    parser.add_argument("--incoming", type=int, default=0)
    parser.add_argument("--token", default="")
    parser.add_argument("--account", type=Path, default=Path.home())
    args = parser.parse_args()
    if args.maintain:
        maintain(args.root)
    check(args.root, args.incoming, args.quota, args.reserve, args.token,
          account=args.account, maintenance=args.maintain)
