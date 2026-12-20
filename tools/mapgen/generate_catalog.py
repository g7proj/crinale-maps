#!/usr/bin/env python3
"""Generates Crinale's catalog.json manifest from built .pmtiles/.mbtiles files."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

DEFAULT_REGIONS_FILE = Path(__file__).resolve().parent / "regions.json"
GRAPH_SCHEMA_VERSION = 1
TERRAIN_SCHEMA_VERSION = 1


def terrain_max_zoom(file_path: Path) -> int:
    """Read the actual maximum terrain zoom from the PMTiles v3 header."""
    with file_path.open("rb") as handle:
        header = handle.read(127)
    if len(header) != 127 or header[:8] != b"PMTiles\x03" or header[99] != 2:
        raise ValueError(f"Invalid Terrarium PMTiles header: {file_path}")
    if not 0 <= header[100] <= header[101] <= 22:
        raise ValueError(f"Invalid terrain zoom range: {file_path}")
    return header[101]


def _load_regions(regions_file: Path) -> list[dict[str, Any]]:
    raw = json.loads(regions_file.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON list in {regions_file}")
    return raw


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_base_map_file(dist_dir: Path, region_id: str, expected_format: str) -> Path | None:
    preferred_ext = ".mbtiles" if expected_format.upper() == "MBTILES" else ".pmtiles"
    fallback_ext = ".pmtiles" if preferred_ext == ".mbtiles" else ".mbtiles"
    for ext in (preferred_ext, fallback_ext):
        candidate = dist_dir / f"{region_id}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _terrain_fields(terrain_file: Path, base_url: str) -> dict[str, Any]:
    return {
        "terrainUrl": f"{base_url}/{terrain_file.name}",
        "terrainSha256": compute_sha256(terrain_file),
        "terrainSizeBytes": terrain_file.stat().st_size,
        "terrainSchemaVersion": TERRAIN_SCHEMA_VERSION,
        "terrainMaxZoom": terrain_max_zoom(terrain_file),
    }


def _build_entry_from_dist(
    dist_dir: Path,
    base_url: str,
    meta: dict[str, Any],
    file_path: Path,
) -> dict[str, Any]:
    region_id = meta["id"]
    entry: dict[str, Any] = {
        "id": region_id,
        "displayName": meta["displayName"],
        "macroArea": meta["macroArea"],
        "area": meta["area"],
        "format": meta["format"],
        "downloadUrl": f"{base_url}/{file_path.name}",
        "sha256Checksum": compute_sha256(file_path),
        "estimatedSizeBytes": file_path.stat().st_size,
        "bounds": [float(v) for v in meta["bounds"]],
        "centerLat": float(meta["centerLat"]),
        "centerLon": float(meta["centerLon"]),
    }
    places_file = dist_dir / f"{region_id}-places.json"
    if places_file.is_file():
        entry["placesUrl"] = f"{base_url}/{places_file.name}"
    graph_file = dist_dir / f"{region_id}-graph.sqlite"
    if graph_file.is_file():
        entry["graphUrl"] = f"{base_url}/{graph_file.name}"
        entry["graphSha256"] = compute_sha256(graph_file)
        entry["graphSizeBytes"] = graph_file.stat().st_size
        entry["graphSchemaVersion"] = GRAPH_SCHEMA_VERSION
    terrain_file = dist_dir / f"{region_id}-terrain.pmtiles"
    if terrain_file.is_file():
        entry.update(_terrain_fields(terrain_file, base_url))
    return entry


def _refresh_existing_entry(existing: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    refreshed = dict(existing)
    refreshed["id"] = meta["id"]
    refreshed["displayName"] = meta["displayName"]
    refreshed["macroArea"] = meta["macroArea"]
    refreshed["area"] = meta["area"]
    refreshed["bounds"] = [float(v) for v in meta["bounds"]]
    refreshed["centerLat"] = float(meta["centerLat"])
    refreshed["centerLon"] = float(meta["centerLon"])
    return refreshed


def _load_existing_catalog(existing_catalog: Path | None) -> dict[str, dict[str, Any]]:
    if existing_catalog is None or not existing_catalog.is_file():
        return {}
    raw = json.loads(existing_catalog.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            result[item["id"]] = item
    return result


def build_catalog(
    dist_dir: Path,
    base_download_url: str,
    regions_file: Path = DEFAULT_REGIONS_FILE,
    existing_catalog: Path | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered catalog, merging standalone terrain into published entries."""
    regions = _load_regions(regions_file)
    existing_by_id = _load_existing_catalog(existing_catalog)
    base_url = base_download_url.rstrip("/")

    region_ids = {meta["id"] for meta in regions}
    for terrain_file in dist_dir.glob("*-terrain.pmtiles"):
        region_id = terrain_file.name.removesuffix("-terrain.pmtiles")
        if region_id not in region_ids and _find_base_map_file(dist_dir, region_id, "PMTILES") is None:
            raise ValueError(f"Unknown terrain-only region: {region_id}")

    entries: list[dict[str, Any]] = []
    for meta in regions:
        region_id = meta["id"]
        file_path = _find_base_map_file(dist_dir, region_id, meta.get("format", "PMTILES"))
        terrain_file = dist_dir / f"{region_id}-terrain.pmtiles"
        if file_path is not None:
            entries.append(_build_entry_from_dist(dist_dir, base_url, meta, file_path))
        elif terrain_file.is_file():
            if region_id not in existing_by_id:
                raise ValueError(f"Terrain-only update requires an existing catalog entry: {region_id}")
            entry = dict(existing_by_id[region_id])
            entry.update(_terrain_fields(terrain_file, base_url))
            entries.append(entry)
        elif region_id in existing_by_id:
            entries.append(_refresh_existing_entry(existing_by_id[region_id], meta))
    return entries


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build Crinale offline map catalog.json")
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--base-url", type=str, required=True)
    parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    parser.add_argument("--existing-catalog", type=Path, default=None)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    catalog = build_catalog(
        dist_dir=args.dist_dir,
        base_download_url=args.base_url,
        regions_file=args.regions_file,
        existing_catalog=args.existing_catalog,
    )
    args.output.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(catalog)} region(s) to {args.output}")
