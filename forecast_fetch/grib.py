"""Use cfgrib's full index and metadata for both packed and dense profiles."""

import logging

import numpy as np
import xarray as xr
from cfgrib.dataset import OnDiskArray, Variable
from cfgrib.xarray_plugin import CfGribDataStore
from xarray.core import indexing

from . import wind_kernels
from .packed import try_packed, whole_profile


def _read_levels(array: OnDiskArray) -> np.ndarray:
    """Preserve cfgrib's level order, duplicate selection and missing values."""
    rows = np.empty(array.shape, dtype=array.dtype)
    for level, row in enumerate(rows):
        ids = array.field_id_index.get((level,))
        if not ids:
            row.fill(np.nan)
            continue
        values = array.index.get_field(ids[0])["values"]
        if np.shape(values) != row.shape:
            raise ValueError("GRIB message size differs from the native grid")
        # A contiguous assignment avoids cfgrib 0.9.15.1's per-element
        # flat iterator conversion. Compare the sentinel *after* casting.
        row[:] = values
        row[row == array.missing_value] = np.nan
    return rows


class _ProfileStore(CfGribDataStore):
    def open_store_variable(self, var):
        if (
            var.dimensions == ("generalVerticalLayer", "values")
            and isinstance(var.data, OnDiskArray)
            and var.data.geo_ndim == 1
            and var.data.dtype == np.float32
        ):
            with self.lock:
                if wind_kernels.LIB is not None and var.attributes.get("GRIB_gridType") == "unstructured_grid":
                    packed = try_packed(var.data)
                    if packed is not None:
                        return xr.Variable(
                            var.dimensions, indexing.LazilyIndexedArray(packed), var.attributes,
                            {**self.ds.encoding, "original_shape": packed.shape},
                        )
                    logging.getLogger(__name__).debug(
                        "Using dense cfgrib reader for %s", var.attributes.get("GRIB_shortName"),
                    )
                values = _read_levels(var.data)
            var = Variable(var.dimensions, values, var.attributes)
        return super().open_store_variable(var)


def load_field(path: str, *, profile: bool) -> xr.DataArray:
    if profile:
        store = _ProfileStore(path, indexpath="")
        dataset = xr.open_dataset(store, engine="store", cache=False)
    else:
        dataset = xr.open_dataset(path, engine="cfgrib", backend_kwargs={"indexpath": ""})
    with dataset:
        data = dataset[next(iter(dataset.data_vars))]
        # PackedLevels owns the bytes and has no dependency on the file.
        if profile and whole_profile(data, "values", 80) is not None:
            return data
        return data.load()
