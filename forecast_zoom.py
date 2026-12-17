"""One seekable zoom package per step. Only the index and one XVT are buffered."""

from __future__ import annotations

import gzip
import hashlib
import re
import shutil
import struct
from dataclasses import replace
from pathlib import Path

from value_tiles import CHANNELS, FINE_GRID, encode_xvt

CH1_GRID = replace(
    FINE_GRID, id="icon_ch_common_safe_001deg_v1", width=1561, height=761, lon_step=1000, lat_step=1000
)
HEADER = struct.Struct("<4sI")
ENTRY = struct.Struct("<II32s")


def zoom_path(step_path, digest):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid zoom index hash")
    return Path(step_path).with_suffix(f".{digest[:16]}.xvz")


def write_zoom(step_path, model, channels):
    """The index digest binds every offset, length and compressed block digest."""
    grid = CH1_GRID if model == "ch1" else FINE_GRID
    count = grid.tiles_x * grid.tiles_y
    offset = HEADER.size + count * ENTRY.size
    index = bytearray(HEADER.pack(b"XVZ1", count))
    sources = [(CHANNELS[name], data) for name, data in channels.items()]
    tmp = Path(step_path).with_suffix(".xvz.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("wb") as stream:
        stream.seek(offset)
        for y in range(grid.tiles_y):
            for x in range(grid.tiles_x):
                tile = encode_xvt(grid, x, y, sources)
                block = gzip.compress(tile, compresslevel=6, mtime=0)
                index.extend(ENTRY.pack(stream.tell(), len(block), hashlib.sha256(block).digest()))
                stream.write(block)
        stream.seek(0)
        stream.write(index)
    digest = hashlib.sha256(index).hexdigest()
    tmp.replace(zoom_path(step_path, digest))
    return {"zoom_v1": digest}


def copy_zoom(step, source, target):
    """Keep sidecars with the binary through chunk merge, export and retention."""
    digest = step.get("zoom_v1")
    if digest is None:
        return
    src = zoom_path(source, digest)
    dst = zoom_path(target, digest)
    validate_zoom(src, digest)
    shutil.copyfile(src, dst)


def validate_zoom(src, digest):
    with src.open("rb") as stream:
        header = stream.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError("Truncated zoom package")
        magic, count = HEADER.unpack(header)
        if magic != b"XVZ1" or count not in (20, 70):
            raise ValueError("Invalid zoom package")
        table = stream.read(count * ENTRY.size)
        if hashlib.sha256(header + table).hexdigest() != digest:
            raise ValueError("Invalid zoom index")
        for offset, size, expected in ENTRY.iter_unpack(table):
            if stream.tell() != offset or not 0 < size <= 65536:
                raise ValueError("Invalid zoom range")
            block = stream.read(size)
            if len(block) != size or hashlib.sha256(block).digest() != expected:
                raise ValueError("Invalid zoom block")
        if stream.read(1):
            raise ValueError("Unexpected zoom trailing data")
