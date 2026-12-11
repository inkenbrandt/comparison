"""Tests for optional Zarr raster backend and LandscapeLayerSpec glob/regex discovery."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etcompare.config import LandscapeLayerSpec, OpenETRasterSource, ProductSpec
from etcompare.errors import ContractError
from etcompare.io.manifest import discover_openet_zarr
from etcompare.io.rasters import read_header, read_model_window
from etcompare.registry import ModelRegistry
from etcompare.representativeness import read_layer_asset
from etcompare.spatial import Window

xr = pytest.importorskip("xarray")
pytest.importorskip("zarr")
pytest.importorskip("rasterio")


def _write_zarr_cube(store: Path, *, group: str | None, var: str, dim: str, coord: np.ndarray,
                     data: np.ndarray, nodata: float | None = -9999.0,
                     extra_coords: dict[str, tuple[str, np.ndarray]] | None = None) -> None:
    ny, nx = data.shape[1], data.shape[2]
    x = 500000.0 + 30.0 * (np.arange(nx) + 0.5)
    y = 4200000.0 - 30.0 * (np.arange(ny) + 0.5)
    attrs = {"grid_mapping": "spatial_ref"}
    if nodata is not None:
        attrs["nodata"] = nodata
    coords: dict[str, object] = {
        dim: coord,
        "y": y,
        "x": x,
        "spatial_ref": xr.DataArray(
            np.int32(0),
            attrs={
                "epsg_code": "EPSG:32612",
                "GeoTransform": "500000.0 30.0 0.0 4200000.0 0.0 -30.0",
            },
        ),
    }
    if extra_coords:
        for k, (d, arr) in extra_coords.items():
            coords[k] = (d, arr)
    ds = xr.Dataset({var: ((dim, "y", "x"), data, attrs)}, coords=coords)
    ds.to_zarr(store, group=group, mode="a" if store.exists() else "w", consolidated=False)


def test_openet_zarr_discovery_and_window_read(tmp_path: Path):
    store = tmp_path / "US-XXX.zarr"
    times = pd.date_range("2025-06-01", periods=2).to_numpy()
    arr = np.full((2, 6, 6), 4.5, dtype="float32")
    arr[0, 1, 2] = -9999.0
    arr[1, 3, 4] = 7.25
    _write_zarr_cube(store, group="ensemble", var="et", dim="time", coord=times, data=arr)

    models = ModelRegistry.default()
    prod = ProductSpec("ensemble", units="mm/day", day_definition="unknown",
                       temporal_support="interpolated_daily", is_ensemble=True,
                       raster_scaling="declared", scale_factor=1.0, add_offset=0.0,
                       nodata=-9999.0)
    res = discover_openet_zarr(store, site_id="US-XXX", models=models,
                               products={"ensemble": prod})
    assert len(res.manifest.frame) == 2
    p0 = res.manifest.frame.loc[0, "path"]
    p1 = res.manifest.frame.loc[1, "path"]
    hdr = read_header(p0)
    assert hdr.grid.crs == "EPSG:32612" and hdr.grid.shape == (6, 6)

    vals0, _ = read_model_window(p0, prod, Window(row_off=1, col_off=1, height=3, width=3),
                                 expect_grid=hdr.grid)
    assert vals0.shape == (3, 3)
    assert np.isnan(vals0[0, 1])
    assert vals0[0, 0] == 4.5

    vals1, _ = read_model_window(p1, prod, expect_grid=hdr.grid)
    assert vals1[3, 4] == 7.25


def test_openet_raster_source_zarr_contract():
    ok = OpenETRasterSource(root=Path("US-XXX.zarr"), format="zarr", site_id="US-XXX")
    assert ok.format == "zarr"
    multi = OpenETRasterSource(root=Path("zarr_dir"), format="zarr")
    assert multi.site_id is None
    with pytest.raises(ContractError, match="format"):
        OpenETRasterSource(root=Path("US-XXX.zarr"), format="hdf5")


def test_landscape_layer_zarr_categorical_and_continuous(tmp_path: Path):
    nlcd_store = tmp_path / "nlcd.zarr"
    years = np.array([2023, 2024], dtype="int16")
    lc = np.full((2, 10, 10), 82, dtype="int16")
    lc[1, 0, 0] = -9999
    _write_zarr_cube(nlcd_store, group=None, var="landcover_class", dim="year",
                     coord=years, data=lc, nodata=-9999)
    cat = LandscapeLayerSpec(
        layer_id="nlcd", kind="categorical", source="test", crs="EPSG:32612",
        nodata=-9999.0, legend={82: "Crops"}, zarr_store=nlcd_store,
        zarr_variable="landcover_class",
    )
    assert [a.vintage for a in cat.assets] == [2023, 2024]
    la = read_layer_asset(cat, 1, x=500150.0, y=4199850.0, xy_crs="EPSG:32612", half_width_m=60.0)
    assert la.grid.crs == "EPSG:32612" and (la.values == 82).any()

    ndvi_store = tmp_path / "ndvi.zarr"
    times = np.array([
        np.datetime64("2025-05-01T17:00:00"),
        np.datetime64("2025-05-01T18:00:00"),
        np.datetime64("2025-05-05T17:00:00"),
    ])
    ndvi = np.stack([
        np.full((8, 8), 0.2, dtype="float32"),
        np.full((8, 8), 0.7, dtype="float32"),
        np.full((8, 8), 0.8, dtype="float32"),
    ])
    _write_zarr_cube(
        ndvi_store, group=None, var="ndvi", dim="time", coord=times, data=ndvi, nodata=None,
        extra_coords={"valid_pixels": ("time", np.array([10, 64, 60], dtype="int32"))},
    )
    with pytest.raises(ContractError, match="share date 2025-05-01"):
        LandscapeLayerSpec(
            layer_id="ndvi", kind="continuous", source="test", crs="EPSG:32612",
            nodata=math.nan, units="1", scale_factor=1.0, add_offset=0.0,
            acquisition_date_source="zarr", zarr_store=ndvi_store, zarr_variable="ndvi",
        )
    cont = LandscapeLayerSpec(
        layer_id="ndvi", kind="continuous", source="test", crs="EPSG:32612",
        nodata=math.nan, units="1", scale_factor=1.0, add_offset=0.0,
        acquisition_date_source="zarr", zarr_store=ndvi_store, zarr_variable="ndvi",
        zarr_on_duplicate_date="max_valid_pixels",
    )
    assert [a.acquisition_date for a in cont.assets] == ["2025-05-01", "2025-05-05"]
    la_c = read_layer_asset(cont, 0, x=500120.0, y=4199880.0, xy_crs="EPSG:32612",
                            half_width_m=60.0)
    assert np.allclose(la_c.values, 0.7)


def test_landscape_layer_glob_discovery(tmp_path: Path):
    for yr in (2023, 2024):
        (tmp_path / f"NLCD_Bluff_{yr}_abc.tif").write_bytes(b"")
    cat = LandscapeLayerSpec(
        layer_id="nlcd", kind="categorical", source="test", crs="EPSG:32612",
        nodata=-9999.0, legend={82: "Crops"}, root=tmp_path,
        glob="NLCD_Bluff_*.tif", vintage_regex=r"_(\d{4})_",
    )
    assert [a.vintage for a in cat.assets] == [2023, 2024]

    for d in ("2025_01_05", "2025_01_10"):
        (tmp_path / f"HLS_NDVI_Bluff_{d}_xyz.tif").write_bytes(b"")
    cont = LandscapeLayerSpec(
        layer_id="hls", kind="continuous", source="test", crs="EPSG:32612",
        nodata=-9999.0, units="1", scale_factor=1.0, add_offset=0.0,
        acquisition_date_source="filename", root=tmp_path,
        glob="HLS_NDVI_Bluff_*.tif", date_regex=r"_(\d{4}_\d{2}_\d{2})_",
        date_format="%Y_%m_%d",
    )
    assert [a.acquisition_date for a in cont.assets] == ["2025-01-05", "2025-01-10"]

    with pytest.raises(ContractError, match="matched no files"):
        LandscapeLayerSpec(
            layer_id="empty", kind="categorical", source="test", crs="EPSG:32612",
            nodata=-9999.0, legend={82: "Crops"}, root=tmp_path,
            glob="NO_MATCH_*.tif", vintage_regex=r"_(\d{4})_",
        )
