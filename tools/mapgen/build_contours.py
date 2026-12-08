#!/usr/bin/env python3
"""Generates normalized 25m/100m-index contour GeoJSON from cached SRTM HGT tiles via gdal_contour."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_trail_graph import HgtDem  # noqa: E402

DEFAULT_INTERVAL_M = 25
DEFAULT_INDEX_INTERVAL_M = 100
STEP_DEG = 1.0 / 3600.0 * 3.0  # ~90 m (SRTM3) grid spacing for clean, artifact-free contours


def write_ascii_dem(
    bounds: tuple[float, float, float, float],
    dem: HgtDem,
    asc_path: Path,
    step_deg: float = STEP_DEG,
) -> None:
    """Samples [dem] over [bounds] into an Esri ASCII Grid (.asc) readable by gdal_contour."""
    min_lon, min_lat, max_lon, max_lat = bounds
    ncols = max(2, int(math.ceil((max_lon - min_lon) / step_deg)) + 1)
    nrows = max(2, int(math.ceil((max_lat - min_lat) / step_deg)) + 1)

    lons = min_lon + np.arange(ncols, dtype=np.float64) * step_deg
    # Esri ASCII Grid rows run from north (top) to south (bottom).
    lats = min_lat + (nrows - 1 - np.arange(nrows, dtype=np.float64)) * step_deg

    grid = np.zeros((nrows, ncols), dtype=np.float64)
    for r, lat in enumerate(lats):
        lat_f = float(lat)
        for c, lon in enumerate(lons):
            grid[r, c] = dem.elevation(lat_f, float(lon))

    with asc_path.open("w", encoding="utf-8") as out:
        out.write(f"ncols         {ncols}\n")
        out.write(f"nrows         {nrows}\n")
        out.write(f"xllcorner     {min_lon:.8f}\n")
        out.write(f"yllcorner     {min_lat:.8f}\n")
        out.write(f"cellsize      {step_deg:.10f}\n")
        out.write("NODATA_value  -9999\n")
        for r in range(nrows):
            out.write(" ".join(f"{val:.1f}" for val in grid[r]))
            out.write("\n")


def normalize_contours_geojson(
    raw_geojson_path: Path,
    output_path: Path,
    index_interval_m: int = DEFAULT_INDEX_INTERVAL_M,
) -> int:
    """Normalizes `ele` and adds `idx` (1 for index contours, 0 for minor) to gdal_contour output."""
    data = json.loads(raw_geojson_path.read_text(encoding="utf-8"))
    features_out: list[dict] = []

    for feature in data.get("features", []):
        props = feature.get("properties") or {}
        raw_ele = props.get("ele")
        if raw_ele is None:
            continue
        ele = int(round(float(raw_ele)))
        if ele <= 0:
            continue
        is_index = 1 if (ele % index_interval_m == 0) else 0
        features_out.append(
            {
                "type": "Feature",
                "geometry": feature["geometry"],
                "properties": {
                    "ele": ele,
                    "idx": is_index,
                },
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps({"type": "FeatureCollection", "features": features_out}, separators=(",", ":")),
        encoding="utf-8",
    )
    return len(features_out)


def build_contours(
    bounds: tuple[float, float, float, float],
    dem: HgtDem,
    output_path: Path,
    interval_m: int = DEFAULT_INTERVAL_M,
    index_interval_m: int = DEFAULT_INDEX_INTERVAL_M,
    step_deg: float = STEP_DEG,
) -> int:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        asc_path = tmp / "dem.asc"
        raw_geojson = tmp / "raw_contours.geojson"
        write_ascii_dem(bounds, dem, asc_path, step_deg=step_deg)
        subprocess.run(
            [
                "gdal_contour",
                "-a",
                "ele",
                "-i",
                str(interval_m),
                "-f",
                "GeoJSON",
                str(asc_path),
                str(raw_geojson),
            ],
            check=True,
        )
        return normalize_contours_geojson(raw_geojson, output_path, index_interval_m=index_interval_m)


def parse_bounds(raw: str) -> tuple[float, float, float, float]:
    parts = [float(p.strip()) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Expected 4 comma-separated bounds, got: {raw}")
    return parts[0], parts[1], parts[2], parts[3]


def main() -> None:
    parser = argparse.ArgumentParser(description="Build 25m/100m contour GeoJSON from SRTM HGT tiles")
    parser.add_argument("--bounds", required=True, help="min_lon,min_lat,max_lon,max_lat")
    parser.add_argument("--dem-cache", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_M)
    parser.add_argument("--index-interval", type=int, default=DEFAULT_INDEX_INTERVAL_M)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    dem = HgtDem(args.dem_cache)
    count = build_contours(
        bounds=parse_bounds(args.bounds),
        dem=dem,
        output_path=args.output,
        interval_m=args.interval,
        index_interval_m=args.index_interval,
    )
    print(f"Wrote {count} contour features to {args.output}")


if __name__ == "__main__":
    main()
