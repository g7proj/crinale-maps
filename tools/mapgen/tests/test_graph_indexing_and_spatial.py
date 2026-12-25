"""Tests for P3-01 bidirectional adjacency indexes, POI spatial index, prototypes, and fixtures."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import benchmark_graph_queries as bgq  # noqa: E402
import build_trail_graph as btg  # noqa: E402
import generate_catalog as gc  # noqa: E402
import graph_release as gr  # noqa: E402

FIXTURE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-p3-01-test">
  <!-- Degree-4 hub -->
  <node id="12000000001" lat="46.010000" lon="13.010000"/>
  <node id="12000000002" lat="46.010000" lon="13.015000"/>
  <node id="12000000003" lat="46.010000" lon="13.005000"/>
  <node id="12000000004" lat="46.014000" lon="13.010000"/>
  <node id="12000000005" lat="46.006000" lon="13.010000"/>
  <!-- Self-loop (> 20 m) -->
  <node id="12000000006" lat="46.010400" lon="13.010400"/>
  <node id="12000000007" lat="46.010700" lon="13.010000"/>
  <!-- Degree-1 spur -->
  <node id="12000000008" lat="46.014000" lon="13.014000"/>
  <!-- Exact 0.0025 cell-boundary horizontal edge -->
  <node id="12000000010" lat="46.005000" lon="13.002500"/>
  <node id="12000000011" lat="46.005000" lon="13.017500"/>
  <!-- Long diagonal edge spanning 10+ cells -->
  <node id="12000000020" lat="46.002001" lon="13.002001"/>
  <node id="12000000021" lat="46.029001" lon="13.027001"/>
  <!-- Overlap zone edge -->
  <node id="12000000030" lat="46.020000" lon="13.022000"/>
  <node id="12000000031" lat="46.020000" lon="13.028500"/>
  <way id="101"><nd ref="12000000003"/><nd ref="12000000001"/><nd ref="12000000002"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/></way>
  <way id="102"><nd ref="12000000005"/><nd ref="12000000001"/><nd ref="12000000004"/><nd ref="12000000008"/><tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/></way>
  <way id="103"><nd ref="12000000001"/><nd ref="12000000006"/><nd ref="12000000007"/><nd ref="12000000001"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/></way>
  <way id="104"><nd ref="12000000010"/><nd ref="12000000011"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/></way>
  <way id="105"><nd ref="12000000020"/><nd ref="12000000021"/><tag k="highway" v="path"/><tag k="sac_scale" v="demanding_mountain_hiking"/></way>
  <way id="106"><nd ref="12000000030"/><nd ref="12000000031"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/></way>
</osm>
"""
FIXTURE_BOUNDS: btg.Bounds = (13.0000, 46.0000, 13.0300, 46.0300)
FIXTURE_POIS = [
    {"n": "Hub", "c": "alpine_hut", "lat": 46.010000, "lon": 13.010000, "e": 1400},
    {"n": "Boundary", "c": "saddle", "lat": 46.005000, "lon": 13.010000, "e": 1700},
    {"n": "Overlap", "c": "peak", "lat": 46.020000, "lon": 13.028000, "e": 2100},
]


def _elev(_lat: float, _lon: float) -> float:
    return 1200.0


def _build_fixture_pair(tmp_path: Path) -> tuple[Path, Path]:
    osm = tmp_path / "fixture.osm"
    places = tmp_path / "places.json"
    osm.write_text(FIXTURE_XML, encoding="utf-8")
    places.write_text(json.dumps(FIXTURE_POIS), encoding="utf-8")
    indexed = tmp_path / "indexed.sqlite"
    legacy = tmp_path / "legacy.sqlite"
    btg.build_graph(osm, FIXTURE_BOUNDS, places, indexed, _elev, "p3-test")
    btg.build_graph(
        osm,
        FIXTURE_BOUNDS,
        places,
        legacy,
        _elev,
        "p3-test",
        index_adjacency=False,
        index_pois=False,
    )
    return indexed, legacy


def test_default_build_emits_indexes_without_analyze_and_preserves_v1(tmp_path: Path) -> None:
    indexed, legacy = _build_fixture_pair(tmp_path)

    with contextlib.closing(sqlite3.connect(indexed)) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        assert meta["schema_version"] == "1"
        assert not any(k.startswith("junction_") for k in meta)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert "sqlite_stat1" not in tables
        assert btg.has_adjacency_indexes(conn) is True
        assert btg.has_pois_spatial_index(conn) is True
        btg.validate_adjacency_indexes(conn)
        btg.validate_pois_spatial_index(conn)

        plan_from = [
            r[3] for r in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM edges WHERE from_node = 1").fetchall()
        ]
        plan_to = [
            r[3] for r in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM edges WHERE to_node = 1").fetchall()
        ]
        plan_union = [
            r[3]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
                "FROM edges WHERE from_node IN (1, 2) "
                "UNION ALL "
                "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
                "FROM edges WHERE to_node IN (1, 2) AND from_node != to_node"
            ).fetchall()
        ]
        plan_poi = [
            r[3]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id, name, kind, lat_e6, lon_e6, ele, node_id FROM pois "
                "WHERE lat_e6 BETWEEN 46000000 AND 46010000 AND lon_e6 BETWEEN 13000000 AND 13010000"
            ).fetchall()
        ]
        assert any("COVERING INDEX idx_edges_from_node" in d for d in plan_from)
        assert any("COVERING INDEX idx_edges_to_node" in d for d in plan_to)
        assert any("INDEX idx_edges_from_node" in d for d in plan_union)
        assert any("INDEX idx_edges_to_node" in d for d in plan_union)
        assert not any("SCAN edges" in d for d in plan_union)
        assert any("INDEX idx_pois_lat_lon" in d for d in plan_poi)
        assert not any("SCAN pois" in d for d in plan_poi)

    with contextlib.closing(sqlite3.connect(legacy)) as conn:
        assert btg.has_adjacency_indexes(conn) is False
        assert btg.has_pois_spatial_index(conn) is False
        with pytest.raises(ValueError, match="Missing required adjacency indexes"):
            btg.validate_adjacency_indexes(conn)
        with pytest.raises(ValueError, match="Missing required POI spatial index"):
            btg.validate_pois_spatial_index(conn)

    # Dropping an index fails validation.
    dropped = tmp_path / "dropped.sqlite"
    dropped.write_bytes(indexed.read_bytes())
    with contextlib.closing(sqlite3.connect(dropped)) as conn:
        conn.execute(f"DROP INDEX {btg.IDX_EDGES_TO_NODE}")
        conn.commit()
        assert btg.has_adjacency_indexes(conn) is False
        with pytest.raises(ValueError, match="Missing required adjacency indexes"):
            btg.validate_adjacency_indexes(conn)


def test_adjacency_parity_across_all_four_layouts(tmp_path: Path) -> None:
    indexed, legacy = _build_fixture_pair(tmp_path)
    blocks_ids = tmp_path / "blocks-ids.sqlite"
    blocks_inline = tmp_path / "blocks-inline.sqlite"
    bgq.build_adj_blocks_ids(legacy, blocks_ids, block_size=4)
    bgq.build_adj_blocks_inline(legacy, blocks_inline, block_size=4)

    with (
        contextlib.closing(sqlite3.connect(legacy)) as c_leg,
        contextlib.closing(sqlite3.connect(indexed)) as c_bt,
        contextlib.closing(sqlite3.connect(blocks_ids)) as c_ids,
        contextlib.closing(sqlite3.connect(blocks_inline)) as c_inl,
    ):
        node_ids = [int(r[0]) for r in c_leg.execute("SELECT id FROM nodes ORDER BY id").fetchall()]
        hub_id = int(
            c_leg.execute("SELECT id FROM nodes WHERE lat_e6 = 46010000 AND lon_e6 = 13010000").fetchone()[0]
        )
        # Hub has 4 regular edges + 1 self-loop (counted once).
        assert len(bgq.incident_ids_sql(c_bt, hub_id)) == 5
        assert bgq.incident_ids_sql(c_bt, hub_id) == bgq.incident_ids_sql(c_leg, hub_id)

        for nid in node_ids:
            ref = {int(r[0]) for r in bgq.incident_topology_sql(c_leg, nid)}
            assert {int(r[0]) for r in bgq.incident_topology_sql(c_bt, nid)} == ref
            assert bgq.batch_topology_blocks_ids(c_ids, [nid], block_size=4) == ref
            assert bgq.batch_topology_blocks_inline(c_inl, [nid], block_size=4) == ref

        assert bgq.batch_topology_sql(c_bt, node_ids) == bgq.batch_topology_blocks_ids(c_ids, node_ids, block_size=4)
        assert bgq.batch_topology_sql(c_bt, node_ids) == bgq.batch_topology_blocks_inline(
            c_inl, node_ids, block_size=4
        )
        assert bgq.bfs_walk_sql(c_bt, hub_id, 50) == bgq.bfs_walk_blocks_ids(c_ids, hub_id, 50, block_size=4)
        assert bgq.bfs_walk_sql(c_bt, hub_id, 50) == bgq.bfs_walk_blocks_inline(c_inl, hub_id, 50, block_size=4)


def test_spatial_parity_and_rtree_float32_precision_note(tmp_path: Path) -> None:
    indexed, _legacy = _build_fixture_pair(tmp_path)
    edges_rt = tmp_path / "edges-rtree.sqlite"
    pois_rt = tmp_path / "pois-rtree.sqlite"
    bgq.build_edges_rtree_i32(indexed, edges_rt)
    bgq.build_pois_rtree_i32(indexed, pois_rt)

    edge_queries = [
        (46.010000, 13.010000, 15.0),
        (46.010000, 13.010000, 40.0),
        (46.010000, 13.010000, 150.0),
        (46.010000, 13.010000, 500.0),
        (46.010000, 13.010000, 2000.0),
        (46.004999, 13.010000, 25.0),  # cell boundary -1e-6
        (46.005001, 13.010000, 25.0),  # cell boundary +1e-6
        (46.005000, 13.002500, 30.0),  # exact cell corner
        (46.015501, 13.014501, 40.0),  # long diagonal midpoint
        (46.028500, 13.002500, 40.0),  # empty AABB corner of long diagonal
        (46.020000, 13.027500, 15.0),  # overlap zone
    ]
    poi_queries = [
        (46.010000, 13.010000, 40.0),
        (46.010000, 13.010000, 150.0),
        (46.010000, 13.010000, 500.0),
        (46.010000, 13.010000, 2000.0),
        (46.005000, 13.010000, 40.0),
        (46.020000, 13.028000, 150.0),
    ]

    with (
        contextlib.closing(sqlite3.connect(indexed)) as c_idx,
        contextlib.closing(sqlite3.connect(edges_rt)) as c_ert,
        contextlib.closing(sqlite3.connect(pois_rt)) as c_prt,
    ):
        for lat, lon, radius in edge_queries:
            _, truth = bgq.exhaustive_edges_within(c_idx, lat, lon, radius)
            _, got_ec = bgq.query_edges_edge_cells(c_idx, lat, lon, radius)
            _, got_rt = bgq.query_edges_rtree(c_ert, lat, lon, radius)
            assert got_ec == truth, f"edge_cells mismatch at {(lat, lon, radius)}"
            assert got_rt == truth, f"edges_rtree_i32 mismatch at {(lat, lon, radius)}"

        # Confirm empty AABB corner produces a false-positive candidate in R*Tree but not edge_cells.
        ec_raw, ec_match = bgq.query_edges_edge_cells(c_idx, 46.028500, 13.002500, 40.0)
        rt_raw, rt_match = bgq.query_edges_rtree(c_ert, 46.028500, 13.002500, 40.0)
        assert ec_match == rt_match == set()
        assert ec_raw == 0
        assert rt_raw == 1

        for lat, lon, radius in poi_queries:
            _, truth = bgq.exhaustive_pois_within(c_idx, lat, lon, radius)
            _, got_bt = bgq.query_pois_bbox(c_idx, lat, lon, radius)
            _, got_rt = bgq.query_pois_rtree(c_prt, lat, lon, radius)
            assert got_bt == truth
            assert got_rt == truth

        # Document float32 rtree quantization vs exact integer rtree_i32 microdegree bounds.
        bgq.build_edges_rtree_f32(c_ert)
        edge_id, min_lat_i32 = c_ert.execute(
            "SELECT id, min_lat FROM edges_rtree WHERE min_lat = 46002001"
        ).fetchone()
        min_lat_f32 = float(
            c_ert.execute("SELECT min_lat FROM edges_rtree_f32 WHERE id = ?", (edge_id,)).fetchone()[0]
        )
        assert int(min_lat_i32) == 46_002_001
        assert round(min_lat_f32 * 1_000_000) != int(min_lat_i32)


def test_graph_release_reports_index_capabilities_backward_compatibly(tmp_path: Path) -> None:
    indexed, legacy = _build_fixture_pair(tmp_path)
    all_regions = [("p3-test", FIXTURE_BOUNDS)]

    rep_idx = gr.inspect_graph_artifact(indexed, "p3-test", all_regions, expect_indexed=False)
    assert rep_idx["adjacencyIndexed"] is True
    assert rep_idx["poisIndexed"] is True

    rep_leg = gr.inspect_graph_artifact(legacy, "p3-test", all_regions, expect_indexed=False)
    assert rep_leg["adjacencyIndexed"] is False
    assert rep_leg["poisIndexed"] is False


def test_export_fixtures_manifest_and_digests(tmp_path: Path) -> None:
    out_dir = tmp_path / "fixtures"
    manifest = bgq.export_query_plan_fixtures(out_dir)
    assert (out_dir / "query-plan-fixtures.json").is_file()
    for name, meta in manifest["files"].items():
        path = out_dir / name
        assert path.is_file()
        assert path.stat().st_size == meta["sizeBytes"]
        assert gc.compute_sha256(path) == meta["sha256"]

    with contextlib.closing(sqlite3.connect(out_dir / "indexed-region-graph.sqlite")) as conn:
        btg.validate_adjacency_indexes(conn)
        btg.validate_pois_spatial_index(conn)
        hub_id = manifest["referenceQueries"]["hubNodeId"]
        assert bgq.incident_ids_sql(conn, hub_id) == manifest["referenceQueries"]["hubIncidentEdgeIds"]
        for key, field in (
            ("cellBoundarySnap", "expectedEdgeIds"),
            ("longDiagonalMidpointSnap", "expectedEdgeIds"),
            ("overlapBorderSnap", "expectedEdgeIds"),
        ):
            q = manifest["referenceQueries"][key]
            _, got = bgq.query_edges_edge_cells(conn, q["lat"], q["lon"], q["radiusM"])
            assert sorted(got) == q[field]
        pq = manifest["referenceQueries"]["boundaryPois"]
        _, got_pois = bgq.query_pois_bbox(conn, pq["lat"], pq["lon"], pq["radiusM"])
        assert sorted(got_pois) == pq["expectedPoiIds"]

    with contextlib.closing(sqlite3.connect(out_dir / "legacy-unindexed-graph.sqlite")) as conn:
        assert btg.has_adjacency_indexes(conn) is False
        assert btg.has_pois_spatial_index(conn) is False

    with contextlib.closing(sqlite3.connect(out_dir / "rtree-prototype-graph.sqlite")) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert "edges_rtree" in tables
        assert "pois_rtree" in tables


def test_benchmark_runner_smoke() -> None:
    report = bgq.run_benchmark(["sparse"], cold_iterations=2, warm_iterations=3)
    assert len(report["regions"]) == 1
    region = report["regions"][0]
    assert region["sizes"]["adj_btree"]["deltaBytes"] > 0
    assert region["sizes"]["pois_btree"]["deltaBytes"] > 0
    assert region["adjacency"]["single_topology"]["adj_btree"]["cold"]["p50Ms"] >= 0.0
    assert region["adjacency"]["single_topology"]["adj_btree"]["warm"]["p95Ms"] >= 0.0
    assert len(region["spatial"]) > 0
