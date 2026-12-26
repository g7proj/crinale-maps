"""Tests for repeatable geographic coverage cells and 3-continent pilot validation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_terrain as bt  # noqa: E402
import coverage_cells as cc  # noqa: E402

BASE_URL = "https://github.com/g7proj/crinale-maps/releases/download/cells-pilot"


def _constant_elevation_sampler(meters: float):
    def _sample(_z: int, _x: int, _y: int) -> np.ndarray:
        return np.full((bt.TILE_SIZE, bt.TILE_SIZE), meters, dtype=np.float64)

    return _sample


def test_format_and_parse_cell_id_all_hemispheres() -> None:
    cases = [
        (46, 12, "cell_n46_e012"),
        (0, 0, "cell_n00_e000"),
        (46, -122, "cell_n46_w122"),
        (-50, -74, "cell_s50_w074"),
        (-44, 169, "cell_s44_e169"),
    ]
    for lat_floor, lon_floor, expected in cases:
        cell_id = cc.format_cell_id(lat_floor, lon_floor)
        assert cell_id == expected
        spec = cc.parse_cell_id(cell_id)
        assert spec.min_lat == float(lat_floor)
        assert spec.min_lon == float(lon_floor)
        assert spec.max_lat == float(lat_floor + 1)
        assert spec.max_lon == float(lon_floor + 1)


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../cell_n46_e012",
        "cell_n86_e000",
        "cell_n46_e181",
        "dolomiti",
        "CELL_N46_E012",
    ],
)
def test_parse_cell_id_rejects_invalid_identifiers(bad_id: str) -> None:
    with pytest.raises(ValueError):
        cc.parse_cell_id(bad_id)


def test_derive_cells_handles_standard_southern_and_antimeridian_bounds() -> None:
    alps = cc.derive_cells_for_bounds(11.5, 46.2, 12.5, 46.8)
    assert [c.cell_id for c in alps] == ["cell_n46_e011", "cell_n46_e012"]

    patagonia = cc.derive_cells_for_bounds(-73.5, -49.6, -72.5, -48.9)
    assert [c.cell_id for c in patagonia] == ["cell_s49_w073", "cell_s49_w074", "cell_s50_w073", "cell_s50_w074"]

    antimeridian = cc.derive_cells_for_bounds(179.4, -17.8, -179.4, -17.2)
    assert [c.cell_id for c in antimeridian] == ["cell_s18_e179", "cell_s18_w180"]


def test_partition_places_uses_half_open_borders_without_duplicates() -> None:
    west_cell = cc.parse_cell_id("cell_n46_e011")
    east_cell = cc.parse_cell_id("cell_n46_e012")
    places = [
        {"n": "Border Peak", "c": "peak", "lat": 46.5, "lon": 12.0, "e": 3000},
        {"n": "West Hut", "c": "alpine_hut", "lat": 46.5, "lon": 11.9, "e": 2200},
        {"n": "East Pass", "c": "saddle", "lat": 46.5, "lon": 12.1, "e": 2100},
        {"n": "Bad NaN", "c": "peak", "lat": float("nan"), "lon": 12.1},
    ]
    west = cc.partition_places_for_cell(places, west_cell)
    east = cc.partition_places_for_cell(places, east_cell)
    assert [p["n"] for p in west] == ["West Hut"]
    assert [p["n"] for p in east] == ["Border Peak", "East Pass"]


def test_build_cell_artifacts_is_resumable_and_detects_tampering(tmp_path: Path) -> None:
    cell = cc.parse_cell_id("cell_n46_e012")
    places = [{"n": "Tre Cime", "c": "peak", "lat": 46.6186, "lon": 12.3025, "e": 2999}]

    entry1, rebuilt1 = cc.build_cell_artifacts(
        cell,
        elevation_sampler=_constant_elevation_sampler(1500.0),
        places=places,
        out_dir=tmp_path,
        base_url=BASE_URL,
        min_zoom=8,
        max_zoom=9,
    )
    assert rebuilt1 is True

    entry2, rebuilt2 = cc.build_cell_artifacts(
        cell,
        elevation_sampler=_constant_elevation_sampler(1500.0),
        places=places,
        out_dir=tmp_path,
        base_url=BASE_URL,
        min_zoom=8,
        max_zoom=9,
        existing_entry=entry1,
    )
    assert rebuilt2 is False
    assert entry2 == entry1

    # Tampering triggers clean validation failure and automatic rebuild.
    terrain_name = entry1["terrainUrl"].rsplit("/", 1)[-1]
    (tmp_path / terrain_name).write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="digest or size mismatch"):
        cc.validate_cell_manifest(
            {"schemaVersion": 1, "cells": [entry1]},
            artifacts_dir=tmp_path,
            expected_base_url=BASE_URL,
        )

    entry3, rebuilt3 = cc.build_cell_artifacts(
        cell,
        elevation_sampler=_constant_elevation_sampler(1500.0),
        places=places,
        out_dir=tmp_path,
        base_url=BASE_URL,
        min_zoom=8,
        max_zoom=9,
        existing_entry=entry1,
    )
    assert rebuilt3 is True
    assert entry3["terrainSha256"] == entry1["terrainSha256"]


def test_three_continent_pilot_manifest_and_shared_cell_deduplication(tmp_path: Path) -> None:
    pilot_path = Path(__file__).resolve().parents[1] / "pilot_areas.json"
    areas = json.loads(pilot_path.read_text(encoding="utf-8"))
    cell_entries: dict[str, dict] = {}
    places = [
        {"n": "Croda Rossa", "c": "peak", "lat": 46.63, "lon": 12.12, "e": 3146},
        {"n": "Mount Rainier", "c": "peak", "lat": 46.85, "lon": -121.76, "e": 4392},
        {"n": "Fitz Roy", "c": "peak", "lat": -49.27, "lon": -73.04, "e": 3405},
        {"n": "Aoraki", "c": "peak", "lat": -43.59, "lon": 170.14, "e": 3724},
    ]

    for area in areas:
        for cell in cc.derive_cells_for_bounds(*area["bounds"]):
            if cell.cell_id not in cell_entries:
                entry, _ = cc.build_cell_artifacts(
                    cell,
                    elevation_sampler=_constant_elevation_sampler(1200.0),
                    places=places,
                    out_dir=tmp_path,
                    base_url=BASE_URL,
                    min_zoom=8,
                    max_zoom=8,
                )
                cell_entries[cell.cell_id] = entry

    manifest = {"schemaVersion": cc.CELL_SCHEMA_VERSION, "cells": list(cell_entries.values())}
    cc.validate_cell_manifest(manifest, artifacts_dir=tmp_path, expected_base_url=BASE_URL)

    summary = cc.compute_pilot_storage_summary(areas, cell_entries)
    assert len(summary["continents"]) >= 3
    assert "South America" in summary["continents"]
    assert "cell_n46_e012" in summary["sharedCellIds"]
    assert summary["savedBytes"] > 0


def test_build_maps_workflow_enables_emit_junctions_by_default_with_rollback() -> None:
    workflow_path = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "build-maps.yml"
    content = workflow_path.read_text(encoding="utf-8")
    emit_block = content.split("emit_junctions:\n", 1)[1].split("dry_run:\n", 1)[0]
    dry_run_block = content.split("dry_run:\n", 1)[1].split("schedule:\n", 1)[0]
    assert "default: true" in emit_block
    assert "default: false" in dry_run_block
