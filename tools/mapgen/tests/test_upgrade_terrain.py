"""Exercise the published terrain upgrade path with real PMTiles containers."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import write

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from build_terrain import render_terrarium_png  # noqa: E402
from generate_catalog import compute_sha256  # noqa: E402
from upgrade_terrain import upgrade_archive, verify_published_archive  # noqa: E402


BOUNDS = (12.0, 46.0, 12.001, 46.001)


class NativeSource:
    fingerprints = {"test": "a" * 64}

    def sample(self, x, y):
        return np.full((256, 256), 1700.0)


def _standard_archive(path: Path) -> dict:
    png = render_terrarium_png(np.full((256, 256), 1200.0))
    tiles = {(zoom, 0, 0): png for zoom in range(8, 13)}
    header = {
        "tile_type": TileType.PNG,
        "tile_compression": Compression.NONE,
        "min_lon_e7": 120000000,
        "min_lat_e7": 460000000,
        "max_lon_e7": 120010000,
        "max_lat_e7": 460010000,
        "center_lon_e7": 120005000,
        "center_lat_e7": 460005000,
        "center_zoom": 12,
    }
    with write(path) as writer:
        for xyz, data in tiles.items():
            writer.write_tile(zxy_to_tileid(*xyz), data)
        writer.finalize(header, {"encoding": "terrarium", "maxzoom": "12"})
    return tiles


def test_upgrade_preserves_standard_tiles_and_replaces_native_level(tmp_path: Path) -> None:
    base = tmp_path / "standard.pmtiles"
    standard = _standard_archive(base)
    merged = tmp_path / "updated.pmtiles"
    count = upgrade_archive(base, merged, BOUNDS, NativeSource())
    assert count > 0
    with merged.open("rb") as handle:
        mapped = MmapSource(handle)
        reader = Reader(mapped)
        assert reader.header()["max_zoom"] == 13
        assert reader.metadata()["native_hd_tiles"] == str(count)
        assert {xyz: png for xyz, png in all_tiles(mapped) if xyz[0] <= 12} == standard

    second = tmp_path / "updated-again.pmtiles"
    assert upgrade_archive(merged, second, BOUNDS, NativeSource()) == count
    with second.open("rb") as handle:
        tiles = list(all_tiles(MmapSource(handle)))
        assert len(tiles) == len(standard) + count


def test_published_archive_requires_matching_catalog_checksum(tmp_path: Path) -> None:
    base = tmp_path / "standard.pmtiles"
    _standard_archive(base)
    entry = {"terrainSizeBytes": base.stat().st_size, "terrainSha256": compute_sha256(base)}
    verify_published_archive(base, entry)
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_published_archive(base, {**entry, "terrainSha256": "0" * 64})
