"""Unit tests for contour normalization, Terrarium DEM encoding, and catalog terrain metadata."""

from __future__ import annotations

import json
import sqlite3
import sys
from array import array
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_contours as bc  # noqa: E402
import build_terrain as bt  # noqa: E402
import generate_catalog as gc  # noqa: E402


def test_terrarium_encode_decode_roundtrip() -> None:
    elevations = np.array([[-120.5, 0.0, 456.75], [1500.25, 2980.5, 4810.0]], dtype=np.float64)
    rgb = bt.encode_terrarium_rgb(elevations)
    decoded = bt.decode_terrarium_rgb(rgb)
    assert np.allclose(elevations, decoded, atol=0.01)


def test_normalize_contours_geojson_assigns_index_and_drops_sea_level(tmp_path: Path) -> None:
    raw = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[13.0, 46.0], [13.1, 46.1]]}, "properties": {"ele": 0.0}},
            {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[13.0, 46.0], [13.1, 46.1]]}, "properties": {"ele": 125.0}},
            {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[13.0, 46.0], [13.1, 46.1]]}, "properties": {"ele": 200.0}},
        ],
    }
    raw_path = tmp_path / "raw.geojson"
    out_path = tmp_path / "contours.geojson"
    raw_path.write_text(json.dumps(raw), encoding="utf-8")

    count = bc.normalize_contours_geojson(raw_path, out_path, index_interval_m=100)
    assert count == 2
    out_data = json.loads(out_path.read_text(encoding="utf-8"))
    props = [f["properties"] for f in out_data["features"]]
    assert props == [{"ele": 125, "idx": 0}, {"ele": 200, "idx": 1}]


def test_build_terrain_mbtiles_writes_valid_png_tiles(tmp_path: Path) -> None:
    class FakeDem:
        VOID = -32768

        def __init__(self) -> None:
            side = 1201
            arr = array("h", [1200] * (side * side))
            self._tile = (side, arr)

        def tile_name(self, lat_floor: int, lon_floor: int) -> str:
            return f"N{lat_floor:02d}E{lon_floor:03d}"

        def _load(self, name: str):
            return self._tile

    out_mbtiles = tmp_path / "test-terrain.mbtiles"
    count = bt.build_terrain_mbtiles(
        bounds=(13.0, 46.0, 13.05, 46.05),
        dem=FakeDem(),  # type: ignore[arg-type]
        output_path=out_mbtiles,
        region_name="test-terrain",
        min_zoom=10,
        max_zoom=10,
    )
    assert count >= 1

    conn = sqlite3.connect(str(out_mbtiles))
    try:
        rows = conn.execute("SELECT tile_data FROM tiles").fetchall()
        assert len(rows) == count
        assert bytes(rows[0][0])[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        conn.close()


def test_generate_catalog_includes_terrain_fields(tmp_path: Path) -> None:
    base_pm = tmp_path / "alpi-giulie-carniche.pmtiles"
    terrain_pm = tmp_path / "alpi-giulie-carniche-terrain.pmtiles"
    base_pm.write_bytes(b"base")
    header = bytearray(127)
    header[:8] = b"PMTiles\x03"
    header[99:102] = bytes((2, 8, 13))
    terrain_pm.write_bytes(header)

    entries = gc.build_catalog(tmp_path, "https://example.com/maps")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["macroArea"] == "Alpi Orientali"
    assert entry["bounds"] == [12.35, 46.05, 14.05, 46.72]
    assert entry["terrainUrl"] == "https://example.com/maps/alpi-giulie-carniche-terrain.pmtiles"
    assert len(entry["terrainSha256"]) == 64
    assert entry["terrainSizeBytes"] == 127
    assert entry["terrainSchemaVersion"] == gc.TERRAIN_SCHEMA_VERSION
    assert entry["terrainMaxZoom"] == 13


def test_native_terrain_is_appended_without_replacing_standard_tiles(tmp_path: Path) -> None:
    class FakeNative:
        fingerprints = {"test": "a" * 64}

        def __init__(self) -> None:
            self.calls = 0

        def sample(self, x: int, y: int):
            self.calls += 1
            return np.full((256, 256), 1800.0) if self.calls == 1 else None

    archive = tmp_path / "terrain.mbtiles"
    with sqlite3.connect(archive) as conn:
        conn.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
        conn.execute("INSERT INTO metadata VALUES ('maxzoom', '12')")
        conn.execute("CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)")
        conn.execute("INSERT INTO tiles VALUES (12, 0, 0, ?)", (b"standard",))

    source = FakeNative()
    count = bt.append_native_hd_tiles((13.0, 46.0, 13.1, 46.1), archive, source)
    assert count == 1
    assert source.calls > 1
    with sqlite3.connect(archive) as conn:
        rows = conn.execute("SELECT zoom_level, tile_data FROM tiles ORDER BY zoom_level").fetchall()
        assert rows[0] == (12, b"standard")
        assert rows[1][0] == 13
        assert rows[1][1][:8] == b"\x89PNG\r\n\x1a\n"
        metadata = dict(conn.execute("SELECT name, value FROM metadata"))
        assert metadata["maxzoom"] == "13"
        assert metadata["native_hd_tiles"] == "1"
        assert json.loads(metadata["native_hd_source_sha256"]) == source.fingerprints


def test_combined_native_source_selects_available_complete_tile() -> None:
    class FrenchTerrain:
        fingerprints = {"cell": "a" * 64}

        def sample(self, x, y):
            return np.full((256, 256), 2000.0) if x == 0 else None

    class ItalianTerrain:
        fingerprints = {"cell": "b" * 64}

        def sample(self, x, y):
            return np.full((256, 256), 1800.0) if x <= 1 else None

    combined = bt.CombinedNativeTerrain([FrenchTerrain(), ItalianTerrain()])
    assert combined.sample(0, 0)[0, 0] == 2000.0
    assert combined.sample(1, 0)[0, 0] == 1800.0
    assert combined.sample(2, 0) is None
    assert len(combined.fingerprints) == 2


def test_tinitaly_source_cells_cover_dolomiti_pilot() -> None:
    from tinitaly_hd import _source_names

    names = {"w51070_s10", "w51075_s10", "w51570_s10", "w51575_s10", "w50060_s10"}
    result = _source_names((11.93, 46.43, 12.40, 46.70), names)
    assert set(result) == names - {"w50060_s10"}
