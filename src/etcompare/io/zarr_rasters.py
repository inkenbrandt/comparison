"""Optional Zarr raster access for OpenET, NDVI and NLCD cubes (needs ``etcompare[zarr]``).

Supports CF-compliant Zarr v2/v3 stores that carry ``x``/``y`` spatial coordinates and
a ``spatial_ref`` grid-mapping variable (``crs_wkt`` / ``spatial_ref`` / ``epsg_code`` and
optional GDAL ``GeoTransform``). Slice URIs have the form::

    zarr://<store_path>#group=<g>&var=<v>&dim=<d>&sel=<s>

so existing manifest- and window-based workflows (:mod:`etcompare.io.rasters`,
:mod:`etcompare.extraction`, :mod:`etcompare.representativeness`) can read Zarr cubes
without loading full time series into memory.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

import numpy as np
import pandas as pd

from etcompare._optional import require
from etcompare.config import LayerAssetSpec, ProductSpec
from etcompare.errors import ContractError, GridError
from etcompare.registry import ModelRegistry
from etcompare.spatial import Grid, Window

ZARR_URI_PREFIX = "zarr://"


@dataclass(frozen=True)
class ZarrSliceRef:
    """Address of one 2-D spatial slice inside a Zarr store."""

    store_path: str
    variable: str
    group: str | None = None
    dim: str | None = None
    selector: str | None = None  # ISO date, integer year, or integer index string
    sel_kind: str = "index"  # "index" | "date" | "year"


def _norm_uri(path: str | os.PathLike[str]) -> str:
    text = os.fspath(path)
    if text.startswith("zarr:\\"):
        return ZARR_URI_PREFIX + text[len("zarr:\\"):]
    return text


def is_zarr_uri(path: str | os.PathLike[str]) -> bool:
    return _norm_uri(path).startswith(ZARR_URI_PREFIX)


def format_zarr_uri(
    store_path: str | os.PathLike[str],
    *,
    variable: str,
    group: str | None = None,
    dim: str | None = None,
    selector: str | int | None = None,
    sel_kind: str = "index",
) -> str:
    params: dict[str, str] = {"var": variable}
    if group:
        params["group"] = group
    if dim is not None:
        params["dim"] = dim
    if selector is not None:
        params["sel"] = str(selector)
        params["sel_kind"] = sel_kind
    return f"{ZARR_URI_PREFIX}{os.fspath(store_path)}#{urlencode(params)}"


def parse_zarr_uri(uri: str | os.PathLike[str]) -> ZarrSliceRef:
    text = _norm_uri(uri)
    if not text.startswith(ZARR_URI_PREFIX) or "#" not in text:
        raise GridError(f"{text!r} is not a valid Zarr slice URI")
    body, frag = text[len(ZARR_URI_PREFIX):].split("#", 1)
    q = parse_qs(frag, keep_blank_values=False)
    var = q.get("var", [None])[0]
    if not var:
        raise GridError(f"{text!r}: Zarr URI missing 'var' parameter")
    return ZarrSliceRef(
        store_path=body,
        variable=var,
        group=q.get("group", [None])[0],
        dim=q.get("dim", [None])[0],
        selector=q.get("sel", [None])[0],
        sel_kind=q.get("sel_kind", ["index"])[0] or "index",
    )


def _open_dataset(store_path: str, group: str | None = None) -> Any:
    xr = require("xarray", "Reading Zarr rasters")
    return xr.open_zarr(store_path, group=group, consolidated=False, mask_and_scale=False)


def _extract_crs(ds: Any, where: str) -> str:
    raw: str | None = None
    if "spatial_ref" in ds:
        attrs = ds["spatial_ref"].attrs
        for key in ("epsg_code", "crs_wkt", "spatial_ref"):
            val = attrs.get(key)
            if val:
                raw = str(val)
                break
    if raw is None:
        for key in ("epsg_code", "crs_wkt", "crs"):
            val = ds.attrs.get(key)
            if val:
                raw = str(val)
                break
    if raw is None:
        raise GridError(f"Zarr store {where} has no CRS in spatial_ref or root attributes")
    try:
        from pyproj import CRS

        auth = CRS.from_user_input(raw).to_authority()
        if auth:
            return f"{auth[0]}:{auth[1]}"
    except Exception:
        pass
    return raw


def _extract_transform(ds: Any, where: str) -> tuple[float, float, float, float, float, float]:
    if "spatial_ref" in ds and ds["spatial_ref"].attrs.get("GeoTransform"):
        parts = [float(v) for v in str(ds["spatial_ref"].attrs["GeoTransform"]).split()]
        if len(parts) == 6:
            # GDAL GeoTransform order is (c, a, b, f, d, e); Affine expects (a, b, c, d, e, f).
            c, a, b, f, d, e = parts
            return (a, b, c, d, e, f)
    if "x" not in ds or "y" not in ds:
        raise GridError(f"Zarr store {where} lacks x/y coordinates and GeoTransform")
    x = np.asarray(ds["x"].values, dtype="float64")
    y = np.asarray(ds["y"].values, dtype="float64")
    if len(x) < 2 or len(y) < 2:
        raise GridError(f"Zarr store {where}: need at least 2 x and y coordinates to infer grid")
    dx = np.diff(x)
    dy = np.diff(y)
    if not (np.allclose(dx, dx[0], rtol=1e-5, atol=1e-9)
            and np.allclose(dy, dy[0], rtol=1e-5, atol=1e-9)):
        raise GridError(f"Zarr store {where}: non-uniform x/y coordinate spacing")
    a, e = float(dx[0]), float(dy[0])
    c = float(x[0]) - a / 2.0
    f = float(y[0]) - e / 2.0
    return (a, 0.0, c, 0.0, e, f)


def grid_from_dataset(ds: Any, *, where: str) -> Grid:
    """Build an :class:`~etcompare.spatial.Grid` from a CF-compliant Zarr xarray Dataset."""
    crs = _extract_crs(ds, where)
    transform = _extract_transform(ds, where)
    width = int(ds.sizes["x"])
    height = int(ds.sizes["y"])
    return Grid(crs, transform, width=width, height=height)


def _var_nodata(da: Any) -> float | None:
    for key in ("nodata", "_FillValue", "missing_value"):
        v = da.attrs.get(key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def read_zarr_header(uri: str | os.PathLike[str]) -> tuple[Grid, float | None, float, float, str]:
    """Return ``(grid, nodata, scale, offset, dtype)`` for a Zarr slice URI."""
    ref = parse_zarr_uri(uri)
    with _open_dataset(ref.store_path, ref.group) as ds:
        if ref.variable not in ds:
            raise GridError(f"{uri}: variable {ref.variable!r} not found in {list(ds.data_vars)}")
        da = ds[ref.variable]
        grid = grid_from_dataset(ds, where=os.fspath(uri))
        nodata = _var_nodata(da)
        scale = float(da.attrs.get("scale_factor", 1.0))
        offset = float(da.attrs.get("add_offset", 0.0))
        dtype = str(da.dtype)
    return grid, nodata, scale, offset, dtype


def read_zarr_raw_window(
    uri: str | os.PathLike[str],
    window: Window | None = None,
    *,
    expect_grid: Grid | None = None,
) -> tuple[np.ndarray, Grid, float | None, float, float, str]:
    """Read one 2-D slice (optionally windowed) from a Zarr URI as raw ``float64``."""
    ref = parse_zarr_uri(uri)
    with _open_dataset(ref.store_path, ref.group) as ds:
        if ref.variable not in ds:
            raise GridError(f"{uri}: variable {ref.variable!r} not found in {list(ds.data_vars)}")
        da = ds[ref.variable]
        grid = grid_from_dataset(ds, where=os.fspath(uri))
        if expect_grid is not None and grid != expect_grid:
            raise GridError(f"{uri}: grid {grid.grid_id} differs from expected "
                            f"{expect_grid.grid_id}")
        nodata = _var_nodata(da)
        scale = float(da.attrs.get("scale_factor", 1.0))
        offset = float(da.attrs.get("add_offset", 0.0))
        dtype = str(da.dtype)

        sel_da = da
        if ref.dim is not None and ref.selector is not None:
            if ref.sel_kind == "index":
                sel_da = sel_da.isel({ref.dim: int(ref.selector)})
            elif ref.sel_kind == "year":
                sel_da = sel_da.sel({ref.dim: int(ref.selector)})
            elif ref.sel_kind == "date":
                sel_da = sel_da.sel({ref.dim: pd.Timestamp(ref.selector)})
            else:
                raise GridError(f"{uri}: unsupported sel_kind {ref.sel_kind!r}")
        if window is not None:
            sel_da = sel_da.isel(
                y=slice(window.row_off, window.row_off + window.height),
                x=slice(window.col_off, window.col_off + window.width),
            )
        raw = np.asarray(sel_da.values, dtype="float64")
    if raw.ndim != 2:
        raise GridError(f"{uri}: expected 2-D slice (y, x), got shape {raw.shape}")
    return raw, grid, nodata, scale, offset, dtype


def discover_zarr_layer_assets(
    store_path: str | os.PathLike[str],
    *,
    kind: str,
    variable: str,
    group: str | None = None,
    time_dim: str | None = None,
    on_duplicate_date: str = "error",
) -> tuple[LayerAssetSpec, ...]:
    """Expand a Zarr cube (NLCD or NDVI) into per-vintage / per-date :class:`LayerAssetSpec`s."""
    store = Path(store_path)
    if not store.exists():
        raise ContractError(f"Zarr layer store {store} not found")
    with _open_dataset(str(store), group) as ds:
        if variable not in ds:
            raise ContractError(f"Zarr store {store}: variable {variable!r} not found in "
                                f"{list(ds.data_vars)}")
        dim = time_dim or ("year" if kind == "categorical" else "time")
        if dim not in ds.coords and dim not in ds.dims:
            raise ContractError(f"Zarr store {store}: time/vintage dimension {dim!r} not found")
        coord = ds[dim].values
        if kind == "categorical":
            assets = []
            for idx, yr in enumerate(coord):
                y = int(yr)
                uri = format_zarr_uri(store, variable=variable, group=group, dim=dim,
                                      selector=idx, sel_kind="index")
                assets.append(LayerAssetSpec(path=Path(uri), vintage=y))
            return tuple(assets)

        # Continuous layer: derive calendar dates and handle same-day strips explicitly.
        dates = pd.DatetimeIndex(pd.to_datetime(coord)).normalize()
        valid_px = (np.asarray(ds["valid_pixels"].values, dtype="float64")
                    if "valid_pixels" in ds else None)
        by_day: dict[str, list[int]] = {}
        for idx, d in enumerate(dates):
            by_day.setdefault(d.date().isoformat(), []).append(idx)
        chosen: list[LayerAssetSpec] = []
        for day, idxs in sorted(by_day.items()):
            if len(idxs) > 1:
                if on_duplicate_date == "error":
                    raise ContractError(
                        f"Zarr store {store}: {len(idxs)} slices share date {day}; declare "
                        "zarr_on_duplicate_date ('first' or 'max_valid_pixels')"
                    )
                if on_duplicate_date == "max_valid_pixels" and valid_px is not None:
                    pick = max(idxs, key=lambda i: (float(valid_px[i]), -i))
                elif on_duplicate_date == "first":
                    pick = idxs[0]
                else:
                    raise ContractError(
                        f"Zarr store {store}: zarr_on_duplicate_date={on_duplicate_date!r} "
                        "needs a 'valid_pixels' coordinate"
                    )
            else:
                pick = idxs[0]
            uri = format_zarr_uri(store, variable=variable, group=group, dim=dim,
                                  selector=pick, sel_kind="index")
            chosen.append(LayerAssetSpec(path=Path(uri), acquisition_date=day))
        return tuple(chosen)


def discover_openet_zarr_rows(
    store_path: str | os.PathLike[str],
    *,
    site_id: str | None = None,
    models: ModelRegistry,
    products: Mapping[str, ProductSpec] | None = None,
    variable: str = "et",
) -> list[dict[str, Any]]:
    """List OpenET manifest rows for one station Zarr store or a directory of ``<site>.zarr``
    stores."""
    store = Path(store_path)
    if not store.is_dir():
        raise ContractError(f"OpenET Zarr store {store} is not a directory")
    if site_id is None and not store.name.endswith(".zarr"):
        rows: list[dict[str, Any]] = []
        for sub in sorted(store.glob("*.zarr")):
            if sub.is_dir():
                rows.extend(discover_openet_zarr_rows(
                    sub, site_id=sub.stem, models=models, products=products, variable=variable,
                ))
        return rows
    sid = site_id or store.stem
    rows = []
    for child in sorted(store.iterdir()):
        if not child.is_dir():
            continue
        try:
            canon_model = models.resolve(child.name)
        except KeyError:
            continue
        with _open_dataset(str(store), group=child.name) as ds:
            if variable not in ds or "time" not in ds.coords:
                continue
            times = pd.DatetimeIndex(pd.to_datetime(ds["time"].values))
            p = products.get(canon_model) if products is not None else None
            pfields = (
                {"product_version": p.version, "temporal_support": p.temporal_support,
                 "day_definition": p.day_definition, "units": p.units}
                if p is not None else
                {"product_version": "unknown", "temporal_support": None,
                 "day_definition": None, "units": None}
            )
            for idx, ts in enumerate(times):
                day = ts.normalize()
                uri = format_zarr_uri(store, variable=variable, group=child.name, dim="time",
                                      selector=idx, sel_kind="index")
                rows.append({
                    "asset_id": f"{sid}_{canon_model}_{variable}_{day:%Y_%m_%d}_zarr",
                    "path": uri,
                    "model": canon_model,
                    "variable": variable,
                    "date": day,
                    "period": "day",
                    "member_sites": sid,
                    "n_sites": 1,
                    "site_aliases_applied": None,
                    **pfields,
                    "scale_factor": None,
                    "add_offset": None,
                    "nodata": None,
                    "scaling_source": "not_read",
                    "crs": None,
                })
    return rows
