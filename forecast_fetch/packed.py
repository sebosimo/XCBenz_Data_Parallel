"""Read-only, in-memory backend for simple-packed ICON profiles.

cfgrib still indexes the whole file, selects the levels, decodes coordinates
and supplies all attributes. Only the data representation is specialized.
"""
from pathlib import Path

import numpy as np
import xarray as xr
from xarray.core import indexing

from .wind_kernels import OVERHEAD, PAYLOAD, unpack


def _matches(rows, start, pattern):
    return np.all(rows[:, start:start + len(pattern)] == np.frombuffer(pattern, "u1"))


def _parse(rows, cells):
    """Reject the entire fast path if even one message differs from the template."""
    levels, stride = rows.shape
    if stride != OVERHEAD + 2 * cells:
        return None
    # Fixed section boundaries, general unstructured grid (3.101),
    # individual ensemble forecast (4.1), two general vertical surfaces.
    if not all(_matches(rows, offset, pattern) for offset, pattern in (
        (0, b"GRIB\xff\xff\x00\x02" + stride.to_bytes(8, "big")),
        (16, bytes.fromhex("00000015 01")),
        (37, bytes.fromhex("0000001e 02")),
        (67, bytes.fromhex("00000023 03 00") + cells.to_bytes(4, "big") + bytes.fromhex("0000 0065")),
        (102, bytes.fromhex("0000003d 04 0006 0001")),
        (124, bytes.fromhex("96 00 000000")),
        (130, bytes.fromhex("96 00 000000")),
        # Simple packing (5.0), decimal scale zero, 16 bits, no bitmap.
        (163, bytes.fromhex("00000015 05") + cells.to_bytes(4, "big") + b"\0\0"),
        (180, bytes.fromhex("0000 10 00 00000006 06 ff") + (5 + 2*cells).to_bytes(4, "big") + b"\x07"),
        (stride - 4, b"7777"),
    )):
        return None
    # Same reference, grid, variable, valid time and vertical coordinate
    # parameters throughout. Only the layer numbers and packing can vary.
    if (not np.all(rows[:, :129] == rows[0, :129])
            or not np.all(rows[:, 136:163] == rows[0, 136:163])
            or not np.array_equal(rows[:, 129], np.arange(1, levels + 1))
            or not np.array_equal(rows[:, 135], np.arange(2, levels + 2))):
        return None
    ref = rows[:, 174:178].copy().view(">f4").astype("f8").ravel()
    bits = rows[:, 178:180].copy().view(">u2").astype("i4").ravel()
    exponent = np.where(bits & 32768, -(bits & 32767), bits)
    # Bound decoded values well below cfgrib's float32 missing sentinel.
    if not np.all(np.abs(ref) < 1e30) or np.any(np.abs(exponent) > 80):
        return None
    return PackedLevels(rows, ref, np.ldexp(np.ones_like(ref), exponent))


def try_packed(array):
    levels, cells = array.shape
    if (levels != 80 or cells not in (1147980, 283876)
            or array.missing_value != np.finfo("f4").max):
        return None
    stride = OVERHEAD + 2 * cells
    # No missing, duplicate, reordered or interleaved messages.
    if any(array.field_id_index.get((i,)) != [i * stride] for i in range(levels)):
        return None
    path = getattr(getattr(array.index, "fieldset", None), "path", None)
    if not isinstance(path, (str, Path)):
        return None
    # Own the bytes before execution._decode_fields unlinks its download.
    # No mapping or file descriptor survives the read.
    size = stride * levels
    try:
        if Path(path).stat().st_size != size:
            return None
        raw = np.fromfile(path, dtype="u1", count=size)
    except OSError:
        return None
    if raw.size != size:
        return None
    return _parse(raw.reshape(levels, stride), cells)


class PackedLevels(xr.backends.BackendArray):
    dtype = np.dtype("f4")

    def __init__(self, rows, ref, scale):
        self.rows = rows
        self.ref = ref
        self.scale = scale
        self.codes = rows[:, PAYLOAD:-4].view(">u2")
        self.shape = self.codes.shape

    def __getitem__(self, key):
        return indexing.explicit_indexing_adapter(
            key, self.shape, indexing.IndexingSupport.OUTER_1VECTOR, self._unpack,
        )

    def _unpack(self, key):
        levels, cells = key
        if (isinstance(levels, slice) and isinstance(cells, slice)
                and levels.indices(self.shape[0]) == (0, self.shape[0], 1)
                and cells.indices(self.shape[1]) == (0, self.shape[1], 1)):
            dense = unpack(self)
            if dense is not None:
                return dense
        # Apply column selection before unpacking. Thermal capture requests
        # entire fields, so limit double-precision temporaries to a single row.
        rows = np.arange(self.shape[0])[levels]
        if np.ndim(rows) == 0 or np.isscalar(cells):
            return (self.codes[rows, cells] * self.scale[rows] + self.ref[rows]).astype("f4")
        count = len(range(*cells.indices(self.shape[1]))) if isinstance(cells, slice) else len(cells)
        result = np.empty((len(rows), count), dtype="f4")
        for i, row in enumerate(rows):
            np.add(self.codes[row, cells] * self.scale[row], self.ref[row], out=result[i])
        return result


def whole_profile(data, spatial_dim, expected_levels):
    """Unwrap only an unmodified full array under the pinned xarray version."""
    if data.dims != ("generalVerticalLayer", spatial_dim) or data.shape[0] != expected_levels:
        return None
    wrapped = data.variable._data
    if isinstance(wrapped, indexing.CopyOnWriteArray):
        wrapped = wrapped.array
    if (isinstance(wrapped, indexing.LazilyIndexedArray)
            and isinstance(wrapped.array, PackedLevels)
            and isinstance(wrapped.key, indexing.BasicIndexer)
            and wrapped.key.tuple == (slice(None), slice(None))):
        return wrapped.array
    return None
