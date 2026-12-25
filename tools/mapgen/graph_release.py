#!/usr/bin/env python3
"""Verifies, stages, dry-runs, publishes, and rolls back Crinale trail graph releases.

Works strictly read-only against SQLite graph artifacts and supports both full and partial
regional rebuilds with pinned adjacent neighbor verification, content-addressed graph URLs,
two-phase pre-switch asset verification, and rollback-safe catalog replacement.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_trail_graph as btg  # noqa: E402
import generate_catalog as gc  # noqa: E402

MAX_GRAPH_BYTES = btg.MAX_GRAPH_BYTES
MAX_PLACES_BYTES = 10 * 1024 * 1024
MAX_TERRAIN_BYTES = 250 * 1024 * 1024
SAME_SNAPSHOT_MAX_DELTA_M = 0.5
CROSS_SNAPSHOT_MAX_DELTA_M = 5.0
LEGACY_PROXIMITY_M = 15.0
DEFAULT_SNAP_RADIUS_M = 50.0
CORE_TABLES = frozenset({"meta", "nodes", "edges", "edge_cells", "pois"})
EXTENSION_TABLES = frozenset({"junction_coverage", "shared_junctions"})
METADATA_ONLY_FILES = frozenset(
    {"catalog.json", "catalog-previous.json", "candidate-manifest.json", "verification-report.json"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _has_dense_integer_id_pk(conn: sqlite3.Connection, table: str, expected_count: int) -> bool:
    pk_rows = [row for row in conn.execute(f"PRAGMA table_info({table})").fetchall() if row[5] > 0]
    if len(pk_rows) != 1:
        return False
    name, col_type = pk_rows[0][1], str(pk_rows[0][2]).upper()
    if name != "id" or col_type != "INTEGER":
        return False
    count, min_id, max_id = conn.execute(f"SELECT COUNT(*), MIN(id), MAX(id) FROM {table}").fetchone()
    if expected_count == 0:
        return count == 0
    return count == expected_count and min_id == 1 and max_id == expected_count


def _parse_bbox_e6(raw_bbox: str) -> btg.BoundsE6:
    parts = [part.strip() for part in raw_bbox.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Invalid meta.bbox value: {raw_bbox!r}")
    return btg.quantize_bounds_e6(tuple(float(part) for part in parts))  # type: ignore[arg-type]


def _verify_extension_query_plans(conn: sqlite3.Connection) -> None:
    plan_by_node = conn.execute(
        "EXPLAIN QUERY PLAN SELECT osm_node_id FROM shared_junctions WHERE node_id IN (1, 2)"
    ).fetchall()
    if not any("COVERING INDEX idx_shared_junctions_node_id" in str(row[3]) for row in plan_by_node):
        raise ValueError(f"Missing covering index plan for node_id lookup: {plan_by_node}")
    plan_by_osm = conn.execute(
        "EXPLAIN QUERY PLAN SELECT node_id, lat_e6, lon_e6 FROM shared_junctions WHERE osm_node_id IN (1, 2)"
    ).fetchall()
    if not any("INTEGER PRIMARY KEY" in str(row[3]) for row in plan_by_osm):
        raise ValueError(f"Missing INTEGER PRIMARY KEY plan for osm_node_id lookup: {plan_by_osm}")


def inspect_graph_artifact(
    graph_path: Path,
    region_id: str,
    all_regions: list[tuple[str, btg.Bounds]],
    *,
    expect_indexed: bool | None = True,
    max_graph_bytes: int = MAX_GRAPH_BYTES,
    previous_size_bytes: int | None = None,
) -> dict[str, Any]:
    """Validate a graph artifact read-only and return its JSON-serializable inspection report."""
    by_id = dict(all_regions)
    if region_id not in by_id:
        raise ValueError(f"Region '{region_id}' not found in regions configuration")
    if not graph_path.is_file() or graph_path.is_symlink():
        raise ValueError(f"Graph artifact is missing or not a regular file: {graph_path}")

    size_bytes = graph_path.stat().st_size
    if size_bytes <= 0:
        raise ValueError(f"Graph artifact is empty: {graph_path}")
    if size_bytes > max_graph_bytes:
        raise ValueError(
            f"Graph artifact for '{region_id}' is {size_bytes} bytes, exceeding cap {max_graph_bytes}"
        )
    sha256 = gc.compute_sha256(graph_path)
    expected_bounds = by_id[region_id]
    expected_self_e6 = btg.quantize_bounds_e6(expected_bounds)

    conn = _open_readonly_sqlite(graph_path)
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        missing_core = sorted(CORE_TABLES - tables)
        if missing_core:
            raise ValueError(f"Graph '{region_id}' missing core v1 tables: {missing_core}")

        meta = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM meta").fetchall()}
        for key, value in meta.items():
            if len(value.encode("utf-8")) > btg.MAX_META_VALUE_LENGTH:
                raise ValueError(f"Graph '{region_id}' meta '{key}' exceeds {btg.MAX_META_VALUE_LENGTH} bytes")

        if meta.get("schema_version") != str(gc.GRAPH_SCHEMA_VERSION):
            raise ValueError(
                f"Graph '{region_id}' has unsupported schema_version={meta.get('schema_version')!r}"
            )
        if meta.get("region_id") != region_id:
            raise ValueError(f"Graph region_id mismatch: expected {region_id!r}, got {meta.get('region_id')!r}")

        bbox_e6 = _parse_bbox_e6(meta.get("bbox", ""))
        if bbox_e6 != expected_self_e6:
            raise ValueError(
                f"Graph '{region_id}' bbox mismatch: meta={bbox_e6}, regions.json={expected_self_e6}"
            )

        node_count = int(meta["node_count"])
        edge_count = int(meta["edge_count"])
        poi_count = int(meta["poi_count"])
        if not _has_dense_integer_id_pk(conn, "nodes", node_count):
            raise ValueError(f"Graph '{region_id}' nodes table is not dense 1..{node_count}")
        if not _has_dense_integer_id_pk(conn, "edges", edge_count):
            raise ValueError(f"Graph '{region_id}' edges table is not dense 1..{edge_count}")
        actual_pois = conn.execute("SELECT COUNT(*) FROM pois").fetchone()[0]
        if actual_pois != poi_count:
            raise ValueError(f"Graph '{region_id}' poi_count mismatch: meta={poi_count}, rows={actual_pois}")

        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise ValueError(f"Graph '{region_id}' failed SQLite integrity_check: {integrity}")

        adjacency_indexed = btg.has_adjacency_indexes(conn)
        pois_indexed = btg.has_pois_spatial_index(conn)
        if adjacency_indexed:
            btg.validate_adjacency_indexes(conn)
        if pois_indexed:
            btg.validate_pois_spatial_index(conn)

        has_ext_meta = any(key.startswith("junction_") for key in meta)
        has_ext_tables = bool(tables & EXTENSION_TABLES)
        has_extension = has_ext_meta or has_ext_tables

        if expect_indexed is True and not has_extension:
            raise ValueError(f"Graph '{region_id}' is missing required junction extension v1")
        if expect_indexed is False and has_extension:
            raise ValueError(f"Plain v1 graph '{region_id}' must not contain junction extension metadata or tables")

        indexed = False
        junction_ext_version: int | None = None
        junction_source_snapshot: str | None = None
        junction_coverage_fingerprint: str | None = None
        junction_count = 0
        junction_neighbors: list[str] = []

        if has_extension:
            if not (tables >= EXTENSION_TABLES and has_ext_meta):
                raise ValueError(f"Graph '{region_id}' has partial/corrupt junction extension")
            buffer_e6 = round(float(meta["junction_overlap_buffer_deg"]) * btg.COORD_SCALE)
            ext_counts = btg.validate_junction_extension(conn, region_id, expected_self_e6, buffer_e6)
            _verify_extension_query_plans(conn)

            expected_neighbors = btg.derive_overlap_neighbors(
                region_id,
                expected_bounds,
                all_regions,
                buffer_deg=buffer_e6 / btg.COORD_SCALE,
            )
            actual_neighbors = [
                (str(row[0]), (int(row[1]), int(row[2]), int(row[3]), int(row[4])))
                for row in conn.execute(
                    "SELECT neighbor_region_id, min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6 "
                    "FROM junction_coverage ORDER BY neighbor_region_id"
                ).fetchall()
            ]
            if actual_neighbors != expected_neighbors:
                raise ValueError(
                    f"Graph '{region_id}' junction_coverage does not match regions.json: "
                    f"actual={actual_neighbors}, expected={expected_neighbors}"
                )

            indexed = True
            junction_ext_version = int(meta["junction_ext_version"])
            junction_source_snapshot = meta["junction_source_snapshot"]
            junction_coverage_fingerprint = meta["junction_coverage_fingerprint"]
            junction_count = ext_counts["junctions"]
            junction_neighbors = [nb_id for nb_id, _ in actual_neighbors]
    finally:
        conn.close()

    size_delta = size_bytes - previous_size_bytes if previous_size_bytes is not None else None
    return {
        "regionId": region_id,
        "assetName": gc.content_addressed_graph_name(region_id, sha256),
        "sha256": sha256,
        "sizeBytes": size_bytes,
        "previousSizeBytes": previous_size_bytes,
        "sizeDeltaBytes": size_delta,
        "schemaVersion": gc.GRAPH_SCHEMA_VERSION,
        "nodeCount": node_count,
        "edgeCount": edge_count,
        "poiCount": poi_count,
        "adjacencyIndexed": adjacency_indexed,
        "poisIndexed": pois_indexed,
        "indexed": indexed,
        "junctionExtVersion": junction_ext_version,
        "junctionSourceSnapshot": junction_source_snapshot,
        "junctionCoverageFingerprint": junction_coverage_fingerprint,
        "junctionCount": junction_count,
        "junctionNeighbors": junction_neighbors,
    }


def _load_coverage_map(db_path: Path) -> dict[str, btg.BoundsE6]:
    conn = _open_readonly_sqlite(db_path)
    try:
        return {
            str(row[0]): (int(row[1]), int(row[2]), int(row[3]), int(row[4]))
            for row in conn.execute(
                "SELECT neighbor_region_id, min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6 FROM junction_coverage"
            ).fetchall()
        }
    finally:
        conn.close()


def _load_junctions_map(db_path: Path) -> dict[int, tuple[int, int, int]]:
    conn = _open_readonly_sqlite(db_path)
    try:
        return {
            int(row[0]): (int(row[1]), int(row[2]), int(row[3]))
            for row in conn.execute(
                "SELECT osm_node_id, node_id, lat_e6, lon_e6 FROM shared_junctions"
            ).fetchall()
        }
    finally:
        conn.close()


def _count_rejected_proximity_matches(
    junctions_a: dict[int, tuple[int, int, int]],
    junctions_b: dict[int, tuple[int, int, int]],
    tolerance_m: float = LEGACY_PROXIMITY_M,
) -> int:
    """Count distinct-OSM-ID pairs within legacy proximity tolerance that are not joined."""
    if not junctions_a or not junctions_b:
        return 0
    avg_lat = sum(row[1] for row in junctions_a.values()) / (len(junctions_a) * btg.COORD_SCALE)
    lat_step = 0.0002
    lon_step = min(1.0, max(0.0002, (tolerance_m * 1.2) / (111_320.0 * max(0.05, math.cos(math.radians(avg_lat))))))

    grid_b: dict[tuple[int, int], list[tuple[int, float, float]]] = {}
    for osm_b, (_node_b, lat_e6, lon_e6) in junctions_b.items():
        lat, lon = lat_e6 / btg.COORD_SCALE, lon_e6 / btg.COORD_SCALE
        cell = (math.floor(lat / lat_step), math.floor(lon / lon_step))
        grid_b.setdefault(cell, []).append((osm_b, lat, lon))

    rejected = 0
    for osm_a, (_node_a, lat_e6, lon_e6) in junctions_a.items():
        lat, lon = lat_e6 / btg.COORD_SCALE, lon_e6 / btg.COORD_SCALE
        ci, cj = math.floor(lat / lat_step), math.floor(lon / lon_step)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for osm_b, lat_b, lon_b in grid_b.get((ci + di, cj + dj), ()):
                    if osm_a == osm_b:
                        continue
                    if btg.haversine_m(lat, lon, lat_b, lon_b) <= tolerance_m:
                        rejected += 1
    return rejected


def _build_exact_pair_graph(
    region_a: str,
    path_a: Path,
    region_b: str,
    path_b: Path,
    junctions_a: dict[int, tuple[int, int, int]],
    junctions_b: dict[int, tuple[int, int, int]],
    valid_shared_ids: list[int],
) -> tuple[
    dict[tuple[str, int], list[tuple[tuple[str, int], float]]],
    dict[str, list[tuple[int, float, float]]],
]:
    adj: dict[tuple[str, int], list[tuple[tuple[str, int], float]]] = {}
    nodes_by_region: dict[str, list[tuple[int, float, float]]] = {region_a: [], region_b: []}

    for region_id, db_path in ((region_a, path_a), (region_b, path_b)):
        conn = _open_readonly_sqlite(db_path)
        try:
            for node_id, lat_e6, lon_e6 in conn.execute("SELECT id, lat_e6, lon_e6 FROM nodes").fetchall():
                nodes_by_region[region_id].append(
                    (int(node_id), int(lat_e6) / btg.COORD_SCALE, int(lon_e6) / btg.COORD_SCALE)
                )
            for u, v, length_m in conn.execute("SELECT from_node, to_node, length_m FROM edges").fetchall():
                key_u = (region_id, int(u))
                key_v = (region_id, int(v))
                length = float(length_m)
                adj.setdefault(key_u, []).append((key_v, length))
                adj.setdefault(key_v, []).append((key_u, length))
        finally:
            conn.close()

    for osm_id in valid_shared_ids:
        node_a, lat_a_e6, lon_a_e6 = junctions_a[osm_id]
        node_b, lat_b_e6, lon_b_e6 = junctions_b[osm_id]
        dist = btg.haversine_m(
            lat_a_e6 / btg.COORD_SCALE,
            lon_a_e6 / btg.COORD_SCALE,
            lat_b_e6 / btg.COORD_SCALE,
            lon_b_e6 / btg.COORD_SCALE,
        )
        key_a = (region_a, node_a)
        key_b = (region_b, node_b)
        adj.setdefault(key_a, []).append((key_b, dist))
        adj.setdefault(key_b, []).append((key_a, dist))

    return adj, nodes_by_region


def _dijkstra(
    adj: dict[tuple[str, int], list[tuple[tuple[str, int], float]]],
    start: tuple[str, int],
    goal: tuple[str, int],
) -> float | None:
    if start == goal:
        return 0.0
    dist_map: dict[tuple[str, int], float] = {start: 0.0}
    heap: list[tuple[float, tuple[str, int]]] = [(0.0, start)]
    while heap:
        dist, node = heapq.heappop(heap)
        if node == goal:
            return dist
        if dist > dist_map.get(node, math.inf):
            continue
        for nxt, weight in adj.get(node, ()):
            next_dist = dist + weight
            if next_dist < dist_map.get(nxt, math.inf):
                dist_map[nxt] = next_dist
                heapq.heappush(heap, (next_dist, nxt))
    return None


def _snap_endpoint(
    nodes_by_region: dict[str, list[tuple[int, float, float]]],
    endpoint: dict[str, Any],
    default_radius_m: float,
) -> tuple[str, int]:
    region_id = str(endpoint["region"])
    lat = float(endpoint["lat"])
    lon = float(endpoint["lon"])
    radius_m = float(endpoint.get("snapRadiusM", default_radius_m))
    candidates = nodes_by_region.get(region_id)
    if candidates is None:
        raise ValueError(f"Expectation references region '{region_id}' outside pair {sorted(nodes_by_region)}")
    best_id: int | None = None
    best_dist = radius_m
    for node_id, nlat, nlon in candidates:
        dist = btg.haversine_m(lat, lon, nlat, nlon)
        if dist <= best_dist and (best_id is None or dist < best_dist or node_id < best_id):
            best_id = node_id
            best_dist = dist
    if best_id is None:
        raise ValueError(f"No node found within {radius_m} m of ({lat}, {lon}) in '{region_id}'")
    return (region_id, best_id)


def verify_neighbor_pair(
    report_a: dict[str, Any],
    path_a: Path,
    report_b: dict[str, Any],
    path_b: Path,
    all_regions: list[tuple[str, btg.Bounds]],
    *,
    expectation: dict[str, Any] | None = None,
    require_indexed_neighbors: bool = True,
    require_nonempty_shared: bool = True,
) -> dict[str, Any]:
    """Verify mutual compatibility, shared-junction deltas, and bidirectional routing for a pair."""
    if report_a["regionId"] > report_b["regionId"]:
        report_a, report_b = report_b, report_a
        path_a, path_b = path_b, path_a
    region_a = report_a["regionId"]
    region_b = report_b["regionId"]
    by_id = dict(all_regions)
    bounds_a_e6 = btg.quantize_bounds_e6(by_id[region_a])
    bounds_b_e6 = btg.quantize_bounds_e6(by_id[region_b])

    indexed_a = bool(report_a["indexed"])
    indexed_b = bool(report_b["indexed"])
    if not indexed_a and not indexed_b:
        return {
            "regionA": region_a,
            "regionB": region_b,
            "pairMode": "plain_v1",
            "sharedJunctionCount": 0,
            "maxCoordDeltaM": 0.0,
            "rejectedProximityFalseMatches": 0,
            "reachableChecks": 0,
            "unreachableChecks": 0,
            "status": "pass",
        }
    if indexed_a != indexed_b:
        if require_indexed_neighbors:
            legacy_side = region_b if indexed_a else region_a
            raise ValueError(
                f"Missing indexed neighbor evidence for '{legacy_side}' in pair ({region_a}, {region_b})"
            )
        return {
            "regionA": region_a,
            "regionB": region_b,
            "pairMode": "mixed_legacy_fallback",
            "sharedJunctionCount": 0,
            "maxCoordDeltaM": 0.0,
            "rejectedProximityFalseMatches": 0,
            "reachableChecks": 0,
            "unreachableChecks": 0,
            "status": "pass",
        }

    coverage_a = _load_coverage_map(path_a)
    coverage_b = _load_coverage_map(path_b)
    if coverage_a.get(region_b) != bounds_b_e6:
        raise ValueError(
            f"Incompatible coverage in '{region_a}' for neighbor '{region_b}': "
            f"found={coverage_a.get(region_b)}, expected={bounds_b_e6}"
        )
    if coverage_b.get(region_a) != bounds_a_e6:
        raise ValueError(
            f"Incompatible coverage in '{region_b}' for neighbor '{region_a}': "
            f"found={coverage_b.get(region_a)}, expected={bounds_a_e6}"
        )

    junctions_a = _load_junctions_map(path_a)
    junctions_b = _load_junctions_map(path_b)
    common_osm_ids = sorted(set(junctions_a) & set(junctions_b))

    same_snapshot = report_a["junctionSourceSnapshot"] == report_b["junctionSourceSnapshot"]
    exp = expectation or {}
    delta_limit = float(
        exp.get("maxCoordDeltaM", SAME_SNAPSHOT_MAX_DELTA_M if same_snapshot else CROSS_SNAPSHOT_MAX_DELTA_M)
    )
    max_drifted_allowed = int(exp.get("maxDriftedNodes", 0))

    max_delta = 0.0
    drifted_count = 0
    valid_shared_ids: list[int] = []
    for osm_id in common_osm_ids:
        _, lat_a, lon_a = junctions_a[osm_id]
        _, lat_b, lon_b = junctions_b[osm_id]
        delta_m = btg.haversine_m(
            lat_a / btg.COORD_SCALE,
            lon_a / btg.COORD_SCALE,
            lat_b / btg.COORD_SCALE,
            lon_b / btg.COORD_SCALE,
        )
        max_delta = max(max_delta, delta_m)
        if delta_m > delta_limit:
            drifted_count += 1
        if delta_m <= CROSS_SNAPSHOT_MAX_DELTA_M:
            valid_shared_ids.append(osm_id)

    if drifted_count > max_drifted_allowed:
        raise ValueError(
            f"Pair ({region_a}, {region_b}) has {drifted_count} shared junction(s) exceeding "
            f"{delta_limit} m (max observed={max_delta:.3f} m, same_snapshot={same_snapshot})"
        )

    min_shared = int(exp.get("minSharedJunctions", 1 if require_nonempty_shared else 0))
    if len(valid_shared_ids) < min_shared:
        raise ValueError(
            f"Pair ({region_a}, {region_b}) has {len(valid_shared_ids)} valid shared junction(s), "
            f"below required minimum {min_shared}"
        )

    rejected_false_matches = _count_rejected_proximity_matches(junctions_a, junctions_b)
    adj, nodes_by_region = _build_exact_pair_graph(
        region_a, path_a, region_b, path_b, junctions_a, junctions_b, valid_shared_ids
    )

    reachable_checks = 0
    expected_reachable = exp.get("expectedReachable", [])
    if expected_reachable:
        for case in expected_reachable:
            start = _snap_endpoint(nodes_by_region, case["start"], DEFAULT_SNAP_RADIUS_M)
            goal = _snap_endpoint(nodes_by_region, case["goal"], DEFAULT_SNAP_RADIUS_M)
            fwd = _dijkstra(adj, start, goal)
            rev = _dijkstra(adj, goal, start)
            if fwd is None or rev is None:
                raise ValueError(
                    f"Expected reachable crossing failed for ({region_a}, {region_b}): "
                    f"case={case.get('name', case)}, fwd={fwd}, rev={rev}"
                )
            if "expectedDistanceM" in case:
                expected_dist = float(case["expectedDistanceM"])
                tol = float(case.get("toleranceM", 1.0))
                if abs(fwd - expected_dist) > tol or abs(rev - expected_dist) > tol:
                    raise ValueError(
                        f"Crossing distance mismatch for ({region_a}, {region_b}) "
                        f"case={case.get('name', case)}: fwd={fwd:.2f} m, rev={rev:.2f} m, "
                        f"expected={expected_dist:.2f} ± {tol:.2f} m"
                    )
            reachable_checks += 1
    elif valid_shared_ids:
        # Automatic bidirectional smoke check across up to 3 shared junctions.
        candidates = [
            osm_id
            for osm_id in valid_shared_ids
            if any(nb[0] == region_a for nb, _ in adj.get((region_a, junctions_a[osm_id][0]), ()))
            and any(nb[0] == region_b for nb, _ in adj.get((region_b, junctions_b[osm_id][0]), ()))
        ]
        sample_indices = sorted({0, len(candidates) // 2, len(candidates) - 1}) if candidates else []
        for idx in sample_indices:
            osm_id = candidates[idx]
            node_a = (region_a, junctions_a[osm_id][0])
            node_b = (region_b, junctions_b[osm_id][0])
            nbr_a = next(nb for nb, _ in adj[node_a] if nb[0] == region_a)
            nbr_b = next(nb for nb, _ in adj[node_b] if nb[0] == region_b)
            fwd = _dijkstra(adj, nbr_a, nbr_b)
            rev = _dijkstra(adj, nbr_b, nbr_a)
            if fwd is None or rev is None:
                raise ValueError(
                    f"Automatic bidirectional crossing failed at osm_node_id={osm_id} "
                    f"for ({region_a}, {region_b})"
                )
            reachable_checks += 1
        if reachable_checks == 0:
            raise ValueError(
                f"No traversable shared junction found for automatic bidirectional check on ({region_a}, {region_b})"
            )

    unreachable_checks = 0
    for case in exp.get("expectedUnreachable", []):
        start = _snap_endpoint(nodes_by_region, case["start"], DEFAULT_SNAP_RADIUS_M)
        goal = _snap_endpoint(nodes_by_region, case["goal"], DEFAULT_SNAP_RADIUS_M)
        fwd = _dijkstra(adj, start, goal)
        rev = _dijkstra(adj, goal, start)
        if fwd is not None or rev is not None:
            raise ValueError(
                f"Expected unreachable false-match pair connected on ({region_a}, {region_b}): "
                f"case={case.get('name', case)}, fwd={fwd}, rev={rev}"
            )
        unreachable_checks += 1

    return {
        "regionA": region_a,
        "regionB": region_b,
        "pairMode": "mutually_indexed",
        "sameSnapshot": same_snapshot,
        "deltaLimitM": delta_limit,
        "sharedJunctionCount": len(valid_shared_ids),
        "driftedJunctionCount": drifted_count,
        "maxCoordDeltaM": round(max_delta, 4),
        "rejectedProximityFalseMatches": rejected_false_matches,
        "reachableChecks": reachable_checks,
        "unreachableChecks": unreachable_checks,
        "status": "pass",
    }


def _load_expectations(expectations_path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    if expectations_path is None:
        return {}
    raw = json.loads(expectations_path.read_text(encoding="utf-8"))
    result: dict[tuple[str, str], dict[str, Any]] = {}
    if isinstance(raw, list):
        for item in raw:
            a, b = sorted((str(item["regionA"]), str(item["regionB"])))
            result[(a, b)] = item
    elif isinstance(raw, dict):
        for key, item in raw.items():
            sep = "__" if "__" in key else ":"
            parts = key.split(sep, 1)
            if len(parts) != 2:
                raise ValueError(f"Invalid pair expectation key: {key!r}")
            a, b = sorted(parts)
            result[(a, b)] = item
    else:
        raise ValueError(f"Unsupported expectations JSON format in {expectations_path}")
    return result


def _validate_dist_files(
    dist_dir: Path,
    selected: list[str],
    artifact_mode: str,
    max_graph_bytes: int,
) -> dict[str, Path]:
    if artifact_mode not in {"full", "graph-only"}:
        raise ValueError(f"Unsupported artifact_mode: {artifact_mode!r}")
    if not dist_dir.is_dir():
        raise ValueError(f"dist_dir does not exist: {dist_dir}")

    selected_graphs: dict[str, Path] = {}
    expected_names: set[str] = set()
    for region_id in selected:
        graph_file = gc.find_graph_file(dist_dir, region_id)
        if graph_file is None:
            raise ValueError(f"Missing required graph artifact for '{region_id}' in {dist_dir}")
        size = graph_file.stat().st_size
        if size <= 0 or size > max_graph_bytes:
            raise ValueError(f"Graph artifact {graph_file.name} size {size} invalid (max {max_graph_bytes})")
        selected_graphs[region_id] = graph_file
        expected_names.add(graph_file.name)

        if artifact_mode == "full":
            for suffix, max_bytes in (
                (".pmtiles", None),
                ("-terrain.pmtiles", MAX_TERRAIN_BYTES),
                ("-places.json", MAX_PLACES_BYTES),
            ):
                path = dist_dir / f"{region_id}{suffix}"
                if not path.is_file() or path.stat().st_size <= 0:
                    raise ValueError(f"Missing required regional artifact: {path}")
                if max_bytes is not None and path.stat().st_size > max_bytes:
                    raise ValueError(f"Artifact {path.name} exceeds limit ({max_bytes} bytes)")
                expected_names.add(path.name)

    actual_names = {path.name for path in dist_dir.iterdir() if path.is_file()}
    unexpected = sorted(actual_names - expected_names)
    if unexpected:
        raise ValueError(f"Unexpected regional artifacts in {dist_dir}: {unexpected}")
    return selected_graphs


def _load_catalog_by_id(catalog_path: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected JSON array in catalog {catalog_path}")
    return raw, {str(entry["id"]): entry for entry in raw}


def _locate_and_verify_pinned_graph(
    pinned_dir: Path,
    neighbor_id: str,
    entry: dict[str, Any],
    base_url: str,
) -> Path:
    for required_key in ("graphUrl", "graphSha256", "graphSizeBytes"):
        if required_key not in entry:
            raise ValueError(f"Pinned neighbor '{neighbor_id}' missing catalog field '{required_key}'")
    asset_name = gc.extract_asset_name(str(entry["graphUrl"]), expected_base_url=base_url)
    expected_sha = str(entry["graphSha256"])
    expected_size = int(entry["graphSizeBytes"])
    candidates = [pinned_dir / asset_name, pinned_dir / f"{neighbor_id}-graph.sqlite"]
    chosen = next((path for path in candidates if path.is_file() and not path.is_symlink()), None)
    if chosen is None:
        raise ValueError(
            f"Missing pinned neighbor graph for '{neighbor_id}' (expected {asset_name} in {pinned_dir})"
        )
    actual_size = chosen.stat().st_size
    if actual_size != expected_size:
        raise ValueError(
            f"Pinned neighbor '{neighbor_id}' size mismatch: expected {expected_size}, got {actual_size}"
        )
    actual_sha = gc.compute_sha256(chosen)
    if actual_sha != expected_sha:
        raise ValueError(
            f"Pinned neighbor '{neighbor_id}' SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
        )
    return chosen


def stage_release_bundle(
    *,
    dist_dir: Path,
    publication_dir: Path,
    base_url: str,
    regions_file: Path,
    selected_regions: list[str],
    is_full_build: bool,
    existing_catalog_path: Path | None = None,
    pinned_dir: Path | None = None,
    expect_indexed: bool = True,
    artifact_mode: str = "full",
    expectations_path: Path | None = None,
    require_indexed_neighbors: bool = True,
    require_nonempty_shared: bool = True,
    max_graph_bytes: int = MAX_GRAPH_BYTES,
    max_size_regression_ratio: float | None = None,
) -> dict[str, Any]:
    """Validate graphs and pairs, generate candidate catalog, and stage immutable publication assets."""
    if not selected_regions or len(selected_regions) != len(set(selected_regions)):
        raise ValueError(f"selected_regions must be non-empty and unique: {selected_regions!r}")

    all_regions = btg.load_region_bounds(regions_file)
    by_id = dict(all_regions)
    for region_id in selected_regions:
        if region_id not in by_id:
            raise ValueError(f"Unknown selected region: {region_id!r}")

    normalized_base_url = base_url.rstrip("/")
    existing_list: list[dict[str, Any]] = []
    existing_by_id: dict[str, dict[str, Any]] = {}
    if existing_catalog_path is not None and existing_catalog_path.is_file():
        existing_list, existing_by_id = _load_catalog_by_id(existing_catalog_path)
    elif not is_full_build:
        raise ValueError("Partial build requires an existing catalog snapshot")

    selected_graphs = _validate_dist_files(dist_dir, selected_regions, artifact_mode, max_graph_bytes)

    graph_reports: dict[str, dict[str, Any]] = {}
    graph_paths: dict[str, Path] = {}
    for region_id in sorted(selected_regions):
        prev_entry = existing_by_id.get(region_id)
        prev_size = int(prev_entry["graphSizeBytes"]) if prev_entry and prev_entry.get("graphSizeBytes") else None
        report = inspect_graph_artifact(
            selected_graphs[region_id],
            region_id,
            all_regions,
            expect_indexed=expect_indexed,
            max_graph_bytes=max_graph_bytes,
            previous_size_bytes=prev_size,
        )
        if (
            max_size_regression_ratio is not None
            and prev_size is not None
            and prev_size > 0
            and report["sizeBytes"] > prev_size * (1.0 + max_size_regression_ratio)
        ):
            raise ValueError(
                f"Graph '{region_id}' grew from {prev_size} to {report['sizeBytes']} bytes, "
                f"exceeding regression ratio {max_size_regression_ratio}"
            )
        graph_reports[region_id] = report
        graph_paths[region_id] = selected_graphs[region_id]

    selected_set = set(selected_regions)
    neighbor_ids = sorted(
        {
            nb_id
            for region_id in selected_regions
            for nb_id, _ in btg.derive_overlap_neighbors(region_id, by_id[region_id], all_regions)
        }
        - selected_set
    )

    pinned_reports: dict[str, dict[str, Any]] = {}
    if neighbor_ids:
        if pinned_dir is None or not pinned_dir.is_dir():
            raise ValueError(
                f"Partial build for {selected_regions} requires pinned adjacent artifacts for {neighbor_ids}"
            )
        for nb_id in neighbor_ids:
            if nb_id not in existing_by_id:
                raise ValueError(f"Required adjacent neighbor '{nb_id}' missing from existing catalog")
            pinned_path = _locate_and_verify_pinned_graph(
                pinned_dir, nb_id, existing_by_id[nb_id], normalized_base_url
            )
            pinned_report = inspect_graph_artifact(
                pinned_path,
                nb_id,
                all_regions,
                expect_indexed=None,
                max_graph_bytes=max_graph_bytes,
            )
            pinned_reports[nb_id] = pinned_report
            graph_reports[nb_id] = pinned_report
            graph_paths[nb_id] = pinned_path

    # Collect unique overlapping pairs touching at least one selected region.
    pairs_to_check: set[tuple[str, str]] = set()
    for region_id in selected_regions:
        for nb_id, _ in btg.derive_overlap_neighbors(region_id, by_id[region_id], all_regions):
            if nb_id in graph_reports:
                pairs_to_check.add(tuple(sorted((region_id, nb_id))))  # type: ignore[arg-type]

    expectations = _load_expectations(expectations_path)
    pair_reports: list[dict[str, Any]] = []
    for region_a, region_b in sorted(pairs_to_check):
        pair_reports.append(
            verify_neighbor_pair(
                graph_reports[region_a],
                graph_paths[region_a],
                graph_reports[region_b],
                graph_paths[region_b],
                all_regions,
                expectation=expectations.get((region_a, region_b)),
                require_indexed_neighbors=require_indexed_neighbors and expect_indexed,
                require_nonempty_shared=require_nonempty_shared,
            )
        )

    candidate_catalog = gc.build_catalog(
        dist_dir=dist_dir,
        base_download_url=normalized_base_url,
        regions_file=regions_file,
        existing_catalog=existing_catalog_path if existing_list else None,
        content_addressed_graphs=True,
        preserve_untouched=not is_full_build,
    )
    candidate_by_id = {str(entry["id"]): entry for entry in candidate_catalog}

    # Verify catalog invariants.
    for entry in candidate_catalog:
        if entry.get("graphUrl") and entry.get("graphSchemaVersion") != gc.GRAPH_SCHEMA_VERSION:
            raise ValueError(
                f"Region '{entry['id']}' has unexpected graphSchemaVersion={entry.get('graphSchemaVersion')!r}"
            )
    for region_id in selected_regions:
        entry = candidate_by_id[region_id]
        expected_name = graph_reports[region_id]["assetName"]
        expected_url = f"{normalized_base_url}/{expected_name}"
        if entry.get("graphUrl") != expected_url:
            raise ValueError(
                f"Region '{region_id}' graphUrl mismatch: got {entry.get('graphUrl')!r}, expected {expected_url!r}"
            )
        if entry.get("graphSha256") != graph_reports[region_id]["sha256"]:
            raise ValueError(f"Region '{region_id}' graphSha256 mismatch in candidate catalog")
        if int(entry.get("graphSizeBytes", -1)) != graph_reports[region_id]["sizeBytes"]:
            raise ValueError(f"Region '{region_id}' graphSizeBytes mismatch in candidate catalog")

    if not is_full_build:
        if not set(existing_by_id).issubset(candidate_by_id):
            removed = sorted(set(existing_by_id) - set(candidate_by_id))
            raise ValueError(f"Partial build would remove existing regions: {removed}")
        for region_id, prev_entry in existing_by_id.items():
            if region_id not in selected_set and candidate_by_id[region_id] != prev_entry:
                raise ValueError(f"Partial build modified untouched catalog entry '{region_id}'")

    # Recreate clean publication staging directory.
    if publication_dir.exists():
        shutil.rmtree(publication_dir)
    publication_dir.mkdir(parents=True, exist_ok=True)

    staged_assets: list[dict[str, Any]] = []
    for region_id in sorted(selected_regions):
        graph_report = graph_reports[region_id]
        dest_graph = publication_dir / graph_report["assetName"]
        shutil.copy2(selected_graphs[region_id], dest_graph)
        actual_sha = gc.compute_sha256(dest_graph)
        actual_size = dest_graph.stat().st_size
        if actual_sha != graph_report["sha256"] or actual_size != graph_report["sizeBytes"]:
            raise ValueError(f"Staged graph verification failed for {dest_graph.name}")
        staged_assets.append(
            {
                "regionId": region_id,
                "kind": "graph",
                "name": dest_graph.name,
                "sizeBytes": actual_size,
                "sha256": actual_sha,
            }
        )

        if artifact_mode == "full":
            for kind, suffix in (
                ("map", ".pmtiles"),
                ("terrain", "-terrain.pmtiles"),
                ("places", "-places.json"),
            ):
                src = dist_dir / f"{region_id}{suffix}"
                dest = publication_dir / src.name
                shutil.copy2(src, dest)
                staged_assets.append(
                    {
                        "regionId": region_id,
                        "kind": kind,
                        "name": dest.name,
                        "sizeBytes": dest.stat().st_size,
                        "sha256": gc.compute_sha256(dest),
                    }
                )

    catalog_path = publication_dir / "catalog.json"
    catalog_path.write_text(json.dumps(candidate_catalog, indent=2) + "\n", encoding="utf-8")
    catalog_sha = gc.compute_sha256(catalog_path)

    previous_catalog_sha: str | None = None
    if existing_catalog_path is not None and existing_catalog_path.is_file():
        prev_dest = publication_dir / "catalog-previous.json"
        shutil.copy2(existing_catalog_path, prev_dest)
        previous_catalog_sha = gc.compute_sha256(prev_dest)

    verification_report = {
        "generatedAt": _utc_now_iso(),
        "status": "pass",
        "buildMode": "full" if is_full_build else "partial",
        "artifactMode": artifact_mode,
        "expectIndexed": expect_indexed,
        "selectedRegions": sorted(selected_regions),
        "pinnedNeighbors": sorted(pinned_reports),
        "graphs": [graph_reports[rid] for rid in sorted(selected_regions)],
        "pinnedGraphChecks": [pinned_reports[rid] for rid in sorted(pinned_reports)],
        "pairs": pair_reports,
        "summary": {
            "verifiedGraphs": len(selected_regions),
            "pinnedNeighbors": len(pinned_reports),
            "verifiedPairs": len(pair_reports),
            "totalSharedJunctions": sum(p["sharedJunctionCount"] for p in pair_reports),
            "totalRejectedProximityFalseMatches": sum(p["rejectedProximityFalseMatches"] for p in pair_reports),
            "totalReachableChecks": sum(p["reachableChecks"] for p in pair_reports),
            "totalUnreachableChecks": sum(p["unreachableChecks"] for p in pair_reports),
        },
    }
    report_path = publication_dir / "verification-report.json"
    report_path.write_text(json.dumps(verification_report, indent=2) + "\n", encoding="utf-8")

    manifest = {
        "generatedAt": _utc_now_iso(),
        "baseUrl": normalized_base_url,
        "buildMode": "full" if is_full_build else "partial",
        "artifactMode": artifact_mode,
        "expectIndexed": expect_indexed,
        "selectedRegions": sorted(selected_regions),
        "untouchedRegions": sorted(set(existing_by_id) - selected_set) if not is_full_build else [],
        "catalogSha256": catalog_sha,
        "previousCatalogSha256": previous_catalog_sha,
        "stagedAssets": staged_assets,
    }
    manifest_path = publication_dir / "candidate-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    return {"manifest": manifest, "report": verification_report, "catalog": candidate_catalog}


# ---------------------------------------------------------------------------
# Release store abstraction, two-phase publication, dry run & rollback
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseAssetInfo:
    name: str
    size_bytes: int
    sha256: str | None
    state: str = "uploaded"


class ReleaseStore(Protocol):
    def list_assets(self) -> dict[str, ReleaseAssetInfo]: ...

    def download_asset(self, name: str, dest_path: Path) -> None: ...

    def upload_asset(self, file_path: Path, *, name: str | None = None, clobber: bool = False) -> None: ...

    def delete_asset(self, name: str) -> None: ...


class LocalReleaseStore:
    """Directory-backed release store for deterministic dry runs and failure-injection tests."""

    def __init__(
        self,
        root_dir: Path,
        *,
        fail_on_upload_asset: str | None = None,
        corrupt_asset_on_upload: str | None = None,
        fail_catalog_readback: bool = False,
    ) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.fail_on_upload_asset = fail_on_upload_asset
        self.corrupt_asset_on_upload = corrupt_asset_on_upload
        self.fail_catalog_readback = fail_catalog_readback
        self._catalog_uploaded = False
        self._catalog_readback_failed_once = False

    def list_assets(self) -> dict[str, ReleaseAssetInfo]:
        assets: dict[str, ReleaseAssetInfo] = {}
        for path in sorted(self.root_dir.iterdir()):
            if path.is_file():
                assets[path.name] = ReleaseAssetInfo(
                    name=path.name,
                    size_bytes=path.stat().st_size,
                    sha256=gc.compute_sha256(path),
                    state="uploaded",
                )
        return assets

    def download_asset(self, name: str, dest_path: Path) -> None:
        src = self.root_dir / name
        if not src.is_file():
            raise FileNotFoundError(f"Release asset not found: {name}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if (
            name == "catalog.json"
            and self.fail_catalog_readback
            and self._catalog_uploaded
            and not self._catalog_readback_failed_once
        ):
            self._catalog_readback_failed_once = True
            dest_path.write_bytes(b'{"corrupt": true}\n')
            return
        shutil.copy2(src, dest_path)

    def upload_asset(self, file_path: Path, *, name: str | None = None, clobber: bool = False) -> None:
        target_name = name or file_path.name
        if self.fail_on_upload_asset == target_name:
            raise RuntimeError(f"Injected upload failure for asset '{target_name}'")
        dest = self.root_dir / target_name
        if dest.exists() and not clobber:
            raise FileExistsError(f"Asset already exists (clobber=False): {target_name}")
        data = file_path.read_bytes()
        if self.corrupt_asset_on_upload == target_name:
            data = data[:-1] + bytes([data[-1] ^ 0xFF]) if data else b"\x00"
        dest.write_bytes(data)
        if target_name == "catalog.json":
            self._catalog_uploaded = True

    def delete_asset(self, name: str) -> None:
        target = self.root_dir / name
        if target.is_file():
            target.unlink()


class GitHubReleaseStore:
    """GitHub Release backing store using ``gh`` CLI."""

    def __init__(self, repo: str, tag: str = "maps-latest") -> None:
        self.repo = repo
        self.tag = tag

    def _ensure_release(self, initial_files: list[Path] | None = None) -> bool:
        check = subprocess.run(
            ["gh", "release", "view", self.tag, "--repo", self.repo],
            capture_output=True,
            text=True,
        )
        if check.returncode == 0:
            return True
        if not initial_files:
            return False
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                self.tag,
                "--repo",
                self.repo,
                *[str(path) for path in initial_files],
                "--title",
                "Crinale Offline Maps (Latest)",
                "--notes",
                "Automated OpenStreetMap PMTiles packages with CAI/SAC hiking trails, contours, trail graph, terrain DEM, and offline places index.",
            ],
            check=True,
        )
        return True

    def list_assets(self) -> dict[str, ReleaseAssetInfo]:
        raw = subprocess.run(
            ["gh", "api", f"repos/{self.repo}/releases/tags/{self.tag}"],
            capture_output=True,
            text=True,
        )
        if raw.returncode != 0:
            return {}
        payload = json.loads(raw.stdout)
        assets: dict[str, ReleaseAssetInfo] = {}
        for item in payload.get("assets", []):
            digest_raw = item.get("digest") or ""
            sha256 = digest_raw.removeprefix("sha256:") if digest_raw.startswith("sha256:") else None
            assets[str(item["name"])] = ReleaseAssetInfo(
                name=str(item["name"]),
                size_bytes=int(item.get("size", 0)),
                sha256=sha256,
                state=str(item.get("state", "uploaded")),
            )
        return assets

    def download_asset(self, name: str, dest_path: Path) -> None:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                ["gh", "release", "download", self.tag, "--repo", self.repo, "-p", name, "-D", tmp],
                check=True,
            )
            downloaded = Path(tmp) / name
            if not downloaded.is_file():
                raise FileNotFoundError(f"Downloaded asset missing: {name}")
            shutil.move(str(downloaded), str(dest_path))

    def upload_asset(self, file_path: Path, *, name: str | None = None, clobber: bool = False) -> None:
        target_name = name or file_path.name
        if target_name != file_path.name:
            with tempfile.TemporaryDirectory() as tmp:
                renamed = Path(tmp) / target_name
                shutil.copy2(file_path, renamed)
                self.upload_asset(renamed, name=target_name, clobber=clobber)
                return
        if not self._ensure_release():
            self._ensure_release([file_path])
            return
        cmd = ["gh", "release", "upload", self.tag, "--repo", self.repo, str(file_path)]
        if clobber:
            cmd.append("--clobber")
        subprocess.run(cmd, check=True)

    def delete_asset(self, name: str) -> None:
        subprocess.run(
            ["gh", "release", "delete-asset", self.tag, "--repo", self.repo, name, "--yes"],
            check=True,
        )


def _is_immutable_asset(name: str) -> bool:
    graph_match = gc.GRAPH_ASSET_RE.match(name)
    if graph_match and graph_match.group("sha"):
        return True
    terrain_match = gc.TERRAIN_ASSET_RE.match(name)
    if terrain_match and terrain_match.group("sha"):
        return True
    return False


def _verify_remote_asset(
    store: ReleaseStore,
    assets: dict[str, ReleaseAssetInfo],
    name: str,
    expected_size: int,
    expected_sha: str,
    verify_dir: Path,
) -> None:
    info = assets.get(name)
    if info is None or info.state != "uploaded":
        raise RuntimeError(f"Uploaded asset missing or incomplete before catalog switch: {name}")
    if info.size_bytes != expected_size:
        raise RuntimeError(
            f"Uploaded asset size mismatch for {name}: expected {expected_size}, got {info.size_bytes}"
        )
    if info.sha256 is not None:
        if info.sha256 != expected_sha:
            raise RuntimeError(
                f"Uploaded asset SHA-256 mismatch for {name}: expected {expected_sha}, got {info.sha256}"
            )
    else:
        downloaded = verify_dir / name
        store.download_asset(name, downloaded)
        actual_sha = gc.compute_sha256(downloaded)
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"Downloaded asset SHA-256 mismatch for {name}: expected {expected_sha}, got {actual_sha}"
            )


def verify_catalog_graph_urls_resolvable(
    store: ReleaseStore,
    catalog_entries: list[dict[str, Any]],
    base_url: str,
) -> list[str]:
    """Verify every ``graphUrl`` in ``catalog_entries`` resolves to an intact uploaded asset."""
    assets = store.list_assets()
    verified: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        verify_dir = Path(tmp)
        for entry in catalog_entries:
            graph_url = entry.get("graphUrl")
            if not graph_url:
                continue
            name = gc.extract_asset_name(str(graph_url), expected_base_url=base_url)
            expected_size = int(entry["graphSizeBytes"])
            expected_sha = str(entry["graphSha256"])
            _verify_remote_asset(store, assets, name, expected_size, expected_sha, verify_dir)
            verified.append(name)
    return verified


def publish_release_bundle(
    store: ReleaseStore,
    publication_dir: Path,
    *,
    base_url: str,
    is_full_build: bool,
    previous_catalog_path: Path | None = None,
    prune_obsolete: bool = True,
) -> dict[str, Any]:
    """Publish staged assets, verify before switching ``catalog.json``, and prune safely."""
    catalog_path = publication_dir / "catalog.json"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"Missing staged catalog: {catalog_path}")
    new_catalog, _ = _load_catalog_by_id(catalog_path)
    prev_catalog: list[dict[str, Any]] | None = None
    prev_bytes: bytes | None = None
    if previous_catalog_path is not None and previous_catalog_path.is_file():
        prev_catalog, _ = _load_catalog_by_id(previous_catalog_path)
        prev_bytes = previous_catalog_path.read_bytes()

    with tempfile.TemporaryDirectory() as tmp:
        verify_dir = Path(tmp)
        current_assets = store.list_assets()

        # 1. Snapshot race guard against concurrent catalog modifications.
        if prev_bytes is not None and "catalog.json" in current_assets:
            live_catalog = verify_dir / "live-catalog.json"
            store.download_asset("catalog.json", live_catalog)
            if live_catalog.read_bytes() != prev_bytes:
                raise RuntimeError("Remote catalog.json changed since snapshot; aborting publication")

        # 2. Upload all non-metadata assets before touching catalog.json.
        asset_files = sorted(
            path for path in publication_dir.iterdir() if path.is_file() and path.name not in METADATA_ONLY_FILES
        )
        uploaded: list[str] = []
        skipped_existing: list[str] = []
        for path in asset_files:
            sha = gc.compute_sha256(path)
            size = path.stat().st_size
            existing = current_assets.get(path.name)
            if _is_immutable_asset(path.name) and existing is not None:
                if existing.state == "uploaded" and existing.size_bytes == size and existing.sha256 == sha:
                    skipped_existing.append(path.name)
                    continue
            store.upload_asset(path, name=path.name, clobber=not _is_immutable_asset(path.name))
            uploaded.append(path.name)

        # 3. Pre-switch verification of every staged asset.
        refreshed_assets = store.list_assets()
        for path in asset_files:
            _verify_remote_asset(
                store,
                refreshed_assets,
                path.name,
                path.stat().st_size,
                gc.compute_sha256(path),
                verify_dir,
            )

        # 4. Switch catalog.json only after all assets verify; rollback on failure.
        if previous_catalog_path is not None and previous_catalog_path.is_file():
            store.upload_asset(previous_catalog_path, name="catalog-previous.json", clobber=True)

        expected_catalog_bytes = catalog_path.read_bytes()
        try:
            store.upload_asset(catalog_path, name="catalog.json", clobber=True)
            readback = verify_dir / "readback-catalog.json"
            store.download_asset("catalog.json", readback)
            if readback.read_bytes() != expected_catalog_bytes:
                raise RuntimeError("Published catalog.json readback did not match staged catalog")
        except Exception:
            if previous_catalog_path is not None and previous_catalog_path.is_file():
                store.upload_asset(previous_catalog_path, name="catalog.json", clobber=True)
                rollback_readback = verify_dir / "rollback-catalog.json"
                store.download_asset("catalog.json", rollback_readback)
                if rollback_readback.read_bytes() != prev_bytes:
                    raise RuntimeError("Catalog switch failed and rollback verification also failed")
            raise

    # 5. Post-switch retention and cleanup (full builds only, retaining previous graphs/terrains).
    pruned: list[str] = []
    if is_full_build and prune_obsolete:
        obsolete = gc.compute_obsolete_assets(
            list(store.list_assets().keys()),
            new_catalog,
            prev_catalog,
            retain_previous_graphs=True,
            retain_previous_terrains=True,
        )
        for asset_name in obsolete:
            store.delete_asset(asset_name)
            pruned.append(asset_name)

    return {
        "uploaded": uploaded,
        "skippedExisting": skipped_existing,
        "pruned": pruned,
        "catalogVerified": True,
        "baseUrl": base_url.rstrip("/"),
    }


def rollback_release(
    store: ReleaseStore,
    previous_catalog_path: Path,
    base_url: str,
) -> dict[str, Any]:
    """Restore ``previous_catalog_path`` after verifying all its graph URLs still resolve."""
    prev_catalog, _ = _load_catalog_by_id(previous_catalog_path)
    verified_graphs = verify_catalog_graph_urls_resolvable(store, prev_catalog, base_url)
    expected_bytes = previous_catalog_path.read_bytes()
    store.upload_asset(previous_catalog_path, name="catalog.json", clobber=True)
    with tempfile.TemporaryDirectory() as tmp:
        readback = Path(tmp) / "catalog.json"
        store.download_asset("catalog.json", readback)
        if readback.read_bytes() != expected_bytes:
            raise RuntimeError("Rollback catalog readback mismatch")
    return {"rolledBack": True, "verifiedPreviousGraphs": verified_graphs}


def run_dry_run_simulation(
    publication_dir: Path,
    *,
    base_url: str,
    is_full_build: bool,
    existing_catalog_path: Path | None = None,
    existing_assets_dir: Path | None = None,
) -> dict[str, Any]:
    """Exercise pre-switch checks, mid-publish failure safety, cleanup retention, and rollback."""
    normalized_base_url = base_url.rstrip("/")
    catalog_path = publication_dir / "catalog.json"
    new_catalog, _ = _load_catalog_by_id(catalog_path)
    prev_catalog_file = (
        existing_catalog_path
        if existing_catalog_path is not None and existing_catalog_path.is_file()
        else (publication_dir / "catalog-previous.json" if (publication_dir / "catalog-previous.json").is_file() else None)
    )
    prev_catalog: list[dict[str, Any]] | None = None
    if prev_catalog_file is not None:
        prev_catalog, _ = _load_catalog_by_id(prev_catalog_file)

    has_seeded_assets = prev_catalog_file is not None and existing_assets_dir is not None and existing_assets_dir.is_dir()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)

        def seed_store(store_dir: Path, **store_kwargs: Any) -> LocalReleaseStore:
            seeder = LocalReleaseStore(store_dir)
            if prev_catalog_file is not None:
                seeder.upload_asset(prev_catalog_file, name="catalog.json", clobber=True)
            if has_seeded_assets and existing_assets_dir is not None:
                for asset in sorted(existing_assets_dir.iterdir()):
                    if asset.is_file() and asset.name != "catalog.json":
                        seeder.upload_asset(asset, name=asset.name, clobber=True)
            return LocalReleaseStore(store_dir, **store_kwargs)

        # Probe 1: failure injected right between asset upload and catalog.json switch.
        fail_store = seed_store(tmp_root / "fail-between", fail_on_upload_asset="catalog.json")
        failure_caught = False
        try:
            publish_release_bundle(
                fail_store,
                publication_dir,
                base_url=normalized_base_url,
                is_full_build=is_full_build,
                previous_catalog_path=prev_catalog_file,
            )
        except RuntimeError:
            failure_caught = True
        if not failure_caught:
            raise RuntimeError("Expected failure-between-upload-and-switch probe to fail")

        if prev_catalog_file is not None:
            live_after_fail = (tmp_root / "fail-between" / "catalog.json").read_bytes()
            if live_after_fail != prev_catalog_file.read_bytes():
                raise RuntimeError("Failure between upload and switch mutated previous catalog.json")
            if has_seeded_assets and prev_catalog is not None:
                verify_catalog_graph_urls_resolvable(fail_store, prev_catalog, normalized_base_url)

        # Probe 2: full simulated publish, retention check, and rollback.
        publish_store = seed_store(tmp_root / "publish")
        publish_result = publish_release_bundle(
            publish_store,
            publication_dir,
            base_url=normalized_base_url,
            is_full_build=is_full_build,
            previous_catalog_path=prev_catalog_file,
        )
        untouched_graphs_preserved = 0
        if is_full_build or has_seeded_assets:
            verified_new_graphs = verify_catalog_graph_urls_resolvable(
                publish_store, new_catalog, normalized_base_url
            )
        else:
            manifest_path = publication_dir / "candidate-manifest.json"
            if not manifest_path.is_file():
                raise FileNotFoundError(f"Missing candidate manifest: {manifest_path}")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            selected_regions = set(manifest.get("selectedRegions", []))
            if not selected_regions:
                raise RuntimeError("Partial dry-run manifest has no selectedRegions")
            selected_entries = [entry for entry in new_catalog if entry["id"] in selected_regions]
            verified_new_graphs = verify_catalog_graph_urls_resolvable(
                publish_store, selected_entries, normalized_base_url
            )
            prev_by_id = {entry["id"]: entry for entry in prev_catalog or []}
            for entry in new_catalog:
                if entry["id"] in selected_regions:
                    continue
                previous_entry = prev_by_id.get(entry["id"])
                if previous_entry is None:
                    raise RuntimeError(
                        f"Untouched region '{entry['id']}' missing from previous catalog in partial dry-run"
                    )
                for key in ("graphUrl", "graphSha256", "graphSizeBytes"):
                    if entry.get(key) != previous_entry.get(key):
                        raise RuntimeError(
                            f"Untouched region '{entry['id']}' changed '{key}' in partial dry-run"
                        )
                if entry.get("graphUrl"):
                    untouched_graphs_preserved += 1

        previous_graphs_verified = 0
        rollback_check = "skipped_no_previous_catalog"
        if prev_catalog_file is not None and prev_catalog is not None:
            if has_seeded_assets:
                rollback_result = rollback_release(publish_store, prev_catalog_file, normalized_base_url)
                previous_graphs_verified = len(rollback_result["verifiedPreviousGraphs"])
                rollback_check = "pass"
            else:
                rollback_check = "skipped_missing_existing_assets"

    summary = {
        "generatedAt": _utc_now_iso(),
        "status": "pass",
        "buildMode": "full" if is_full_build else "partial",
        "failureBetweenUploadAndSwitch": "pass" if failure_caught else "fail",
        "previousAssetsSeeded": has_seeded_assets,
        "verifiedNewGraphs": verified_new_graphs,
        "untouchedGraphsPreserved": untouched_graphs_preserved,
        "previousGraphUrlsVerified": previous_graphs_verified,
        "rollbackCheck": rollback_check,
        "publishResult": publish_result,
    }
    (publication_dir / "dry-run-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def fetch_pinned_neighbors(
    *,
    regions_file: Path,
    selected_regions: list[str],
    existing_catalog_path: Path,
    out_dir: Path,
    base_url: str,
    repo: str | None = None,
    tag: str = "maps-latest",
    source_dir: Path | None = None,
) -> list[str]:
    """Fetch and SHA-256-verify pinned adjacent neighbor graphs required by a partial build."""
    all_regions = btg.load_region_bounds(regions_file)
    by_id = dict(all_regions)
    selected_set = set(selected_regions)
    neighbor_ids = sorted(
        {
            nb_id
            for region_id in selected_regions
            for nb_id, _ in btg.derive_overlap_neighbors(region_id, by_id[region_id], all_regions)
        }
        - selected_set
    )
    if not neighbor_ids:
        out_dir.mkdir(parents=True, exist_ok=True)
        return []

    _, existing_by_id = _load_catalog_by_id(existing_catalog_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    if source_dir is not None:
        store: ReleaseStore = LocalReleaseStore(source_dir)
    elif repo is not None:
        store = GitHubReleaseStore(repo=repo, tag=tag)
    else:
        raise ValueError("Provide either --repo or --source-dir to fetch pinned neighbor graphs")

    fetched: list[str] = []
    for nb_id in neighbor_ids:
        if nb_id not in existing_by_id:
            raise ValueError(f"Required adjacent neighbor '{nb_id}' missing from existing catalog")
        entry = existing_by_id[nb_id]
        asset_name = gc.extract_asset_name(str(entry["graphUrl"]), expected_base_url=base_url)
        expected_size = int(entry["graphSizeBytes"])
        expected_sha = str(entry["graphSha256"])
        dest = out_dir / asset_name
        store.download_asset(asset_name, dest)
        if dest.stat().st_size != expected_size or gc.compute_sha256(dest) != expected_sha:
            dest.unlink(missing_ok=True)
            raise ValueError(f"Fetched pinned neighbor '{nb_id}' ({asset_name}) failed size/SHA-256 check")
        fetched.append(asset_name)
    return fetched


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Crinale graph release verification and publication tool")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch_p = sub.add_parser("fetch-pinned-neighbors", help="Fetch and verify adjacent neighbor graphs")
    fetch_p.add_argument("--regions-file", type=Path, default=btg.DEFAULT_REGIONS_FILE)
    fetch_p.add_argument("--regions-json", type=str, required=True)
    fetch_p.add_argument("--existing-catalog", type=Path, required=True)
    fetch_p.add_argument("--out-dir", type=Path, required=True)
    fetch_p.add_argument("--base-url", type=str, required=True)
    fetch_p.add_argument("--repo", type=str, default=None)
    fetch_p.add_argument("--tag", type=str, default="maps-latest")
    fetch_p.add_argument("--source-dir", type=Path, default=None)

    stage_p = sub.add_parser("stage", help="Validate artifacts, generate catalog, and stage publication dir")
    stage_p.add_argument("--dist-dir", type=Path, required=True)
    stage_p.add_argument("--publication-dir", type=Path, required=True)
    stage_p.add_argument("--base-url", type=str, required=True)
    stage_p.add_argument("--regions-file", type=Path, default=btg.DEFAULT_REGIONS_FILE)
    stage_p.add_argument("--regions-json", type=str, required=True)
    build_mode = stage_p.add_mutually_exclusive_group(required=True)
    build_mode.add_argument("--full-build", action="store_true")
    build_mode.add_argument("--partial-build", action="store_true")
    stage_p.add_argument("--existing-catalog", type=Path, default=None)
    stage_p.add_argument("--pinned-dir", type=Path, default=None)
    idx_mode = stage_p.add_mutually_exclusive_group(required=True)
    idx_mode.add_argument("--expect-indexed", action="store_true")
    idx_mode.add_argument("--expect-plain", action="store_true")
    stage_p.add_argument("--artifact-mode", choices=("full", "graph-only"), default="full")
    stage_p.add_argument("--expectations", type=Path, default=None)
    stage_p.add_argument("--allow-legacy-neighbors", action="store_true")
    stage_p.add_argument("--allow-empty-shared", action="store_true")
    stage_p.add_argument("--max-graph-bytes", type=int, default=MAX_GRAPH_BYTES)
    stage_p.add_argument("--max-size-regression-ratio", type=float, default=None)

    dry_p = sub.add_parser("dry-run", help="Simulate pre-switch verification, failure safety, and rollback")
    dry_p.add_argument("--publication-dir", type=Path, required=True)
    dry_p.add_argument("--base-url", type=str, required=True)
    dry_mode = dry_p.add_mutually_exclusive_group(required=True)
    dry_mode.add_argument("--full-build", action="store_true")
    dry_mode.add_argument("--partial-build", action="store_true")
    dry_p.add_argument("--existing-catalog", type=Path, default=None)
    dry_p.add_argument("--existing-assets-dir", type=Path, default=None)

    pub_p = sub.add_parser("publish-github", help="Publish staged bundle to GitHub Release")
    pub_p.add_argument("--publication-dir", type=Path, required=True)
    pub_p.add_argument("--repo", type=str, required=True)
    pub_p.add_argument("--tag", type=str, default="maps-latest")
    pub_p.add_argument("--base-url", type=str, required=True)
    pub_mode = pub_p.add_mutually_exclusive_group(required=True)
    pub_mode.add_argument("--full-build", action="store_true")
    pub_mode.add_argument("--partial-build", action="store_true")
    pub_p.add_argument("--previous-catalog", type=Path, default=None)

    rb_p = sub.add_parser("rollback-github", help="Roll back GitHub Release catalog.json")
    rb_p.add_argument("--repo", type=str, required=True)
    rb_p.add_argument("--tag", type=str, default="maps-latest")
    rb_p.add_argument("--previous-catalog", type=Path, required=True)
    rb_p.add_argument("--base-url", type=str, required=True)
    return parser


def main() -> None:
    args = _build_parser().parse_args()
    if args.command == "fetch-pinned-neighbors":
        selected = json.loads(args.regions_json)
        fetched = fetch_pinned_neighbors(
            regions_file=args.regions_file,
            selected_regions=selected,
            existing_catalog_path=args.existing_catalog,
            out_dir=args.out_dir,
            base_url=args.base_url,
            repo=args.repo,
            tag=args.tag,
            source_dir=args.source_dir,
        )
        print(f"Fetched {len(fetched)} pinned neighbor graph(s): {fetched}")
    elif args.command == "stage":
        selected = json.loads(args.regions_json)
        result = stage_release_bundle(
            dist_dir=args.dist_dir,
            publication_dir=args.publication_dir,
            base_url=args.base_url,
            regions_file=args.regions_file,
            selected_regions=selected,
            is_full_build=bool(args.full_build),
            existing_catalog_path=args.existing_catalog,
            pinned_dir=args.pinned_dir,
            expect_indexed=bool(args.expect_indexed),
            artifact_mode=args.artifact_mode,
            expectations_path=args.expectations,
            require_indexed_neighbors=not args.allow_legacy_neighbors,
            require_nonempty_shared=not args.allow_empty_shared,
            max_graph_bytes=args.max_graph_bytes,
            max_size_regression_ratio=args.max_size_regression_ratio,
        )
        print(json.dumps(result["report"]["summary"], indent=2))
    elif args.command == "dry-run":
        summary = run_dry_run_simulation(
            args.publication_dir,
            base_url=args.base_url,
            is_full_build=bool(args.full_build),
            existing_catalog_path=args.existing_catalog,
            existing_assets_dir=args.existing_assets_dir,
        )
        print(json.dumps(summary, indent=2))
    elif args.command == "publish-github":
        prev = args.previous_catalog
        if prev is None and (args.publication_dir / "catalog-previous.json").is_file():
            prev = args.publication_dir / "catalog-previous.json"
        store = GitHubReleaseStore(repo=args.repo, tag=args.tag)
        result = publish_release_bundle(
            store,
            args.publication_dir,
            base_url=args.base_url,
            is_full_build=bool(args.full_build),
            previous_catalog_path=prev,
        )
        print(json.dumps(result, indent=2))
    elif args.command == "rollback-github":
        store = GitHubReleaseStore(repo=args.repo, tag=args.tag)
        result = rollback_release(store, args.previous_catalog, args.base_url)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
