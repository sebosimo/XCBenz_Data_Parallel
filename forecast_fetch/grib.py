"""Load complete ICON profile fields a row at a time using cfgrib's index."""

import numpy as np
import xarray as xr
from cfgrib.dataset import OnDiskArray, Variable
from cfgrib.xarray_plugin import CfGribDataStore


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
                values = _read_levels(var.data)
            var = Variable(var.dimensions, values, var.attributes)
        return super().open_store_variable(var)


def load_field(path: str, *, profile: bool) -> xr.DataArray:
    if profile:
        dataset = xr.open_dataset(_ProfileStore(path, indexpath=""), engine="store")
    else:
        dataset = xr.open_dataset(path, engine="cfgrib", backend_kwargs={"indexpath": ""})
    with dataset:
        return dataset[next(iter(dataset.data_vars))].load()
