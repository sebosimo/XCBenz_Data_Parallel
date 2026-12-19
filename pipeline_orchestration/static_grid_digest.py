"""Fingerprint the ICON grid used by forecast_fetch without unpacking it.

The horizontal loader selects tlat and tlon. Its other surface fields (e.g.
vegetation) can change even within a forecast cycle. The vertical loader uses
every HHL level. Keep the packed values and their decoding parameters together
so a change to either invalidates reuse. Return None for unfamiliar files.
"""

from __future__ import annotations

import hashlib
import struct
from datetime import datetime
from pathlib import Path

# GRIB2 (discipline, category, parameter). Only these known non-coordinate
# fields may omit their packed values. An additional field could change the
# variable selected by forecast_fetch.static_grid.load_horizontal_grid.
_COORDINATES = {(0, 191, 1), (0, 191, 2)}
_ANCILLARY = {
    (1, 2, 0), (10, 2, 0), (1, 2, 2), (2, 0, 0), (0, 3, 6),
    (2, 0, 28), (2, 0, 32), (2, 0, 30), (2, 0, 199), (2, 0, 4),
    (2, 3, 196), (0, 3, 20), (0, 3, 24), (0, 3, 21), (0, 3, 22),
}


def _simple_field(body: bytes, horizontal: bool) -> bool:
    """Check sections 3–8 before interpreting any offsets or skipping data."""
    # Unstructured grid (3.101), ensemble product (4.1), no bitmap.
    product = bytes.fromhex("00000025 04 0000 0001") if horizontal else bytes.fromhex("0000003d 04 0006 0001")
    packing = 35 + (37 if horizontal else 61)
    if (len(body) < packing + 36 or body[:6] != bytes.fromhex("00000023 03 00")
            or body[10:14] != bytes.fromhex("0000 0065") or body[35:44] != product):
        return False
    cells = int.from_bytes(body[6:10], "big")
    fields = body[packing:packing + 32]
    bits = fields[19]
    return (
        cells > 0 and bits in (0, 16)
        and fields[:11] == bytes.fromhex("00000015 05") + body[6:10] + b"\0\0"
        and fields[20:27] == bytes.fromhex("00 00000006 06 ff")
        and fields[31] == 7 and int.from_bytes(fields[27:31], "big") == 5 + cells * (bits // 8)
        and len(body) == packing + 36 + cells * (bits // 8)
        and body.endswith(b"7777")
    )


def static_grid_digest(path: Path, *, horizontal: bool) -> str | None:
    digest = hashlib.sha256()
    reference = grid = None
    seen = set()
    with path.open("rb") as stream:
        while header := stream.read(67):
            # Sections 0, 1 (centre 215) and 2 (local definition 253).
            if (len(header) != 67 or header[:4] != b"GRIB" or header[7] != 2
                    or header[16:28] != bytes.fromhex("00000015 01 00d7 00ff 0f 01 01")
                    or header[35:45] != bytes.fromhex("0105 0000001e 02 00fd 00")):
                return None
            size = int.from_bytes(header[8:16], "big")
            if not 67 < size <= 4 * 1024 * 1024:
                return None
            body = stream.read(size - 67)
            if len(body) != size - 67 or not _simple_field(body, horizontal):
                return None

            # Forecast times come from the requested run, not the reference
            # or local creation clocks on the static files.
            run, created = header[28:35], header[45:52]
            if reference is not None and (run != reference or body[:35] != grid):
                return None
            reference, grid = run, body[:35]
            try:
                datetime(*struct.unpack(">H5B", run))
                if any(created):
                    datetime(*struct.unpack(">H5B", created))
            except ValueError:
                return None

            parameter = (header[6], body[44], body[45])
            if horizontal:
                if parameter in seen or (parameter not in _COORDINATES and parameter not in _ANCILLARY):
                    return None
                seen.add(parameter)
                if parameter in _ANCILLARY:
                    # Retain grid and parameter identity, omit sections 5–7.
                    body = body[:35 + 37]
            else:
                # Product 4.1, surface 150, scale zero, consecutive HHL levels.
                level = int.from_bytes(body[59:63], "big")
                if parameter != (0, 3, 6) or body[57:59] != b"\x96\0" or level != len(seen) + 1:
                    return None
                seen.add(level)
            digest.update(header[:28])
            digest.update(header[35:45])
            digest.update(bytes([any(created)]))
            digest.update(header[52:])
            digest.update(body)
    if horizontal:
        if not _COORDINATES <= seen:
            return None
    elif len(seen) != 81:
        return None
    return "icon-static-grid-v1:" + digest.hexdigest()
