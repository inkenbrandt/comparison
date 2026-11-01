#!/usr/bin/env python
"""Clip multi-site OpenET daily GeoTIFFs to each site's buffered extent (incremental).

Script version of ``clip_tiffs_by_site_incremental.ipynb`` (local/Windows version).

For one region folder of ``OpenET_Daily_Tiffs`` (default ``US-UTJ_US-CdM``) this:

* recursively finds source TIFFs and matches site IDs such as ``US-UTJ`` and ``US-CdM``
  in their filenames;
* selects the highest ``_vN_`` GeoJSON for each site from ``shapefiles/raster_clip_extents``
  and uses only ``feature_type = "buffered_extent"`` polygons (the 400 m buffers must
  already exist in the GeoJSONs);
* checks for a valid existing clip per site/model *before* opening the source, so reruns
  only process missing clips; existing clips are never overwritten unless ``--overwrite``;
* reprojects the polygons from EPSG:4326 to the raster CRS, crops and masks, preserves
  raster metadata, verifies the written data, and moves each verified clip to
  ``OUTPUT_DIR/<site>/<model>/<site>_<rest-of-name>_buffer400m_clip.tif``;
* appends to ``clipping.log`` and writes ``clipping_summary_<REGION>.json``;
* skips clips listed in ``removed_duplicate_clips.txt`` (removed as duplicates by the
  notebook's Step 9), so they are not re-created.

Examples (from a terminal with rasterio installed)::

    python clip_tiffs_by_site_incremental.py
    python clip_tiffs_by_site_incremental.py --region US-UTD_US-UTG_US-UTM_US-UTW
    python clip_tiffs_by_site_incremental.py --overwrite
    python clip_tiffs_by_site_incremental.py --organize   # also tidy legacy flat clips

Exit status is 0 when every raster/site combination succeeded or was skipped as
expected, and 1 when anything needs attention (failed, invalid existing clip, ...).
Failed clips are retried automatically on the next run.
"""
from __future__ import annotations

import argparse
import errno
import filecmp
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import rasterio
from rasterio.mask import mask
from rasterio.warp import transform_geom
from rasterio.windows import Window

DEFAULT_MAIN_DIR = Path(r"C:\Users\Hutto\Documents\flux\OpenET_Daily_Tiffs")
DEFAULT_REGION = "US-UTJ_US-CdM"
DEFAULT_SCRATCH_DIR = Path(tempfile.gettempdir()) / "openet_clip_tmp"

SITE = re.compile(r"US-[A-Za-z0-9]+")
CLIP_SUFFIX = "_buffer400m_clip"  # Appended to every output filename.
BUFFER_M = "400"                  # Expected clip_buffer_m tag on outputs.
CLIPPED_NAME = re.compile(r"^(US-[A-Za-z0-9]+)_([^_]+)_.+_buffer400m_clip$", re.IGNORECASE)

SUCCESSFUL = {"created", "overwritten", "skipped_existing", "organized_existing", "skipped_existing_protected",
              "skipped_removed_duplicate"}
REMOVED_DUPLICATES_NAME = "removed_duplicate_clips.txt"  # Written by the notebook's Step 9 (duplicate cleanup).
# Statuses that are expected and need no action (e.g., a site with no GeoJSON on purpose).
INFORMATIONAL = {"skipped_no_geojson"}

logger = logging.getLogger("clip_tiffs_by_site")


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def is_source_raster(path: Path) -> bool:
    """True for a GeoTIFF that should be clipped (not a clip output or a leftover temp file)."""
    return (
        path.suffix.lower() in {".tif", ".tiff"}
        and not path.stem.lower().endswith(CLIP_SUFFIX)
        and not path.name.startswith(".clip_")
        and path.is_file()
    )


def setup_logging(log_path: Path) -> None:
    """Log to the console and append to ``log_path``."""
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter("%(levelname)s: %(message)s")
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    logger.addHandler(file_handler)


def close_logging() -> None:
    """Release the log file handle (Windows keeps it locked otherwise)."""
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()


# --------------------------------------------------------------------------------------
# GeoJSON polygons
# --------------------------------------------------------------------------------------
def load_buffered_polygons(geojson_dir: Path) -> dict:
    """Return {site: (geojson_path, [buffered geometries])}.

    The highest ``_vN_`` filename version wins for each site. If two GeoJSONs share the
    top version for a site, that site is skipped.
    """
    candidates = {}
    for path in sorted(geojson_dir.rglob("*.geojson")):
        match = re.search(r"_v(\d+)_", path.stem)
        rank = int(match.group(1)) if match else 1
        for site in set(SITE.findall(path.stem)):
            candidates.setdefault(site, []).append((rank, path))

    polygons = {}
    for site, choices in candidates.items():
        highest_version = max(version for version, _ in choices)
        newest = [path for version, path in choices if version == highest_version]
        if len(newest) != 1:
            logger.warning("Skipping %s: ambiguous GeoJSONs: %s", site, newest)
            continue

        path = newest[0]
        data = json.loads(path.read_text(encoding="utf-8"))
        features = data.get("features", []) if data["type"] == "FeatureCollection" else [data]
        buffered = [
            feature for feature in features
            if feature.get("properties", {}).get("feature_type") == "buffered_extent"
        ]
        if not buffered:
            logger.warning("Skipping %s: no buffered_extent feature in %s", site, path.name)
            continue
        polygons[site] = (path, [feature["geometry"] for feature in buffered])

    return polygons


# --------------------------------------------------------------------------------------
# Clipping
# --------------------------------------------------------------------------------------
def existing_clip_is_valid(path: Path, site: str, geojson_name: str) -> tuple[bool, str]:
    """Check that a prior output is readable and has expected clip metadata."""
    try:
        with rasterio.open(path) as src:
            if src.crs is None or src.count < 1 or src.width < 1 or src.height < 1:
                return False, "missing CRS, bands, or positive raster dimensions"
            tags = src.tags()
            if tags.get("clip_site") != site:
                return False, "clip_site tag does not match"
            if tags.get("clip_geojson") != geojson_name:
                return False, "clip_geojson tag does not match selected GeoJSON"
            if tags.get("clip_buffer_m") != BUFFER_M:
                return False, "clip_buffer_m tag does not match"
            # Read enough data to catch unreadable/truncated raster tiles.
            src.read(1, window=Window(0, 0, min(32, src.width), min(32, src.height)))
        return True, "valid"
    except Exception as exc:
        return False, str(exc)


def expected_clip_location(source: Path, site: str, output_dir: Path) -> tuple[str | None, Path | None]:
    """Return (model, OUTPUT_DIR/site/model/<site>_<suffix>_buffer400m_clip.tif)."""
    site_matches = list(SITE.finditer(source.stem))
    if not site_matches:
        return None, None
    suffix = source.stem[site_matches[-1].end():].lstrip("_")
    model = suffix.split("_", 1)[0].lower()
    if not suffix or not re.fullmatch(r"[a-z][a-z0-9-]*", model):
        return None, None
    filename = f"{site}_{suffix}{CLIP_SUFFIX}.tif"
    return model, output_dir / site / model / filename


def promote_file(temporary: Path, destination: Path, attempts: int = 6, delay_s: float = 0.5) -> None:
    """Move a verified temporary file to its final name.

    os.replace is atomic when both paths are on the same drive. On Windows, Google Drive for
    desktop or antivirus software can briefly hold a file open, which raises PermissionError,
    so retry with a short back-off before giving up.
    """
    for attempt in range(1, attempts + 1):
        try:
            os.replace(temporary, destination)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay_s * attempt)
        except OSError as exc:
            # Scratch folder on a different drive than the output (WinError 17 / EXDEV).
            if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                shutil.copy2(temporary, destination)
                temporary.unlink(missing_ok=True)
                return
            raise


def load_removed_duplicates(path: Path) -> set[str]:
    """Relative paths (site/model/file.tif) removed as duplicates by the notebook's Step 9."""
    if not path.is_file():
        return set()
    return {
        line.strip().replace("\\", "/")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def clip_tiffs_by_site(
    tiff_dir: Path,
    output_dir: Path,
    polygons: dict,
    skip_existing: bool = True,
    overwrite_existing: bool = False,
    scratch_dir: Path | None = None,
    removed_duplicates: set[str] | None = None,
) -> list[dict]:
    """Clip every source raster under ``tiff_dir`` for each site named in its filename."""
    records = []
    tiff_dir = tiff_dir.resolve()
    output_dir = output_dir.resolve()
    # Clips are recognised by filename, so TIFF_DIR may sit inside OUTPUT_DIR (the usual
    # layout). If OUTPUT_DIR is instead nested inside TIFF_DIR, also skip everything under it.
    output_inside_sources = tiff_dir in output_dir.parents

    for path in sorted(tiff_dir.rglob("*")):
        if not is_source_raster(path):
            continue
        if output_inside_sources and output_dir in path.resolve().parents:
            continue

        sites = sorted(set(SITE.findall(path.stem)))
        pending = []

        # Fast preflight: all per-site checks happen before opening the source.
        for site in sites:
            record = {"source": path.name, "site": site}
            if site not in polygons:
                record["status"] = "skipped_no_geojson"
                records.append(record)
                logger.info("%s: no GeoJSON for %s", path.name, site)
                continue

            geojson, geometries = polygons[site]
            record["geojson"] = geojson.name
            model, destination = expected_clip_location(path, site, output_dir)
            if destination is None:
                record["status"] = "skipped_unrecognized_model"
                records.append(record)
                logger.warning("Cannot parse model from %s", path.name)
                continue

            record["model"] = model
            record["output"] = destination.name
            record["organized_output"] = destination.relative_to(output_dir).as_posix()
            legacy_path = output_dir / destination.name

            if removed_duplicates and record["organized_output"] in removed_duplicates and not destination.is_file():
                record["status"] = "skipped_removed_duplicate"
                records.append(record)
                logger.info("Skipping %s: removed earlier as a duplicate", record["organized_output"])
                continue

            if destination.is_file():
                valid, reason = existing_clip_is_valid(destination, site, geojson.name)
                if not overwrite_existing:
                    if valid:
                        record["status"] = "skipped_existing" if skip_existing else "skipped_existing_protected"
                        logger.info("Skipping existing clip: %s", record["organized_output"])
                    else:
                        record.update(status="skipped_invalid_existing", error=reason)
                        logger.warning(
                            "Existing clip appears invalid (%s): %s; use --overwrite to regenerate",
                            reason, destination,
                        )
                    records.append(record)
                    continue
                logger.info("Regenerating %s (existing valid=%s)", destination, valid)

            elif legacy_path.is_file():
                # Older notebook versions saved files flat under OUTPUT_DIR.
                valid, reason = existing_clip_is_valid(legacy_path, site, geojson.name)
                if valid and not overwrite_existing:
                    try:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(legacy_path), str(destination))
                        record["status"] = "organized_existing"
                        records.append(record)
                        logger.info("Moved prior clip into %s", record["organized_output"])
                    except Exception as exc:
                        record.update(status="failed_to_organize_existing", error=str(exc))
                        records.append(record)
                        logger.exception("Could not organize %s", legacy_path)
                    continue
                if not valid and not overwrite_existing:
                    record.update(status="skipped_invalid_existing", error=f"Legacy clip: {reason}")
                    records.append(record)
                    logger.warning(
                        "Invalid existing flat clip: %s (%s); use --overwrite to regenerate",
                        legacy_path, reason,
                    )
                    continue

            pending.append((site, geojson, geometries, destination, record))

        if not pending:
            # Every site already has a valid clip: no need to open the source raster.
            continue

        try:
            with rasterio.open(path) as src:
                if src.crs is None:
                    raise ValueError("Missing source raster CRS")

                for site, geojson, geometries, destination, record in pending:
                    temporary = None
                    try:
                        shapes = [transform_geom("EPSG:4326", src.crs, g) for g in geometries]
                        image, affine = mask(src, shapes, crop=True, filled=False, all_touched=False)
                        nodata = src.nodata
                        if nodata is None:
                            image = image.astype("float64")
                            nodata = np.nan

                        profile = src.profile.copy()
                        profile.update(
                            height=image.shape[1],
                            width=image.shape[2],
                            transform=affine,
                            nodata=nodata,
                            dtype=image.dtype.name,
                            compress="deflate",
                            tiled=False,
                        )
                        profile.pop("blockxsize", None)
                        profile.pop("blockysize", None)

                        destination.parent.mkdir(parents=True, exist_ok=True)
                        temp_parent = scratch_dir if scratch_dir is not None else destination.parent
                        with NamedTemporaryFile(
                            dir=temp_parent, prefix=".clip_", suffix=".tif", delete=False
                        ) as temporary_file:
                            temporary = Path(temporary_file.name)

                        with rasterio.open(temporary, "w", **profile) as dst:
                            dst.write(image.filled(nodata))
                            dst.update_tags(**src.tags())
                            dst.update_tags(clip_site=site, clip_geojson=geojson.name, clip_buffer_m=BUFFER_M)
                            for band in range(1, src.count + 1):
                                dst.update_tags(band, **src.tags(band))
                                if src.descriptions[band - 1]:
                                    dst.set_band_description(band, src.descriptions[band - 1])
                            dst.scales = src.scales
                            dst.offsets = src.offsets
                            dst.units = src.units

                        with rasterio.open(temporary) as check:
                            assert check.crs == src.crs and check.transform == affine
                            actual = check.read(masked=True)
                            assert actual.shape == image.shape
                            assert np.array_equal(np.ma.getmaskarray(actual), np.ma.getmaskarray(image))
                            assert np.array_equal(actual.compressed(), image.compressed(), equal_nan=True)

                        # Safely promote the verified file to its final name.
                        was_existing = destination.exists()
                        if was_existing and not overwrite_existing:
                            raise FileExistsError(f"Refusing to overwrite: {destination}")
                        promote_file(temporary, destination)
                        temporary = None

                        valid_pixels = int(image[0].count())
                        record.update(
                            status="overwritten" if was_existing else "created",
                            width=image.shape[2],
                            height=image.shape[1],
                            valid_pixels=valid_pixels,
                        )
                        logger.info(
                            "%s: %s (%d valid pixels)", record["status"], record["organized_output"], valid_pixels
                        )
                    except ValueError as exc:
                        record.update(status="skipped_or_failed", error=str(exc))
                        logger.warning("%s / %s: %s", path.name, site, exc)
                    except Exception as exc:
                        record.update(status="failed", error=repr(exc))
                        logger.exception("%s / %s failed", path.name, site)
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)
                        records.append(record)
        except Exception as exc:
            for _site, _geojson, _geometries, _destination, record in pending:
                if record not in records:
                    record.update(status="failed", error=f"Source read failed: {exc}")
                    records.append(record)
            logger.exception("Failed to read %s", path)

    return records


# --------------------------------------------------------------------------------------
# Optional: organize legacy clips
# --------------------------------------------------------------------------------------
def organize_existing_clips(output_dir: Path, summary_path: Path | None = None) -> list[dict]:
    """Move clips found anywhere under ``output_dir`` into ``output_dir/<site>/<model>/``.

    Already-organized files are left in place; identical duplicates are removed; conflicting
    files are preserved and reported. If ``summary_path`` exists, its records are updated with
    organized paths.
    """
    organization_records = []
    for raster_path in sorted(output_dir.rglob("*")):
        if not raster_path.is_file() or raster_path.suffix.lower() not in {".tif", ".tiff"}:
            continue
        match = CLIPPED_NAME.fullmatch(raster_path.stem)
        if not match:
            continue  # Source rasters and other TIFFs.

        station, model = match.groups()
        target_path = output_dir / station / model / raster_path.name
        relative_target = target_path.relative_to(output_dir).as_posix()

        if raster_path.resolve() == target_path.resolve():
            status = "already_organized"
        elif target_path.exists():
            if filecmp.cmp(raster_path, target_path, shallow=False):
                raster_path.unlink()  # Same file was recreated by re-running clipping.
                status = "removed_duplicate"
            else:
                status = "conflict_skipped"  # Never overwrite a different existing file.
                logger.warning("Conflicting output left in place: %s -> %s", raster_path, target_path)
        else:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(raster_path), str(target_path))
            status = "moved"
            logger.info("Organized: %s", relative_target)

        organization_records.append({
            "station": station,
            "model": model,
            "filename": raster_path.name,
            "destination": relative_target,
            "status": status,
        })

    if summary_path is not None and summary_path.is_file():
        summary_records = json.loads(summary_path.read_text(encoding="utf-8"))
        skip = {"skipped_no_geojson", "failed", "skipped_or_failed", "skipped_invalid_existing"}
        for record in summary_records:
            if not record.get("output") or record.get("status") in skip:
                continue
            match = CLIPPED_NAME.fullmatch(Path(record["output"]).stem)
            if not match:
                continue
            station, model = match.groups()
            organized_path = output_dir / station / model / record["output"]
            if organized_path.is_file():
                record["organized_output"] = organized_path.relative_to(output_dir).as_posix()
        summary_path.write_text(json.dumps(summary_records, indent=2) + "\n", encoding="utf-8")

    return organization_records


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clip multi-site OpenET GeoTIFFs to each site's 400 m buffered extent.",
    )
    parser.add_argument("--main-dir", type=Path, default=DEFAULT_MAIN_DIR,
                        help="OpenET_Daily_Tiffs folder (default: %(default)s).")
    parser.add_argument("--region", default=DEFAULT_REGION,
                        help="Region folder under --main-dir holding the source rasters (default: %(default)s).")
    parser.add_argument("--tiff-dir", type=Path, default=None,
                        help="Source folder (default: MAIN_DIR/REGION).")
    parser.add_argument("--geojson-dir", type=Path, default=None,
                        help="Buffered extents (default: MAIN_DIR/shapefiles/raster_clip_extents).")
    parser.add_argument("--output-dir", type=Path, default=None,
                        help="Clips go to OUTPUT_DIR/<site>/<model>/ (default: MAIN_DIR).")
    parser.add_argument("--overwrite", action="store_true",
                        help="Regenerate existing clips, including invalid ones.")
    parser.add_argument("--scratch-dir", type=Path, default=DEFAULT_SCRATCH_DIR,
                        help="Where clips are written and verified before being moved into place "
                             "(default: %(default)s).")
    parser.add_argument("--no-scratch", action="store_true",
                        help="Write temporary files next to the outputs instead of in --scratch-dir.")
    parser.add_argument("--organize", action="store_true",
                        help="After clipping, move legacy clips anywhere under OUTPUT_DIR into "
                             "<site>/<model>/ (searches all of OUTPUT_DIR; slower).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    main_dir = args.main_dir
    tiff_dir = args.tiff_dir or main_dir / args.region
    geojson_dir = args.geojson_dir or main_dir / "shapefiles" / "raster_clip_extents"
    output_dir = args.output_dir or main_dir
    scratch_dir = None if args.no_scratch else args.scratch_dir
    summary_path = output_dir / f"clipping_summary_{args.region}.json"
    log_path = output_dir / "clipping.log"

    for label, directory in [("TIFF_DIR", tiff_dir), ("GEOJSON_DIR", geojson_dir)]:
        if not directory.is_dir():
            print(f"ERROR: {label} does not exist: {directory}", file=sys.stderr)
            return 2
    output_dir.mkdir(parents=True, exist_ok=True)
    if scratch_dir is not None:
        scratch_dir.mkdir(parents=True, exist_ok=True)

    setup_logging(log_path)
    try:
        source_counts = Counter(
            p.parent.relative_to(tiff_dir).as_posix() for p in tiff_dir.rglob("*") if is_source_raster(p)
        )
        print(f"TIFFs:      {tiff_dir}")
        print(f"GeoJSONs:   {geojson_dir}")
        print(f"Output:     {output_dir}")
        print(f"Scratch:    {scratch_dir if scratch_dir is not None else '(next to outputs)'}")
        print(f"Overwrite:  {args.overwrite}")
        print(f"Source rasters under {tiff_dir.name}:")
        for folder, count in sorted(source_counts.items()):
            print(f"  {folder}: {count}")
        if not source_counts:
            print("  (none found; check --region / --tiff-dir)")

        polygons = load_buffered_polygons(geojson_dir)
        print(f"Buffered polygons for {len(polygons)} sites: {', '.join(sorted(polygons)) or '(none)'}")
        missing = [site for site in sorted(set(SITE.findall(tiff_dir.name))) if site not in polygons]
        if missing:
            logger.warning("No buffered GeoJSON for %s; those clips will be skipped.", ", ".join(missing))

        logger.info("=== %s: clipping %s -> %s", datetime.now().isoformat(timespec="seconds"), tiff_dir, output_dir)
        records = clip_tiffs_by_site(
            tiff_dir,
            output_dir,
            polygons,
            skip_existing=True,
            overwrite_existing=args.overwrite,
            scratch_dir=scratch_dir,
            removed_duplicates=load_removed_duplicates(output_dir / REMOVED_DUPLICATES_NAME),
        )
        summary_path.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
        logger.info("Saved summary to %s", summary_path)

        if args.organize:
            organization_records = organize_existing_clips(output_dir, summary_path)
            print("\nOrganization results:")
            for status, count in sorted(Counter(r["status"] for r in organization_records).items()):
                print(f"  {status}: {count}")

        print(f"\nChecked {len(records)} raster/site combinations:")
        for status, count in sorted(Counter(r.get("status", "unknown") for r in records).items()):
            print(f"  {status}: {count}")

        problems = [r for r in records if r.get("status") not in SUCCESSFUL | INFORMATIONAL]
        if problems:
            print(f"\nNeeds attention ({len(problems)} total; first 20):")
            for record in problems[:20]:
                print(f"  {record}")
            print("Failed clips are retried on the next run; invalid existing clips need --overwrite.")

        print(f"\nLog:     {log_path}")
        print(f"Summary: {summary_path}")
        return 1 if problems else 0
    finally:
        close_logging()


if __name__ == "__main__":
    sys.exit(main())
