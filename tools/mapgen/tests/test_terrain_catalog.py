"""Tests for updating regional terrain without replacing other map assets."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import generate_catalog as gc  # noqa: E402


def _terrain_bytes(max_zoom: int = 13) -> bytes:
    header = bytearray(127)
    header[:8] = b"PMTiles\x03"
    header[99:102] = bytes((2, 8, max_zoom))
    return bytes(header) + b"terrain data"


def test_terrain_only_catalog_update_preserves_all_other_entry_fields(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    terrain_file = dist / "dolomiti-terrain.pmtiles"
    terrain_file.write_bytes(_terrain_bytes())
    existing_entry = {
        "id": "dolomiti",
        "displayName": "Published Dolomiti title",
        "macroArea": "Published macro area",
        "area": "Published area",
        "format": "PMTILES",
        "downloadUrl": "https://example.com/previous/dolomiti.pmtiles",
        "sha256Checksum": "1" * 64,
        "estimatedSizeBytes": 1234,
        "bounds": [11.25, 46.0, 12.5, 46.76],
        "centerLat": 46.46,
        "centerLon": 11.88,
        "placesUrl": "https://example.com/previous/dolomiti-places.json",
        "graphUrl": "https://example.com/previous/dolomiti-graph.sqlite",
        "graphSha256": "2" * 64,
        "graphSizeBytes": 5678,
        "graphSchemaVersion": 1,
        "terrainUrl": "https://example.com/previous/dolomiti-terrain.pmtiles",
        "terrainSha256": "3" * 64,
        "terrainSizeBytes": 4321,
        "terrainSchemaVersion": 1,
        "terrainMaxZoom": 12,
    }
    existing_path = tmp_path / "existing.json"
    existing_path.write_text(json.dumps([existing_entry]), encoding="utf-8")

    entries = gc.build_catalog(dist, "https://example.com/new/", existing_catalog=existing_path)

    assert entries == [
        {
            **existing_entry,
            "terrainUrl": "https://example.com/new/dolomiti-terrain.pmtiles",
            "terrainSha256": hashlib.sha256(terrain_file.read_bytes()).hexdigest(),
            "terrainSizeBytes": len(terrain_file.read_bytes()),
            "terrainSchemaVersion": gc.TERRAIN_SCHEMA_VERSION,
            "terrainMaxZoom": 13,
        }
    ]


def test_terrain_only_catalog_update_rejects_missing_existing_entry(tmp_path: Path) -> None:
    (tmp_path / "dolomiti-terrain.pmtiles").write_bytes(_terrain_bytes())

    with pytest.raises(ValueError, match="requires an existing catalog entry: dolomiti"):
        gc.build_catalog(tmp_path, "https://example.com/maps")


def test_terrain_only_catalog_update_rejects_unknown_region(tmp_path: Path) -> None:
    (tmp_path / "unknown-terrain.pmtiles").write_bytes(_terrain_bytes())

    with pytest.raises(ValueError, match="Unknown terrain-only region: unknown"):
        gc.build_catalog(tmp_path, "https://example.com/maps")


def test_terrain_only_catalog_update_validates_pmtiles_header(tmp_path: Path) -> None:
    (tmp_path / "dolomiti-terrain.pmtiles").write_bytes(b"not a PMTiles file")
    existing_path = tmp_path / "existing.json"
    existing_path.write_text(json.dumps([{"id": "dolomiti"}]), encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid Terrarium PMTiles header"):
        gc.build_catalog(tmp_path, "https://example.com/maps", existing_catalog=existing_path)
