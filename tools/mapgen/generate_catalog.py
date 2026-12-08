#!/usr/bin/env python3
"""Generates Crinale's catalog.json manifest from built .pmtiles/.mbtiles files."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

GRAPH_SCHEMA_VERSION = 1
TERRAIN_SCHEMA_VERSION = 1

REGION_METADATA = {
    "friuli-venezia-giulia": {
        "displayName": "Friuli-Venezia Giulia",
        "area": "Alpi Carniche, Giulie & Dolomiti Friulane",
        "format": "PMTILES",
        "centerLat": 46.2500,
        "centerLon": 13.1000,
    },
    "dolomiti-bellunesi": {
        "displayName": "Dolomiti & Bellunese",
        "area": "Veneto / Trentino-Alto Adige",
        "format": "PMTILES",
        "centerLat": 46.5230,
        "centerLon": 12.0150,
    },
}


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_catalog(dist_dir: Path, base_download_url: str) -> list[dict]:
    entries = []
    base = base_download_url.rstrip("/")
    for file_path in sorted(dist_dir.iterdir()):
        if not file_path.is_file() or file_path.suffix not in {".pmtiles", ".mbtiles"}:
            continue
        region_id = file_path.stem
        meta = REGION_METADATA.get(region_id)
        if meta is None:
            continue
        entry = {
            "id": region_id,
            "displayName": meta["displayName"],
            "area": meta["area"],
            "format": meta["format"],
            "downloadUrl": f"{base}/{file_path.name}",
            "sha256Checksum": compute_sha256(file_path),
            "estimatedSizeBytes": file_path.stat().st_size,
            "centerLat": meta["centerLat"],
            "centerLon": meta["centerLon"],
        }
        places_file = dist_dir / f"{region_id}-places.json"
        if places_file.is_file():
            entry["placesUrl"] = f"{base}/{places_file.name}"
        graph_file = dist_dir / f"{region_id}-graph.sqlite"
        if graph_file.is_file():
            entry["graphUrl"] = f"{base}/{graph_file.name}"
            entry["graphSha256"] = compute_sha256(graph_file)
            entry["graphSizeBytes"] = graph_file.stat().st_size
            entry["graphSchemaVersion"] = GRAPH_SCHEMA_VERSION
        terrain_file = dist_dir / f"{region_id}-terrain.pmtiles"
        if terrain_file.is_file():
            entry["terrainUrl"] = f"{base}/{terrain_file.name}"
            entry["terrainSha256"] = compute_sha256(terrain_file)
            entry["terrainSizeBytes"] = terrain_file.stat().st_size
            entry["terrainSchemaVersion"] = TERRAIN_SCHEMA_VERSION
        entries.append(entry)
    return entries


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build Crinale offline map catalog.json")
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--base-url", type=str, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    catalog = build_catalog(args.dist_dir, args.base_url)
    args.output.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(catalog)} region(s) to {args.output}")
