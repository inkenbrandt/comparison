#!/usr/bin/env python3
"""
Split multi-station OpenET GeoTIFFs into per-station clips.

An OpenET API raster export requested for several sites at once arrives as a
single GeoTIFF that covers all of them, named like::

    US-UTD_US-UTG_US-UTM_US-UTW_geesebal_et_2024_04_01_6cbaf.tif
    \\_______ stations ________/ \\model/ \\var/ \\__date__/ \\tag/

This module clips each such file to each listed station's extent polygon and
writes the result to::

    <out_dir>/<STATION>/<model>/<STATION>_<model>_<variable>_<date>.tif

Extents are read from GeoJSON files whose file names contain the station ID,
e.g. ``US-UTD_download_extent.geojson``. All features in a file are used
together. GeoJSON coordinates are assumed to be WGS84 lon/lat (RFC 7946)
unless the file carries a legacy ``crs`` member; they are reprojected to each
raster's CRS before clipping.

Behaviour
---------
* Clips keep the source grid: the output transform is the source transform
  shifted by whole pixels, and no resampling is done.
* Pixels outside the polygon are set to the source nodata value (unless
  ``keep_bbox``). By default every pixel the polygon touches is kept
  (``all_touched=True``), so the clip covers the full extent.
* NaN pixels are written as the source nodata value, so a GIS sees a
  single nodata convention.
* A station that is named in the raster but has no usable extent, or whose
  clip contains no valid pixels, is skipped and reported, not written.
* Optional fallback: stations without a GeoJSON extent can get a square
  extent centred on ``station_latitude``/``station_longitude`` from a
  station ``.ini`` file (``[METADATA]`` section, keyed by ``site_id``).
* If two source files would produce the same output (e.g. the same date
  downloaded twice), the first in sorted order is used and the other is
  recorded as ``duplicate``.
* A ``split_manifest.csv`` is written to ``out_dir`` listing every
  (source file, station) pair with its status and valid-pixel count.

Command line
------------
    python split_openet_by_station.py RASTERS... --extents DIR --out DIR
        [--pattern "*.tif"] [--recursive] [--overwrite] [--dry-run]
        [--workers N] [--centers-only] [--keep-bbox]
        [--station-ini DIR --fallback-halfwidth-m 500]

Requires: numpy, rasterio.
"""

from __future__ import annotations

import argparse
import configparser
import csv
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.errors import WindowError
from rasterio.features import geometry_mask, geometry_window
from rasterio.warp import transform as warp_transform
from rasterio.warp import transform_geom

log = logging.getLogger("split_openet")

# AmeriFlux-style site ID: two-letter country code, hyphen, three characters.
STATION_RE = re.compile(r"[A-Z]{2}-[A-Za-z0-9]{3}")

# Stations, model, variable, date and an optional request tag. Matched with
# re.search on the file stem so a leading prefix (e.g. "0ada966d-") is ignored.
# The variable is non-greedy so multi-token variables such as "et_reference"
# still parse; the date is YYYY_MM_DD (daily) or YYYY_MM (monthly).
OPENET_NAME_RE = re.compile(
    r"(?P<stations>(?:[A-Z]{2}-[A-Za-z0-9]{3}_)+)"
    r"(?P<model>[A-Za-z0-9]+)_"
    r"(?P<variable>[A-Za-z0-9_]+?)_"
    r"(?P<date>\d{4}_\d{2}(?:_\d{2})?)"
    r"(?:_(?P<tag>[A-Za-z0-9]+))?$"
)

WGS84 = CRS.from_epsg(4326)
MANIFEST_FIELDS = [
    "source", "station", "model", "variable", "date", "status",
    "output", "n_pixels_in_extent", "n_valid", "valid_fraction", "extent_source",
    "note",
]


# --------------------------------------------------------------------------
# File-name parsing
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class OpenETName:
    """Parsed components of an OpenET raster export file name."""

    stations: tuple[str, ...]
    model: str
    variable: str
    date: str
    tag: str | None

    def output_name(self, station: str) -> str:
        return f"{station}_{self.model}_{self.variable}_{self.date}.tif"


def parse_openet_filename(path: str | Path) -> OpenETName | None:
    """Parse an OpenET export name; return ``None`` if it does not match.

    >>> n = parse_openet_filename("US-UTD_US-UTG_geesebal_et_2024_04_01_6cbaf.tif")
    >>> n.stations, n.model, n.variable, n.date, n.tag
    (('US-UTD', 'US-UTG'), 'geesebal', 'et', '2024_04_01', '6cbaf')
    """
    p = Path(path)
    if p.suffix.lower() not in (".tif", ".tiff"):
        return None
    m = OPENET_NAME_RE.search(p.stem)
    if m is None:
        return None
    stations = tuple(STATION_RE.findall(m["stations"]))
    return OpenETName(
        stations=stations,
        model=m["model"].lower(),
        variable=m["variable"].lower(),
        date=m["date"],
        tag=m["tag"],
    )


# --------------------------------------------------------------------------
# Station extents
# --------------------------------------------------------------------------
@dataclass
class StationExtent:
    """One station's clip polygon(s) as GeoJSON geometry dicts."""

    station: str
    geometries: list[dict]
    crs: CRS
    source: str
    _cache: dict = field(default_factory=dict, repr=False, compare=False)

    def geometries_in(self, dst_crs: CRS) -> list[dict]:
        """Return the geometries reprojected to ``dst_crs`` (cached)."""
        key = dst_crs.to_wkt()
        if key not in self._cache:
            if CRS.from_user_input(dst_crs) == self.crs:
                self._cache[key] = self.geometries
            else:
                self._cache[key] = [
                    transform_geom(self.crs, dst_crs, g) for g in self.geometries
                ]
        return self._cache[key]


def _geojson_crs(doc: dict) -> CRS:
    """CRS of a GeoJSON document: legacy ``crs`` member if present, else WGS84."""
    name = (doc.get("crs") or {}).get("properties", {}).get("name")
    if not name:
        return WGS84
    crs = CRS.from_user_input(name)
    # CRS84 is lon/lat WGS84; rasterio's EPSG:4326 is also handled lon/lat.
    return WGS84 if crs == CRS.from_user_input("OGC:CRS84") else crs


def _iter_geometries(doc: dict) -> Iterable[dict]:
    kind = doc.get("type")
    if kind == "FeatureCollection":
        for feat in doc.get("features") or []:
            if feat and feat.get("geometry"):
                yield feat["geometry"]
    elif kind == "Feature":
        if doc.get("geometry"):
            yield doc["geometry"]
    elif kind:  # bare geometry
        yield doc


def load_extents(
    extent_dir: str | Path, pattern: str = "*.geojson"
) -> tuple[dict[str, StationExtent], list[str]]:
    """Load station extents from GeoJSON files named with a station ID.

    Returns ``(extents, problems)`` where ``problems`` lists human-readable
    reasons for files that yielded no usable extent.
    """
    extents: dict[str, StationExtent] = {}
    problems: list[str] = []
    for path in sorted(Path(extent_dir).glob(pattern)):
        ids = STATION_RE.findall(path.stem)
        if not ids:
            problems.append(f"{path.name}: no station ID in file name")
            continue
        station = ids[0]
        try:
            doc = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{path.name}: unreadable ({exc})")
            continue
        geoms = list(_iter_geometries(doc))
        if not geoms:
            problems.append(f"{path.name}: {station} extent has no features/geometry")
            continue
        crs = _geojson_crs(doc)
        if station in extents:
            prev = extents[station]
            if prev.crs != crs:
                geoms = [transform_geom(crs, prev.crs, g) for g in geoms]
            log.warning("%s: second extent file for %s; using union with %s",
                        path.name, station, prev.source)
            prev.geometries.extend(geoms)
            prev.source += f";{path.name}"
        else:
            extents[station] = StationExtent(station, geoms, crs, path.name)
    return extents, problems


def extents_from_ini(ini_dir: str | Path, halfwidth_m: float) -> dict[str, StationExtent]:
    """Square extents centred on station coordinates from ``*.ini`` files.

    Reads ``site_id``, ``station_latitude`` and ``station_longitude`` from the
    ``[METADATA]`` section. The square is built in the station's UTM zone
    (side = 2 * ``halfwidth_m``) and stored as WGS84 lon/lat.
    """
    out: dict[str, StationExtent] = {}
    for path in sorted(Path(ini_dir).glob("*.ini")):
        cfg = configparser.ConfigParser(interpolation=None)
        try:
            cfg.read(path)
            md = cfg["METADATA"]
            station = md["site_id"].strip()
            lat = float(md["station_latitude"])
            lon = float(md["station_longitude"])
        except (KeyError, ValueError, configparser.Error) as exc:
            log.warning("%s: skipped as fallback source (%s)", path.name, exc)
            continue
        zone = int((lon + 180.0) // 6.0) + 1
        utm = CRS.from_epsg((32600 if lat >= 0 else 32700) + zone)
        (x,), (y,) = warp_transform(WGS84, utm, [lon], [lat])
        h = float(halfwidth_m)
        square = {
            "type": "Polygon",
            "coordinates": [[(x - h, y - h), (x + h, y - h), (x + h, y + h),
                             (x - h, y + h), (x - h, y - h)]],
        }
        out[station] = StationExtent(
            station, [transform_geom(utm, WGS84, square)], WGS84,
            f"{path.name} (+/-{h:g} m square)",
        )
    return out


# --------------------------------------------------------------------------
# Clipping
# --------------------------------------------------------------------------
@dataclass
class Clip:
    data: np.ndarray            # (bands, rows, cols), nodata already filled
    transform: rasterio.Affine
    n_inside: int               # pixels inside the extent (per band)
    n_valid: int                # inside, not NaN, not nodata (band 1)


def clip_to_geometries(
    src: rasterio.io.DatasetReader,
    geoms: list[dict],
    *,
    all_touched: bool = True,
    keep_bbox: bool = False,
) -> Clip:
    """Clip an open raster to geometries already in the raster's CRS.

    Raises ``WindowError`` if the geometries do not overlap the raster.
    """
    win = geometry_window(src, geoms)  # whole-pixel window, clamped to raster
    data = src.read(window=win)
    transform = src.window_transform(win)
    rows, cols = data.shape[1:]

    if keep_bbox:
        inside = np.ones((rows, cols), dtype=bool)
    else:
        inside = ~geometry_mask(geoms, out_shape=(rows, cols),
                                transform=transform, all_touched=all_touched)

    nodata = src.nodata
    invalid = ~inside[None, :, :]
    if np.issubdtype(data.dtype, np.floating):
        invalid = invalid | np.isnan(data)
    if nodata is not None and not np.isnan(nodata):
        invalid = invalid | (data == nodata)
    if nodata is not None:
        data = np.where(invalid, np.asarray(nodata, dtype=data.dtype), data)

    return Clip(
        data=data,
        transform=transform,
        n_inside=int(inside.sum()),
        n_valid=int((~invalid[0]).sum()),
    )


def write_clip(
    src: rasterio.io.DatasetReader, clip: Clip, dst_path: Path, extra_tags: dict
) -> None:
    """Write a clip with the source's dtype, nodata, compression and metadata."""
    bands, rows, cols = clip.data.shape
    profile = src.profile.copy()
    for k in ("blockxsize", "blockysize", "tiled"):
        profile.pop(k, None)  # clips are small; plain strips are fine
    profile.update(driver="GTiff", height=rows, width=cols,
                   transform=clip.transform, count=bands)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst_path.parent, prefix=f".{dst_path.stem}.",
                               suffix=".part.tif")
    os.close(fd)
    try:
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(clip.data)
            dst.update_tags(**{**src.tags(), **extra_tags})
            for i in range(1, bands + 1):
                if src.descriptions[i - 1]:
                    dst.set_band_description(i, src.descriptions[i - 1])
                if src.tags(i):
                    dst.update_tags(i, **src.tags(i))
            dst.scales, dst.offsets = src.scales, src.offsets
            if any(src.units):
                dst.units = src.units
        os.replace(tmp, dst_path)  # atomic: an interrupted run leaves no half-file
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
def split_file(
    path: str | Path,
    extents: dict[str, StationExtent],
    out_dir: str | Path,
    *,
    stations: Iterable[str] | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    all_touched: bool = True,
    keep_bbox: bool = False,
) -> list[dict]:
    """Clip one OpenET raster to every station named in its file name.

    ``stations`` optionally restricts which of those stations are processed.
    Returns one manifest row per (file, station).
    """
    path, out_dir = Path(path), Path(out_dir)
    name = parse_openet_filename(path)
    if name is None:
        return [_row(path, None, None, "unparsed_name")]

    wanted = name.stations
    if stations is not None:
        keep = set(stations)
        wanted = tuple(s for s in name.stations if s in keep)

    rows: list[dict] = []
    todo: list[tuple[str, Path]] = []
    for station in wanted:
        dst = out_dir / station / name.model / name.output_name(station)
        if station not in extents:
            rows.append(_row(path, name, station, "no_extent"))
        elif dst.exists() and not overwrite:
            rows.append(_row(path, name, station, "exists", dst,
                             extent=extents[station].source))
        elif dry_run:
            rows.append(_row(path, name, station, "planned", dst,
                             extent=extents[station].source))
        else:
            todo.append((station, dst))
    if not todo:
        return rows

    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(f"{path.name}: raster has no CRS")
        for station, dst in todo:
            ext = extents[station]
            try:
                clip = clip_to_geometries(
                    src, ext.geometries_in(src.crs),
                    all_touched=all_touched, keep_bbox=keep_bbox,
                )
            except WindowError:
                rows.append(_row(path, name, station, "outside_raster",
                                 extent=ext.source))
                continue
            stats = dict(n_inside=clip.n_inside, n_valid=clip.n_valid)
            if clip.n_valid == 0:
                rows.append(_row(path, name, station, "no_valid_data",
                                 extent=ext.source, **stats))
                continue
            write_clip(src, clip, dst, {
                "OPENET_SOURCE_FILE": path.name,
                "OPENET_STATION": station,
                "OPENET_MODEL": name.model,
                "OPENET_VARIABLE": name.variable,
                "OPENET_DATE": name.date,
                "CLIP_EXTENT_SOURCE": ext.source,
            })
            rows.append(_row(path, name, station, "written", dst,
                             extent=ext.source, **stats))
    return rows


def _row(path, name, station, status, dst=None, extent="", n_inside=None,
         n_valid=None, note=""):
    return {
        "source": str(path),
        "station": station or "",
        "model": name.model if name else "",
        "variable": name.variable if name else "",
        "date": name.date if name else "",
        "status": status,
        "output": str(dst) if dst else "",
        "n_pixels_in_extent": "" if n_inside is None else n_inside,
        "n_valid": "" if n_valid is None else n_valid,
        "valid_fraction": "" if not n_inside else round(n_valid / n_inside, 4),
        "extent_source": extent,
        "note": note,
    }


def find_rasters(inputs: Iterable[str | Path], pattern: str, recursive: bool,
                 exclude: Path | None = None) -> list[Path]:
    """Expand files/directories into a sorted list of raster paths."""
    found: set[Path] = set()
    for item in map(Path, inputs):
        if item.is_dir():
            found.update(item.rglob(pattern) if recursive else item.glob(pattern))
        elif item.is_file():
            found.add(item)
        else:
            log.warning("not found: %s", item)
    files = sorted(p.resolve() for p in found)
    if exclude is not None:  # never re-split our own outputs
        ex = exclude.resolve()
        files = [p for p in files if ex not in p.parents]
    return files


def plan_jobs(files: list[Path]) -> tuple[list[tuple[Path, list[str] | None]], list[dict]]:
    """Give each output (station, model, variable, date) to exactly one file.

    Files are taken in the given (sorted) order; a later file that would write
    an output already claimed gets a ``duplicate`` row for that station.
    Prevents two workers writing the same output at once.
    """
    claimed: dict[tuple, Path] = {}
    jobs: list[tuple[Path, list[str] | None]] = []
    dup_rows: list[dict] = []
    for f in files:
        name = parse_openet_filename(f)
        if name is None:
            jobs.append((f, None))  # reported as unparsed_name
            continue
        keep = []
        for st in name.stations:
            key = (st, name.model, name.variable, name.date)
            if key in claimed:
                dup_rows.append(_row(f, name, st, "duplicate",
                                     note=f"same output as {claimed[key].name}"))
            else:
                claimed[key] = f
                keep.append(st)
        if keep:
            jobs.append((f, keep))
    return jobs, dup_rows


def split_many(
    files: list[Path],
    extents: dict[str, StationExtent],
    out_dir: Path,
    *,
    workers: int = 1,
    **kwargs,
) -> list[dict]:
    """Run :func:`split_file` over many rasters, optionally in parallel."""
    jobs, rows = plan_jobs(files)
    if workers <= 1:
        for i, (f, sts) in enumerate(jobs, 1):
            rows.extend(_safe_split(f, extents, out_dir, stations=sts, **kwargs))
            if i % 100 == 0:
                log.info("%d/%d files", i, len(jobs))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_safe_split, f, extents, out_dir, stations=sts, **kwargs)
                    for f, sts in jobs]
            for i, fut in enumerate(as_completed(futs), 1):
                rows.extend(fut.result())
                if i % 100 == 0:
                    log.info("%d/%d files", i, len(jobs))
    return sorted(rows, key=lambda r: (r["source"], r["station"]))


def _safe_split(f, extents, out_dir, **kwargs) -> list[dict]:
    try:
        return split_file(f, extents, out_dir, **kwargs)
    except Exception as exc:  # keep going; record the failure
        log.error("%s: %s", Path(f).name, exc)
        return [_row(f, parse_openet_filename(f), None, "error", note=str(exc))]


def write_manifest(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=MANIFEST_FIELDS)
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Clip multi-station OpenET GeoTIFFs into "
                    "<out>/<STATION>/<model>/ per-station files.")
    ap.add_argument("rasters", nargs="+",
                    help="OpenET GeoTIFF files and/or directories containing them")
    ap.add_argument("--extents", required=True, type=Path,
                    help="directory of station extent GeoJSONs (station ID in file name)")
    ap.add_argument("--out", required=True, type=Path, help="output root directory")
    ap.add_argument("--pattern", default="*.tif", help="raster glob within directories")
    ap.add_argument("--extent-pattern", default="*.geojson", help="extent glob")
    ap.add_argument("--recursive", action="store_true", help="search directories recursively")
    ap.add_argument("--overwrite", action="store_true", help="replace existing outputs")
    ap.add_argument("--dry-run", action="store_true", help="report planned outputs only")
    ap.add_argument("--workers", type=int, default=1, help="parallel processes")
    ap.add_argument("--centers-only", action="store_true",
                    help="keep only pixels whose centre is inside the extent "
                         "(default keeps every pixel the extent touches)")
    ap.add_argument("--keep-bbox", action="store_true",
                    help="keep the full bounding-box rectangle; do not mask "
                         "pixels outside the polygon")
    ap.add_argument("--station-ini", type=Path,
                    help="directory of station .ini files used to build square "
                         "extents for stations without a usable GeoJSON")
    ap.add_argument("--fallback-halfwidth-m", type=float, default=500.0,
                    help="half side length (m) of fallback square extents")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s")

    extents, problems = load_extents(args.extents, args.extent_pattern)
    for p in problems:
        log.warning("extent skipped - %s", p)
    if args.station_ini:
        for st, ext in extents_from_ini(args.station_ini, args.fallback_halfwidth_m).items():
            if st not in extents:
                extents[st] = ext
                log.info("%s: using fallback extent from %s", st, ext.source)
    if not extents:
        log.error("no usable station extents found in %s", args.extents)
        return 2
    log.info("extents: %s", ", ".join(f"{k} <- {v.source}" for k, v in sorted(extents.items())))

    files = find_rasters(args.rasters, args.pattern, args.recursive, exclude=args.out)
    if not files:
        log.error("no rasters found")
        return 2
    log.info("%d raster(s) to process", len(files))

    rows = split_many(files, extents, args.out, workers=args.workers,
                      overwrite=args.overwrite, dry_run=args.dry_run,
                      all_touched=not args.centers_only, keep_bbox=args.keep_bbox)

    manifest = args.out / "split_manifest.csv"
    if not args.dry_run:
        write_manifest(rows, manifest)

    counts = Counter(r["status"] for r in rows)
    log.info("done: %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    missing = sorted({r["station"] for r in rows if r["status"] == "no_extent"})
    if missing:
        log.warning("no extent for: %s (add a GeoJSON or use --station-ini)",
                    ", ".join(missing))
    unparsed = [r["source"] for r in rows if r["status"] == "unparsed_name"]
    if unparsed:
        log.warning("%d file name(s) not recognised as OpenET exports, e.g. %s",
                    len(unparsed), Path(unparsed[0]).name)
    if not args.dry_run:
        log.info("manifest: %s", manifest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
