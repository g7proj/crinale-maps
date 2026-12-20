#!/usr/bin/env python3
"""Upgrade one published regional terrain archive while preserving its standard tiles."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import write

from build_terrain import HD_ZOOM, MAX_TERRAIN_PAYLOAD_BYTES, native_hd_tiles
from generate_catalog import DEFAULT_REGIONS_FILE, compute_sha256, terrain_max_zoom
from tinitaly_hd import ATTRIBUTION, SOURCE_DOI, TinitalyTerrain

MAX_ARCHIVE_BYTES = 250 * 1024 * 1024
STANDARD_MAX_ZOOM = 12


def verify_published_archive(archive: Path, entry: dict) -> None:
    """Verify the existing release asset before reusing its standard terrain tiles."""
    size = archive.stat().st_size
    if not 1 <= size <= MAX_ARCHIVE_BYTES or size != entry.get("terrainSizeBytes"):
        raise ValueError(f"Unexpected published terrain size: {archive.name}")
    if compute_sha256(archive) != entry.get("terrainSha256"):
        raise ValueError(f"Published terrain checksum mismatch: {archive.name}")
    if terrain_max_zoom(archive) not in (STANDARD_MAX_ZOOM, HD_ZOOM):
        raise ValueError(f"Unsupported published terrain zoom range: {archive.name}")


def upgrade_archive(archive: Path, output: Path, bounds: tuple[float, ...], source: TinitalyTerrain) -> int:
    """Copy the published z8–12 tile payloads and generate native z13 tiles in one archive."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".pmtiles.tmp")
    count = 0
    payload_bytes = 0
    try:
        with archive.open("rb") as handle, write(temporary) as writer:
            mapped = MmapSource(handle)
            reader = Reader(mapped)
            header = reader.header()
            metadata = reader.metadata()
            if header["tile_type"] != TileType.PNG or header["tile_compression"] != Compression.NONE:
                raise ValueError("Expected uncompressed Terrarium PNG tiles")
            if header["min_zoom"] != 8 or header["max_zoom"] not in (STANDARD_MAX_ZOOM, HD_ZOOM):
                raise ValueError("Expected complete regional standard terrain zoom levels")

            standard_zooms = set()
            for (zoom, x, y), png in all_tiles(mapped):
                if zoom <= STANDARD_MAX_ZOOM:
                    payload_bytes += len(png)
                    standard_zooms.add(zoom)
                    writer.write_tile(zxy_to_tileid(zoom, x, y), png)
            if standard_zooms != set(range(8, STANDARD_MAX_ZOOM + 1)):
                raise ValueError("Missing standard terrain zoom levels")

            native_tiles = []
            for x, y, png in native_hd_tiles(bounds, source):
                payload_bytes += len(png)
                if payload_bytes > MAX_TERRAIN_PAYLOAD_BYTES:
                    raise ValueError("Regional terrain payload exceeds the supported archive size")
                native_tiles.append((zxy_to_tileid(HD_ZOOM, x, y), png))
            if not native_tiles:
                raise ValueError("No complete native HD terrain tiles were found")
            for tile_id, png in sorted(native_tiles, key=lambda tile: tile[0]):
                writer.write_tile(tile_id, png)
            count = len(native_tiles)
            metadata.update({
                "maxzoom": str(HD_ZOOM),
                "attribution": "SRTM / Mapzen Terrain Tiles; " + ATTRIBUTION,
                "native_hd_source": SOURCE_DOI,
                "native_hd_tiles": str(count),
                "native_hd_source_sha256": json.dumps(source.fingerprints, sort_keys=True),
            })
            writer.finalize(header, metadata)
        if temporary.stat().st_size > MAX_ARCHIVE_BYTES or terrain_max_zoom(temporary) != HD_ZOOM:
            raise ValueError("Invalid upgraded terrain archive")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--source-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    regions = json.loads(DEFAULT_REGIONS_FILE.read_text(encoding="utf-8"))
    region = next((region for region in regions if region["id"] == args.region and region.get("nativeTerrainHd")), None)
    if region is None:
        parser.error("Expected a configured native HD region")
    catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
    entry = next((entry for entry in catalog if entry["id"] == args.region), None)
    if entry is None:
        parser.error("The published catalog does not contain this region")
    verify_published_archive(args.archive, entry)
    bounds = tuple(region["bounds"])
    west, south, east, north = bounds
    padded = (west - 0.06, south - 0.06, east + 0.06, north + 0.06)
    with TinitalyTerrain(args.source_cache, padded) as source:
        count = upgrade_archive(args.archive, args.output, bounds, source)
    print(f"Upgraded {args.region}: {count} native tiles, {args.output.stat().st_size} bytes, z8–13")


if __name__ == "__main__":
    main()
