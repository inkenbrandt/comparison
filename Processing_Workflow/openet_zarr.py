#!/usr/bin/env python
"""Stack the clipped daily OpenET GeoTIFFs into one Zarr store per site, on that
site's flux-footprint grid (EPSG:32612, 10 m), and add new days incrementally.

Layout::

    <ZARR_DIR>/<SITE>.zarr/             root attrs: site, footprint grid, method
        <model>/                        one group per OpenET model
            et(time, y, x)              float32, mm/day, NaN = no data
            source_mtime(time)          clip modification time (s since epoch)
            source_size(time)           clip size in bytes

Grid
    Taken from the site's daily footprint rasters (``ffp_<SITE>_daily_etw_*`` in
    ``<site>`` and ``<site>/weighted``; ``ffp_<SITE>_daily_mean_*`` in
    ``daily_mean``, ``unweighted`` and ``non_weighted``), selected with the same
    precedence as ``extract_openet.py``. When footprint versions differ in size
    (e.g. 121 x 121 root files and 125 x 125 ``weighted`` files) the largest grid
    is used and every other footprint grid must nest inside it cell-for-cell.

Resampling
    Identical to ``extract_openet.py`` / OpenET_Comparison_v2: each clip is read
    through a rasterio ``WarpedVRT`` onto the grid with bilinear resampling,
    float64, NaN nodata, the GeoTIFF scale/offset applied, then stored as
    float32. With the default ``--tolerance 0.125`` (GDAL's default approximate
    transform) footprint-weighted ET from the cube matches extract_openet.py
    wherever the footprint grid equals the cube grid. ``--tolerance 1e-6`` uses
    an exact transform instead (values then do not depend on grid extent).

Incremental runs
    Each (site, model) group records the date, size and modification time of
    every clip it holds. On a rerun a group is skipped if nothing changed,
    appended to if only later dates were added, and rewritten otherwise (a gap
    filled, a clip replaced or removed, or an interrupted earlier write).
    Existing stores keep their grid; use ``--rebuild`` after footprint domains
    change.

Command line (needs rasterio, numpy, pandas, xarray, zarr; zarr>=3 recommended)::

    python openet_zarr.py                         # every site, incremental
    python openet_zarr.py --sites US-UTL US-UTV
    python openet_zarr.py --rebuild               # rescan footprint grids, rewrite all

In Python::

    from openet_zarr import open_site, footprint_weighted_et
    ds = open_site(r"C:\\...\\OpenET_Daily_Tiffs\\zarr\\US-UTV.zarr")   # et(model, time, y, x)
    table = footprint_weighted_et(ds, r"C:\\Users\\Hutto\\Documents\\flux\\footprints")
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
import xarray as xr
import zarr
from pyproj import CRS as ProjCRS
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import Affine
from rasterio.vrt import WarpedVRT

DEFAULT_MAIN_DIR = Path(r"C:\Users\Hutto\Documents\flux\OpenET_Daily_Tiffs")
DEFAULT_FOOTPRINT_DIR = Path(r"C:\Users\Hutto\Documents\flux\footprints")

MODELS = ("ensemble", "disalexi", "eemetric", "geesebal", "ptjpl", "sims", "ssebop")
# Same pattern as extract_openet.py.
CLIP_PATTERN = re.compile(
    r"_(ensemble|disalexi|eemetric|geesebal|ptjpl|sims|ssebop)_et_(\d{4})_(\d{2})_(\d{2})(?:_|\.)", re.I
)
SITE_DIR = re.compile(r"^US-[A-Za-z0-9]+$")
# Footprint folders, in extract_openet.py order: later folders win for the same date.
FOOTPRINT_FOLDERS = {
    "weighted": ("etw", ("", "weighted")),
    "unweighted": ("mean", ("daily_mean", "unweighted", "non_weighted")),
}
ZARR3 = int(zarr.__version__.split(".")[0]) >= 3
SCRIPT_VERSION = "1.1"


# --------------------------------------------------------------------------------------
# Grid
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Grid:
    crs: str          # e.g. "EPSG:32612"
    transform: tuple  # affine (a, b, c, d, e, f)
    width: int
    height: int

    @property
    def affine(self) -> Affine:
        return Affine(*self.transform)

    def warp_kwargs(self) -> dict:
        return dict(crs=CRS.from_user_input(self.crs), transform=self.affine,
                    width=self.width, height=self.height)

    def coords(self) -> tuple[np.ndarray, np.ndarray]:
        a, _, c, _, e, f = self.transform
        x = c + a * (np.arange(self.width) + 0.5)
        y = f + e * (np.arange(self.height) + 0.5)
        return x, y

    def offset_of(self, other: "Grid", tol: float = 1e-6) -> tuple[int, int]:
        """(row, col) of ``other``'s top-left cell inside this grid; raises if not nested."""
        if CRS.from_user_input(other.crs) != CRS.from_user_input(self.crs):
            raise ValueError(f"CRS differs: {other.crs} vs {self.crs}")
        a, b, c, d, e, f = self.transform
        oa, ob, oc, od, oe, of = other.transform
        if b or d or ob or od:
            raise ValueError("rotated grids are not supported")
        if abs(oa - a) > tol * abs(a) or abs(oe - e) > tol * abs(e):
            raise ValueError(f"resolution differs: {(oa, oe)} vs {(a, e)}")
        col, row = (oc - c) / a, (of - f) / e
        if abs(col - round(col)) > tol or abs(row - round(row)) > tol:
            raise ValueError(f"grid not aligned (offset {row:.6f} rows, {col:.6f} cols)")
        row, col = int(round(row)), int(round(col))
        if row < 0 or col < 0 or row + other.height > self.height or col + other.width > self.width:
            raise ValueError("grid extends outside the cube grid")
        return row, col

    def to_attrs(self) -> dict:
        return {"grid_crs": self.crs, "grid_transform": list(self.transform),
                "grid_width": self.width, "grid_height": self.height}

    @classmethod
    def from_attrs(cls, attrs: dict) -> "Grid":
        return cls(attrs["grid_crs"], tuple(float(v) for v in attrs["grid_transform"]),
                   int(attrs["grid_width"]), int(attrs["grid_height"]))

    @classmethod
    def from_raster(cls, src) -> "Grid":
        crs = src.crs.to_string() if src.crs.to_epsg() else src.crs.to_wkt()
        return cls(crs, tuple(src.transform)[:6], src.width, src.height)


def select_footprints(site: str, footprint_dir: Path) -> dict[str, dict[pd.Timestamp, Path]]:
    """{'weighted'|'unweighted': {date: path}} with extract_openet.py's folder precedence."""
    out = {}
    for kind, (layer, folders) in FOOTPRINT_FOLDERS.items():
        pattern = re.compile(rf"ffp_{re.escape(site)}_daily_{layer}_(\d{{8}})\.tiff?$", re.I)
        indexed = {}
        for name in folders:
            folder = footprint_dir / site / name if name else footprint_dir / site
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.tif*")):
                match = pattern.fullmatch(path.name)
                if match:
                    indexed[pd.Timestamp(match[1])] = path
        out[kind] = indexed
    return out


def footprint_grid(site: str, footprint_dir: Path, workers: int = 4) -> tuple[Grid, dict]:
    """Largest footprint grid for ``site``; every selected footprint must nest inside it."""
    selected = select_footprints(site, footprint_dir)
    paths = sorted({p for kind in selected.values() for p in kind.values()})
    if not paths:
        raise FileNotFoundError(f"no daily footprint rasters for {site} under {footprint_dir / site}")

    def header(path):
        with rasterio.open(path) as src:
            return Grid.from_raster(src)

    def key(g: Grid):
        return (g.crs, tuple(round(v, 6) for v in g.transform), g.width, g.height)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        grids = list(pool.map(header, paths))
    counts = Counter(key(g) for g in grids)
    examples = {}
    for g, p in zip(grids, paths):
        examples.setdefault(key(g), (g, p))
    biggest = max(examples.values(), key=lambda gp: gp[0].width * gp[0].height)[0]
    problems = []
    for k, (g, p) in examples.items():
        try:
            biggest.offset_of(g)
        except ValueError as exc:
            problems.append(f"{p.name}: {exc}")
    if problems:
        raise ValueError(f"{site}: footprint grids do not nest in one grid:\n  " + "\n  ".join(problems))
    summary = {f"{g.width}x{g.height} @ ({g.transform[2]:.4f}, {g.transform[5]:.4f})": counts[k]
               for k, (g, _) in examples.items()}
    return biggest, summary


# --------------------------------------------------------------------------------------
# Clips
# --------------------------------------------------------------------------------------
def discover_clips(site_dir: Path) -> tuple[dict[str, dict[pd.Timestamp, Path]], list[str]]:
    """{model: {date: path}} for the model folders of one site, plus warnings."""
    clips, warnings = {}, []
    for folder in sorted(p for p in site_dir.iterdir() if p.is_dir()):
        model = folder.name.lower()
        if model not in MODELS:
            continue
        indexed = {}
        for path in sorted(folder.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() not in {".tif", ".tiff"}:
                continue
            match = CLIP_PATTERN.search(path.name)
            if not match:
                continue
            if match[1].lower() != model:
                warnings.append(f"{path.name}: model in name does not match folder {folder.name}; skipped")
                continue
            date = pd.Timestamp(f"{match[2]}-{match[3]}-{match[4]}")
            if date in indexed:
                raise ValueError(f"ambiguous {model} clips for {date.date()}: {indexed[date].name} / {path.name}")
            indexed[date] = path
        if indexed:
            clips[model] = indexed
    return clips, warnings


def signature(path: Path) -> tuple[int, int]:
    st = path.stat()
    return int(st.st_mtime), int(st.st_size)


def warp_clip(path: Path, grid: Grid, tolerance: float) -> np.ndarray:
    """One clip on the footprint grid, exactly as extract_openet.py aligns it."""
    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(f"{path.name}: missing CRS")
        with WarpedVRT(src, **grid.warp_kwargs(), dtype="float64", nodata=np.nan,
                       resampling=Resampling.bilinear, tolerance=tolerance) as vrt:
            raw = vrt.read(1, masked=True).filled(np.nan)
        return (raw * src.scales[0] + src.offsets[0]).astype("float32")


# --------------------------------------------------------------------------------------
# Zarr I/O
# --------------------------------------------------------------------------------------
def _spatial_ref_attrs(grid: Grid) -> dict:
    attrs = ProjCRS.from_user_input(grid.crs).to_cf()
    attrs["spatial_ref"] = attrs["crs_wkt"]                      # GDAL / rioxarray
    attrs["GeoTransform"] = " ".join(repr(v) for v in grid.affine.to_gdal())
    return attrs


def _compression() -> dict:
    if ZARR3:
        from zarr.codecs import BloscCodec
        return {"compressors": (BloscCodec(cname="zstd", clevel=5, shuffle="bitshuffle"),)}
    from numcodecs import Blosc
    return {"compressor": Blosc(cname="zstd", clevel=5, shuffle=Blosc.BITSHUFFLE)}


def _zarr_kwargs() -> dict:
    return {"consolidated": False, **({"zarr_format": 3} if ZARR3 else {})}


def build_dataset(site: str, model: str, grid: Grid, dates, arrays, signatures, tolerance) -> xr.Dataset:
    x, y = grid.coords()
    mtime, size = (np.array(v, dtype="int64") for v in zip(*signatures))
    return xr.Dataset(
        {
            "et": (("time", "y", "x"), np.stack(arrays), {
                "long_name": "OpenET daily actual evapotranspiration",
                "units": "mm/day", "model": model, "grid_mapping": "spatial_ref",
                "resampling": "bilinear (rasterio WarpedVRT, float64, scale/offset applied)",
                "warp_tolerance_px": tolerance,
            }),
            # Bookkeeping for incremental updates. No CF "units" here: "seconds since ..." would be
            # decoded as datetimes by xarray.
            "source_mtime": (("time",), mtime, {"long_name": "clip modification time (integer seconds, Unix epoch)"}),
            "source_size": (("time",), size, {"long_name": "clip file size (bytes)"}),
        },
        coords={
            "time": ("time", pd.DatetimeIndex(dates)),
            "y": ("y", y, {"standard_name": "projection_y_coordinate", "units": "m", "axis": "Y"}),
            "x": ("x", x, {"standard_name": "projection_x_coordinate", "units": "m", "axis": "X"}),
            "spatial_ref": ((), np.int32(0), _spatial_ref_attrs(grid)),
        },
        attrs={"site": site, "model": model, "complete": False},
    )


def read_group_index(store: Path, model: str) -> dict[pd.Timestamp, tuple[int, int]] | None:
    """Stored {date: (mtime, size)} for a complete group, else None."""
    try:
        group = zarr.open_group(str(store), mode="r", path=model)
        attrs = dict(group.attrs)
        ds = xr.open_dataset(store, engine="zarr", group=model, consolidated=False,
                             chunks=None, mask_and_scale=False)
    except Exception:
        return None
    with ds:
        if not attrs.get("complete") or attrs.get("n_days") != ds.sizes.get("time"):
            return None
        times = pd.DatetimeIndex(ds["time"].values)
        return dict(zip(times, zip(ds["source_mtime"].values.tolist(), ds["source_size"].values.tolist())))


def _mark(store: Path, model: str, complete: bool, n_days: int | None = None) -> None:
    group = zarr.open_group(str(store), mode="r+", path=model)
    group.attrs.update({"complete": complete, **({"n_days": n_days} if n_days is not None else {}),
                        "updated": datetime.now().isoformat(timespec="seconds")})


def write_group(store: Path, ds: xr.Dataset, time_chunk: int) -> None:
    """Create or replace one model group."""
    h, w = ds.sizes["y"], ds.sizes["x"]
    encoding = {
        "et": {"chunks": (time_chunk, h, w), **_compression()},
        "time": {"units": "days since 1970-01-01", "calendar": "proleptic_gregorian",
                 "dtype": "int32", "chunks": (4096,)},
        "source_mtime": {"chunks": (4096,)},
        "source_size": {"chunks": (4096,)},
    }
    model = ds.attrs["model"]
    ds.to_zarr(store, group=model, mode="w", encoding=encoding, **_zarr_kwargs())
    _mark(store, model, True, ds.sizes["time"])


def append_group(store: Path, ds: xr.Dataset) -> None:
    model = ds.attrs["model"]
    _mark(store, model, False)
    new = ds.drop_vars(["x", "y", "spatial_ref"])
    new.attrs = {}
    new.to_zarr(store, group=model, append_dim="time", **_zarr_kwargs())
    n_days = xr.open_dataset(store, engine="zarr", group=model, consolidated=False, chunks=None).sizes["time"]
    _mark(store, model, True, n_days)


def store_grid(store: Path) -> Grid | None:
    try:
        return Grid.from_attrs(dict(zarr.open_group(str(store), mode="r").attrs))
    except Exception:
        return None


# --------------------------------------------------------------------------------------
# Build / update one site
# --------------------------------------------------------------------------------------
def update_site(site: str, main_dir: Path, footprint_dir: Path, zarr_dir: Path, *, rebuild: bool = False,
                workers: int = 4, time_chunk: int = 128, tolerance: float = 0.125, log=print) -> list[dict]:
    store = zarr_dir / f"{site}.zarr"
    clips, warnings = discover_clips(main_dir / site)
    for w in warnings:
        log(f"  WARNING {w}")
    if not clips:
        return [{"site": site, "status": "no_clips"}]

    grid = None if rebuild else store_grid(store)
    if grid is None:
        grid, grid_summary = footprint_grid(site, footprint_dir, workers)
        log(f"  grid {grid.width}x{grid.height} {grid.crs} from footprints {grid_summary}")
        old = store_grid(store)
        if old is not None and old != grid:
            log(f"  footprint grid changed ({old.width}x{old.height} -> {grid.width}x{grid.height}); rewriting all groups")
        root = zarr.open_group(str(store), mode="a", **({"zarr_format": 3} if ZARR3 else {}))
        root.attrs.update({
            "site": site, **grid.to_attrs(), "grid_footprint_versions": grid_summary,
            "openet_dir": str(main_dir / site), "footprint_dir": str(footprint_dir / site),
            "method": "bilinear WarpedVRT of each clip onto the footprint grid (as extract_openet.py)",
            "warp_tolerance_px": tolerance, "units": "mm/day",
            "created_by": f"openet_zarr.py {SCRIPT_VERSION}", "updated": datetime.now().isoformat(timespec="seconds"),
        })
        rebuild = True  # new or re-gridded store: write every group from scratch
    else:
        stored_tol = dict(zarr.open_group(str(store), mode="r").attrs).get("warp_tolerance_px")
        if stored_tol is not None and float(stored_tol) != tolerance:
            raise ValueError(f"{store.name} was built with --tolerance {stored_tol}; rerun with that value or --rebuild")

    records = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for model, by_date in sorted(clips.items()):
            record = {"site": site, "model": model, "clips": len(by_date)}
            started = time.time()
            try:
                current = {d: signature(p) for d, p in by_date.items()}
                stored = None if rebuild else read_group_index(store, model)
                if stored is not None and stored == current:
                    record["status"] = "unchanged"
                    records.append(record)
                    continue
                changed = stored is None or any(current.get(d) != s for d, s in stored.items())
                new_dates = sorted(set(current) - set(stored or {}))
                if not changed and new_dates and new_dates[0] > max(stored):
                    dates, action = new_dates, "appended"
                else:
                    dates, action = sorted(current), ("created" if stored is None and not store_has(store, model)
                                                      else "rewritten")
                arrays = list(pool.map(lambda d: warp_clip(by_date[d], grid, tolerance), dates))
                ds = build_dataset(site, model, grid, dates, arrays, [current[d] for d in dates], tolerance)
                if action == "appended":
                    append_group(store, ds)
                else:
                    write_group(store, ds, time_chunk)
                record.update(status=action, days_written=len(dates),
                              first=str(dates[0].date()), last=str(dates[-1].date()))
            except Exception as exc:  # keep going with the other models
                record.update(status="error", error=f"{type(exc).__name__}: {exc}")
            record["seconds"] = round(time.time() - started, 1)
            log(f"  {model:9s} {record['status']:10s} " + (
                f"{record.get('days_written', 0)} days {record.get('first', '')}..{record.get('last', '')}"
                if record["status"] in {"created", "rewritten", "appended"} else record.get("error", "")))
            records.append(record)
    unchanged = [r["model"] for r in records if r.get("status") == "unchanged"]
    if unchanged:
        log(f"  unchanged: {', '.join(unchanged)}")
    return records


def store_has(store: Path, model: str) -> bool:
    try:
        zarr.open_group(str(store), mode="r", path=model)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------------------
# Reading and footprint weighting
# --------------------------------------------------------------------------------------
def open_site(store, models=None, chunks="auto") -> xr.Dataset:
    """Dataset with ``et(model, time, y, x)``; days a model lacks are NaN.

    ``chunks="auto"`` gives lazy dask arrays (one Zarr chunk each) when dask is
    installed; otherwise the site is loaded into memory (largest site ~0.8 GB).
    """
    if chunks == "auto":
        try:
            import dask  # noqa: F401
            chunks = {}
        except ImportError:
            chunks = None
    store = Path(store)
    root = zarr.open_group(str(store), mode="r")
    models = list(models) if models else sorted(k for k in root.group_keys())
    parts = []
    for model in models:
        ds = xr.open_dataset(store, engine="zarr", group=model, consolidated=False, chunks=chunks)
        parts.append(ds[["et"]])
    out = xr.concat(parts, dim=pd.Index(models, name="model"), join="outer", fill_value=np.nan,
                    coords="minimal", compat="override", combine_attrs="drop")
    out.attrs = dict(root.attrs)
    out["et"].attrs = {k: v for k, v in parts[0]["et"].attrs.items() if k != "model"}
    return out


def _read_footprint(path: Path):
    """Weights as extract_openet.py reads them: (phi, grid, status)."""
    with rasterio.open(path) as r:
        a = r.read(1, masked=True).astype("float64").filled(np.nan)
        a = a * r.scales[0] + r.offsets[0]
        grid = Grid.from_raster(r)
    finite = np.isfinite(a)
    if np.any(a[finite] < 0):
        return None, grid, "negative_footprint_weights"
    phi = np.where(finite, a, 0.0)
    if phi.sum() <= 0:
        return None, grid, "empty_footprint"
    return phi, grid, "ready"


def footprint_weighted_et(ds: xr.Dataset, footprint_dir, kind: str = "weighted",
                          block: int = 128) -> pd.DataFrame:
    """Daily footprint-weighted ET for every model, as extract_openet.py computes it.

    ET_fp = sum(phi * ET) / sum(phi) over cells with positive weight and finite ET;
    valid_weight_fraction = that weight / total footprint weight ('ok' when >= 0.9).
    """
    site = ds.attrs["site"]
    cube = Grid.from_attrs(ds.attrs)
    footprints = select_footprints(site, Path(footprint_dir))[kind]
    times = pd.DatetimeIndex(ds["time"].values)
    models = [str(m) for m in ds["model"].values]
    rows = []
    for start in range(0, len(times), block):
        stop = min(start + block, len(times))
        todo = [i for i in range(start, stop) if times[i] in footprints]
        if not todo:
            continue
        et_block = ds["et"].isel(time=slice(start, stop)).transpose("model", "time", "y", "x").values
        for i in todo:
            date, path = times[i], footprints[times[i]]
            phi, grid, status = _read_footprint(path)
            base = dict(date=date, footprint_file=str(path))
            if phi is None:
                rows += [dict(base, model=m, status=status) for m in models]
                continue
            try:
                r0, c0 = cube.offset_of(grid)
            except ValueError as exc:
                rows += [dict(base, model=m, status=f"footprint_grid_mismatch: {exc}") for m in models]
                continue
            et = et_block[:, i - start, r0:r0 + grid.height, c0:c0 + grid.width].astype("float64")
            total = phi.sum()
            for k, model in enumerate(models):
                valid = (phi > 0) & np.isfinite(et[k])
                n, weight = int(valid.sum()), float(phi[valid].sum())
                row = dict(base, model=model, valid_overlap_pixels=n, valid_weight_fraction=weight / total)
                if not np.isfinite(et[k]).any():
                    row["status"] = "missing_openet"
                elif weight <= 0:
                    row["status"] = "no_valid_overlap"
                else:
                    row.update(ET_fp=float(np.dot(phi[valid], et[k][valid]) / weight),
                               ET_mean=float(et[k][valid].mean()),
                               status="ok" if weight / total >= 0.9 else "low_coverage")
                rows.append(row)
    cols = ["date", "model", "ET_fp", "ET_mean", "valid_weight_fraction", "valid_overlap_pixels",
            "status", "footprint_file"]
    out = pd.DataFrame(rows, columns=cols)
    # Fixed dtypes, also when there are no rows (e.g. a site without that footprint kind).
    out["date"] = pd.to_datetime(out["date"]).astype("datetime64[ns]")
    out = out.astype({c: "float64" for c in ("ET_fp", "ET_mean", "valid_weight_fraction", "valid_overlap_pixels")})
    return out.sort_values(["date", "model"], ignore_index=True)


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Stack clipped daily OpenET GeoTIFFs into per-site Zarr "
                                            "stores on each site's footprint grid.")
    p.add_argument("--main-dir", type=Path, default=DEFAULT_MAIN_DIR,
                   help="OpenET_Daily_Tiffs folder with <site>/<model>/ clips (default: %(default)s).")
    p.add_argument("--footprint-dir", type=Path, default=DEFAULT_FOOTPRINT_DIR,
                   help="Folder with <site>/ffp_<site>_daily_*.tif footprints (default: %(default)s).")
    p.add_argument("--zarr-dir", type=Path, default=None, help="Output folder (default: MAIN_DIR/zarr).")
    p.add_argument("--sites", nargs="+", default=None, help="Sites to process (default: every US-* folder).")
    p.add_argument("--rebuild", action="store_true",
                   help="Rescan footprint grids and rewrite every group.")
    p.add_argument("--workers", type=int, default=4, help="Threads for reading/warping clips.")
    p.add_argument("--time-chunk", type=int, default=128, help="Days per Zarr chunk (default: %(default)s).")
    p.add_argument("--tolerance", type=float, default=0.125,
                   help="WarpedVRT approximation tolerance in pixels; 0.125 matches extract_openet.py "
                        "(default: %(default)s).")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    zarr_dir = args.zarr_dir or args.main_dir / "zarr"
    if not args.main_dir.is_dir():
        print(f"ERROR: main dir not found: {args.main_dir}", file=sys.stderr)
        return 2
    sites = args.sites or sorted(p.name for p in args.main_dir.iterdir() if p.is_dir() and SITE_DIR.match(p.name))
    zarr_dir.mkdir(parents=True, exist_ok=True)
    print(f"Clips:      {args.main_dir}\nFootprints: {args.footprint_dir}\nZarr:       {zarr_dir}\n"
          f"Sites:      {', '.join(sites)}\nzarr {zarr.__version__}, xarray {xr.__version__}, rasterio {rasterio.__version__}")
    records = []
    for site in sites:
        print(f"\n{site}")
        try:
            records += update_site(site, args.main_dir, args.footprint_dir, zarr_dir, rebuild=args.rebuild,
                                   workers=args.workers, time_chunk=args.time_chunk, tolerance=args.tolerance)
        except Exception as exc:
            print(f"  ERROR {type(exc).__name__}: {exc}")
            records.append({"site": site, "status": "error", "error": f"{type(exc).__name__}: {exc}"})
    summary_path = zarr_dir / "zarr_build_summary.json"
    summary_path.write_text(json.dumps({"run": datetime.now().isoformat(timespec="seconds"),
                                        "records": records}, indent=2) + "\n", encoding="utf-8")
    counts = Counter(r["status"] for r in records)
    print("\n" + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) + f"\nSummary: {summary_path}")
    return 1 if counts.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
