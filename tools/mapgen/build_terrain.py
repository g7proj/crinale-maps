#!/usr/bin/env python3
"""Builds a Terrarium-encoded raster-dem MBTiles archive from cached SRTM HGT tiles."""

from __future__ import annotations

import argparse
import io
import json
import math
import sqlite3
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_trail_graph import HgtDem  # noqa: E402

TILE_SIZE = 256
TERRARIUM_OFFSET = 32768.0
TERRARIUM_MAX = 65535.996
DEFAULT_MIN_ZOOM = 8
DEFAULT_MAX_ZOOM = 12
HD_ZOOM = 13
MAX_TERRAIN_PAYLOAD_BYTES = 240 * 1024 * 1024
NATIVE_SOURCES = ("tinitaly", "usgs-3dep", "ign-rge-alti", "ign-tinitaly")


class NativeTerrain(Protocol):
    """Native elevation source capable of producing complete z13 XYZ tiles."""

    fingerprints: dict[str, str]

    def sample(self, x: int, y: int) -> np.ndarray | None: ...


class CombinedNativeTerrain:
    """Select the first complete native tile from the regional source providers."""

    def __init__(self, providers: list[NativeTerrain]):
        self.providers = providers
        self.fingerprints = {
            f"{type(provider).__name__}/{name}": digest
            for provider in providers
            for name, digest in provider.fingerprints.items()
        }

    def sample(self, x: int, y: int) -> np.ndarray | None:
        for provider in self.providers:
            elevations = provider.sample(x, y)
            if elevations is not None:
                return elevations
        return None


@contextmanager
def open_native_terrain(kind: str, cache: Path, bounds: tuple[float, ...]):
    """Open the configured native terrain sources and provide their attribution."""
    from tinitaly_hd import TinitalyTerrain, ATTRIBUTION as IT_ATTR, SOURCE_DOI as IT_URL

    with ExitStack() as stack:
        if kind == "tinitaly":
            source = stack.enter_context(TinitalyTerrain(cache / "tinitaly-1.1", bounds))
            yield source, IT_ATTR, IT_URL
        elif kind == "usgs-3dep":
            from usgs_3dep import Usgs3depTerrain, ATTRIBUTION, SOURCE_DOI

            source = stack.enter_context(Usgs3depTerrain(cache / "usgs-3dep", bounds))
            yield source, ATTRIBUTION, SOURCE_DOI
        elif kind in ("ign-rge-alti", "ign-tinitaly"):
            from ign_rge_alti import IgnRgeAltiTerrain, ATTRIBUTION, SOURCE_DOI

            france = stack.enter_context(IgnRgeAltiTerrain(cache / "ign-rge-alti", bounds))
            if kind == "ign-tinitaly":
                italy = stack.enter_context(TinitalyTerrain(cache / "tinitaly-1.1", bounds))
                yield CombinedNativeTerrain([france, italy]), f"{ATTRIBUTION}; {IT_ATTR}", json.dumps([SOURCE_DOI, IT_URL])
            else:
                yield france, ATTRIBUTION, SOURCE_DOI
        else:
            raise ValueError(f"Unsupported native terrain source: {kind}")


def encode_terrarium_rgb(elevations: np.ndarray) -> np.ndarray:
    """Encodes a 2D elevation array (meters) into uint8 RGB Terrarium format."""
    shifted = np.clip(elevations.astype(np.float64) + TERRARIUM_OFFSET, 0.0, TERRARIUM_MAX)
    r = np.floor(shifted / 256.0).astype(np.uint8)
    g = np.floor(shifted % 256.0).astype(np.uint8)
    b = np.floor((shifted - np.floor(shifted)) * 256.0).astype(np.uint8)
    return np.stack([r, g, b], axis=-1)


def decode_terrarium_rgb(rgb: np.ndarray) -> np.ndarray:
    """Decodes a uint8 RGB Terrarium array back into elevations in meters."""
    r = rgb[..., 0].astype(np.float64)
    g = rgb[..., 1].astype(np.float64)
    b = rgb[..., 2].astype(np.float64)
    return (r * 256.0 + g + b / 256.0) - TERRARIUM_OFFSET


def lon_to_tile_x(lon: float, zoom: int) -> int:
    n = 1 << zoom
    return max(0, min(n - 1, int(math.floor((lon + 180.0) / 360.0 * n))))


def lat_to_tile_y(lat: float, zoom: int) -> int:
    n = 1 << zoom
    lat_rad = math.radians(max(-85.05112878, min(85.05112878, lat)))
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return max(0, min(n - 1, int(math.floor(y))))


def tile_pixel_coords(z: int, x: int, y: int) -> tuple[np.ndarray, np.ndarray]:
    """Returns 1D arrays (latitudes[256], longitudes[256]) for pixel centers of XYZ tile (z, x, y)."""
    n = float(1 << z)
    px = (x + (np.arange(TILE_SIZE, dtype=np.float64) + 0.5) / TILE_SIZE) / n
    py = (y + (np.arange(TILE_SIZE, dtype=np.float64) + 0.5) / TILE_SIZE) / n
    lons = px * 360.0 - 180.0
    lats = np.degrees(np.arctan(np.sinh(np.pi * (1.0 - 2.0 * py))))
    return lats, lons


def sample_tile_elevations(dem: HgtDem, z: int, x: int, y: int) -> np.ndarray:
    """Samples a 256x256 elevation grid (meters) for XYZ tile (z, x, y) using bilinear HGT lookup."""
    lats, lons = tile_pixel_coords(z, x, y)
    grid = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float64)

    # Group pixels by integer HGT tile so each HGT array is fetched once per tile.
    lat_floors = np.floor(lats).astype(int)
    lon_floors = np.floor(lons).astype(int)

    for lf in np.unique(lat_floors):
        row_mask = lat_floors == lf
        row_lats = lats[row_mask]
        for lof in np.unique(lon_floors):
            col_mask = lon_floors == lof
            col_lons = lons[col_mask]
            tile = dem._load(dem.tile_name(int(lf), int(lof)))
            if tile is None:
                continue
            side, samples = tile
            arr = np.asarray(samples, dtype=np.int16).reshape((side, side))

            row_f = (lf + 1.0 - row_lats) * (side - 1)
            col_f = (col_lons - lof) * (side - 1)
            r0 = np.clip(np.floor(row_f).astype(int), 0, side - 2)
            c0 = np.clip(np.floor(col_f).astype(int), 0, side - 2)
            fr = (row_f - r0)[:, None]
            fc = (col_f - c0)[None, :]

            h00 = arr[r0[:, None], c0[None, :]].astype(np.float64)
            h01 = arr[r0[:, None], (c0 + 1)[None, :]].astype(np.float64)
            h10 = arr[(r0 + 1)[:, None], c0[None, :]].astype(np.float64)
            h11 = arr[(r0 + 1)[:, None], (c0 + 1)[None, :]].astype(np.float64)

            void_mask = (
                (h00 == dem.VOID) | (h01 == dem.VOID) | (h10 == dem.VOID) | (h11 == dem.VOID)
            )
            if np.any(void_mask):
                stack = np.stack([h00, h01, h10, h11], axis=0)
                valid = stack != dem.VOID
                counts = np.maximum(1, valid.sum(axis=0))
                fallback = np.where(valid, stack, 0.0).sum(axis=0) / counts
                fallback = np.where(valid.any(axis=0), fallback, 0.0)
                h00 = np.where(h00 == dem.VOID, fallback, h00)
                h01 = np.where(h01 == dem.VOID, fallback, h01)
                h10 = np.where(h10 == dem.VOID, fallback, h10)
                h11 = np.where(h11 == dem.VOID, fallback, h11)

            block = (h00 * (1.0 - fc) + h01 * fc) * (1.0 - fr) + (h10 * (1.0 - fc) + h11 * fc) * fr
            grid[np.ix_(row_mask, col_mask)] = block

    return grid


def render_terrarium_png(elevations: np.ndarray) -> bytes:
    """Encodes elevations into lossless RGB PNG bytes."""
    rgb = encode_terrarium_rgb(elevations)
    img = Image.fromarray(rgb, mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def build_terrain_mbtiles(
    bounds: tuple[float, float, float, float],
    dem: HgtDem,
    output_path: Path,
    region_name: str,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    max_zoom: int = DEFAULT_MAX_ZOOM,
) -> int:
    """Generates a Terrarium raster-dem MBTiles file for [bounds] and returns tile count."""
    min_lon, min_lat, max_lon, max_lat = bounds
    if output_path.exists():
        output_path.unlink()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(output_path))
    tile_count = 0
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
        conn.execute(
            "CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)"
        )
        metadata = [
            ("name", region_name),
            ("format", "png"),
            ("type", "baselayer"),
            ("minzoom", str(min_zoom)),
            ("maxzoom", str(max_zoom)),
            ("bounds", f"{min_lon},{min_lat},{max_lon},{max_lat}"),
            ("encoding", "terrarium"),
        ]
        conn.executemany("INSERT INTO metadata (name, value) VALUES (?, ?)", metadata)

        for z in range(min_zoom, max_zoom + 1):
            x0, x1 = lon_to_tile_x(min_lon, z), lon_to_tile_x(max_lon, z)
            y0, y1 = lat_to_tile_y(max_lat, z), lat_to_tile_y(min_lat, z)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    elev = sample_tile_elevations(dem, z, x, y)
                    png_bytes = render_terrarium_png(elev)
                    tms_y = (1 << z) - 1 - y
                    conn.execute(
                        "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                        (z, x, tms_y, png_bytes),
                    )
                    tile_count += 1

        conn.execute("CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_column, tile_row)")
        conn.commit()
    finally:
        conn.close()

    return tile_count


def parse_bounds(raw: str) -> tuple[float, float, float, float]:
    parts = [float(p.strip()) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Expected 4 comma-separated bounds, got: {raw}")
    return parts[0], parts[1], parts[2], parts[3]


def append_native_hd_tiles(
    bounds: tuple[float, ...], output_path: Path, source: NativeTerrain,
    attribution: str | None = None, source_url: str | None = None,
) -> int:
    """Append only complete native HD tiles to the existing regional terrain archive."""
    conn = sqlite3.connect(output_path)
    count = 0
    try:
        existing_bytes = conn.execute("SELECT COALESCE(SUM(length(tile_data)), 0) FROM tiles").fetchone()[0]
        for x, y, png in native_hd_tiles(bounds, source):
            existing_bytes += len(png)
            if existing_bytes > MAX_TERRAIN_PAYLOAD_BYTES:
                raise ValueError("Regional terrain payload exceeds the supported archive size")
            conn.execute(
                "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
                (HD_ZOOM, x, (1 << HD_ZOOM) - 1 - y, png),
            )
            count += 1
        if count:
            from tinitaly_hd import ATTRIBUTION, SOURCE_DOI

            conn.execute("UPDATE metadata SET value = ? WHERE name = 'maxzoom'", (str(HD_ZOOM),))
            conn.executemany("INSERT INTO metadata (name, value) VALUES (?, ?)", [
                ("attribution", "SRTM / Mapzen Terrain Tiles; " + (attribution or ATTRIBUTION)),
                ("native_hd_source", source_url or SOURCE_DOI),
                ("native_hd_tiles", str(count)),
                ("native_hd_source_sha256", json.dumps(source.fingerprints, sort_keys=True)),
            ])
        conn.commit()
    finally:
        conn.close()
    return count


def native_hd_tiles(bounds: tuple[float, ...], source: NativeTerrain):
    """Yield complete native HD XYZ tiles encoded as Terrarium PNGs."""
    west, south, east, north = bounds
    x0, x1 = lon_to_tile_x(west, HD_ZOOM), lon_to_tile_x(east, HD_ZOOM)
    y0, y1 = lat_to_tile_y(north, HD_ZOOM), lat_to_tile_y(south, HD_ZOOM)
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            elevation = source.sample(x, y)
            if elevation is not None:
                yield x, y, render_terrarium_png(elevation)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Terrarium raster-dem MBTiles from SRTM HGT tiles")
    parser.add_argument("--bounds", required=True, help="min_lon,min_lat,max_lon,max_lat")
    parser.add_argument("--dem-cache", type=Path, required=True)
    parser.add_argument("--region-id", required=True)
    parser.add_argument("--min-zoom", type=int, default=DEFAULT_MIN_ZOOM)
    parser.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    parser.add_argument("--native-hd", action="store_true", help="Append native TINITALY z13 where available")
    parser.add_argument("--native-source", choices=NATIVE_SOURCES, help="Append native z13 using the configured source")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    if args.native_hd and args.native_source:
        parser.error("Select only one native terrain option")
    native_source = args.native_source or ("tinitaly" if args.native_hd else None)
    if native_source and args.max_zoom != DEFAULT_MAX_ZOOM:
        parser.error("Native terrain requires standard terrain through z12")

    dem = HgtDem(args.dem_cache)
    bounds = parse_bounds(args.bounds)
    count = build_terrain_mbtiles(
        bounds=bounds,
        dem=dem,
        output_path=args.output,
        region_name=f"{args.region_id}-terrain",
        min_zoom=args.min_zoom,
        max_zoom=args.max_zoom,
    )
    hd_count = 0
    if native_source:
        west, south, east, north = bounds
        source_bounds = (west - 0.06, south - 0.06, east + 0.06, north + 0.06)
        with open_native_terrain(native_source, args.dem_cache, source_bounds) as (source, attribution, source_url):
            hd_count = append_native_hd_tiles(bounds, args.output, source, attribution, source_url)
        if not hd_count:
            raise ValueError(f"No complete native HD tiles found for {args.region_id}")
    actual_max = HD_ZOOM if hd_count else args.max_zoom
    print(f"Built {args.output} with {count + hd_count} Terrarium PNG tiles (z{args.min_zoom}..z{actual_max}, {hd_count} native HD)")


if __name__ == "__main__":
    main()
