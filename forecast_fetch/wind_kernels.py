"""Optional single-threaded interpolation for the Linux forecast worker."""
import ctypes as ct
from pathlib import Path

import numpy as np

PAYLOAD = 195  # Section 7 payload in the supported ICON template.
OVERHEAD = PAYLOAD + 4  # Includes section 8.


def _load():
    path = Path(__file__).with_name("_wind_kernels.so")
    try:
        lib = ct.CDLL(str(path))
        p, size = ct.c_void_p, ct.c_size_t
        lib.wind_unpack.argtypes = [p, size, size, size, p, p, p]
        lib.wind_unpack.restype = None
        lib.wind_gather.argtypes = [p, size, size, size, p, p, size, p, p, p, p, ct.c_int, p]
        lib.wind_triangles.argtypes = [p, size, p, p, size, p]
        return lib
    except (OSError, AttributeError):
        return None


LIB = _load()


def _buffer(a, dtype, shape):
    return (isinstance(a, np.ndarray) and a.dtype == dtype and a.shape == shape
            and a.flags.c_contiguous and a.flags.aligned)


def _profile_args(packed):
    levels, cells = packed.shape
    stride = OVERHEAD + 2 * cells
    if not (LIB is not None
            and _buffer(packed.rows, "u1", (levels, stride))
            and _buffer(packed.scale, "f8", (levels,))
            and _buffer(packed.ref, "f8", (levels,))):
        return None
    return (packed.rows.ctypes.data + PAYLOAD, levels, cells, stride,
            packed.ref.ctypes.data, packed.scale.ctypes.data)


def unpack(packed):
    args = _profile_args(packed)
    if args is None:
        return None
    out = np.empty(packed.shape, "f4")
    LIB.wind_unpack(*args, out.ctypes.data)
    return out


def gather(packed, columns, lower, fraction, valid, reverse):
    args = _profile_args(packed)
    cols = np.ascontiguousarray(columns, dtype=np.int64)
    n = cols.size
    if not (args and _buffer(cols, "i8", (n,))
            and _buffer(lower, "i4", (n,))
            and _buffer(fraction, "f4", (n,))
            and _buffer(valid, "bool", (n,))):
        return None
    out = np.empty(n, "f4")
    if LIB.wind_gather(
        *args, n, cols.ctypes.data,
        lower.ctypes.data, fraction.ctypes.data, valid.ctypes.data,
        int(reverse), out.ctypes.data,
    ):
        raise IndexError("wind interpolation index outside profile")
    return out


def triangles(values, vertices, weights):
    n = len(vertices)
    if not (LIB is not None and isinstance(values, np.ndarray)
            and _buffer(values, "f4", (values.size,))
            and _buffer(vertices, "i4", (n, 3))
            and _buffer(weights, "f4", (n, 3))):
        return None
    out = np.empty(n, "f4")
    if LIB.wind_triangles(values.ctypes.data, values.size, vertices.ctypes.data,
                          weights.ctypes.data, n, out.ctypes.data):
        raise IndexError("triangle vertex outside source grid")
    return out
