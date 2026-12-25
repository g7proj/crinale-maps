#!/usr/bin/env python3
"""Benchmarks adjacency and spatial index layouts and exports P3-01 query-plan fixtures.

Prototype layouts (compact adjacency BLOB blocks and SQLite R*Tree virtual tables) live strictly
inside this benchmark/fixture tool and are not emitted by production ``build_trail_graph.py``.
All spatial candidate layouts are verified for 100% post-filter parity against exhaustive scans.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_trail_graph as btg  # noqa: E402
import generate_catalog as gc  # noqa: E402

BLOCK_SIZE = 64
GRADES = ("", "T", "E", "EE", "EEA", "UNKNOWN")
GRADE_TO_IDX = {g: i for i, g in enumerate(GRADES)}
SURFACES = ("path", "track", "road")
SURFACE_TO_IDX = {s: i for i, s in enumerate(SURFACES)}

DENSE_BOUNDS: btg.Bounds = (13.0000, 46.0000, 13.1000, 46.1000)
DENSE_NEIGHBOR_BOUNDS: btg.Bounds = (13.0920, 46.0000, 13.1500, 46.1000)
SPARSE_BOUNDS: btg.Bounds = (13.0000, 46.0000, 13.3000, 46.3000)
SPARSE_NEIGHBOR_BOUNDS: btg.Bounds = (13.2850, 46.0000, 13.3800, 46.3000)

FIXTURE_REGION_ID = "fixture-region"
FIXTURE_NEIGHBOR_ID = "fixture-neighbor"
FIXTURE_REGION_BOUNDS: btg.Bounds = (13.0000, 46.0000, 13.0300, 46.0300)
FIXTURE_NEIGHBOR_BOUNDS: btg.Bounds = (13.0250, 46.0000, 13.0550, 46.0300)


@dataclass(frozen=True)
class QuerySpec:
    """Named bounding/radius query for edge or POI spatial benchmarks."""

    category: str
    name: str
    lat: float
    lon: float
    radius_m: float


def _open_ro(path: Path, cache_kib: int = 512) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute(f"PRAGMA cache_size = -{cache_kib}")
    return conn


def _flat_elevation(lat: float, lon: float) -> float:
    """Deterministic gentle terrain elevation function for reproducible synthetic graphs."""
    return 900.0 + 350.0 * math.sin((lat - 46.0) * 18.0) + 250.0 * math.cos((lon - 13.0) * 14.0)


def _percentile(samples: list[float], fraction: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    pos = (len(ordered) - 1) * fraction
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _write_varint(out: bytearray, value: int) -> None:
    if value < 0:
        raise ValueError(f"Expected non-negative varint, got {value}")
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)


def _read_varint(data: memoryview, offset: int) -> tuple[int, int]:
    acc = 0
    shift = 0
    while True:
        byte = data[offset]
        offset += 1
        acc |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return acc, offset
        shift += 7


def _zigzag_encode(value: int) -> int:
    return (value << 1) ^ (value >> 63)


def _zigzag_decode(encoded: int) -> int:
    return (encoded >> 1) ^ -(encoded & 1)


def _encode_adj_block_ids(slots: list[list[int]]) -> bytes:
    """Encodes up to ``BLOCK_SIZE`` nodes' sorted incident edge IDs as delta varints."""
    out = bytearray()
    for edge_ids in slots:
        _write_varint(out, len(edge_ids))
        prev = 0
        for edge_id in edge_ids:
            _write_varint(out, edge_id - prev)
            prev = edge_id
    return bytes(out)


def decode_adj_block_ids(blob: bytes, slot: int) -> list[int]:
    """Decodes the incident edge IDs for ``slot`` from a compact ``adj_blocks`` BLOB."""
    view = memoryview(blob)
    offset = 0
    for current in range(slot + 1):
        degree, offset = _read_varint(view, offset)
        if current == slot:
            result: list[int] = []
            prev = 0
            for _ in range(degree):
                delta, offset = _read_varint(view, offset)
                prev += delta
                result.append(prev)
            return result
        for _ in range(degree):
            _, offset = _read_varint(view, offset)
    return []


def _encode_adj_block_inline(
    base_node_id: int,
    slots: list[list[tuple[int, int, int, int, int, int]]],
) -> bytes:
    """Encodes inline incident edge tuples ``(edge_id, other, len_dm, asc_dm, desc_dm, flags)``."""
    out = bytearray()
    for idx, entries in enumerate(slots):
        node_id = base_node_id + idx
        _write_varint(out, len(entries))
        prev_edge = 0
        for edge_id, other_node, length_dm, ascent_dm, descent_dm, flags in entries:
            _write_varint(out, edge_id - prev_edge)
            prev_edge = edge_id
            _write_varint(out, _zigzag_encode(other_node - node_id))
            _write_varint(out, length_dm)
            _write_varint(out, ascent_dm)
            _write_varint(out, descent_dm)
            out.append(flags)
    return bytes(out)


def decode_adj_block_inline(
    blob: bytes,
    base_node_id: int,
    slot: int,
) -> list[tuple[int, int, float, float, float, str, str]]:
    """Decodes inline incident edges for ``slot`` from an ``adj_blocks_inline`` BLOB."""
    view = memoryview(blob)
    offset = 0
    for current in range(slot + 1):
        degree, offset = _read_varint(view, offset)
        if current == slot:
            node_id = base_node_id + slot
            prev_edge = 0
            result: list[tuple[int, int, float, float, float, str, str]] = []
            for _ in range(degree):
                edge_delta, offset = _read_varint(view, offset)
                prev_edge += edge_delta
                other_delta_zz, offset = _read_varint(view, offset)
                other_node = node_id + _zigzag_decode(other_delta_zz)
                length_dm, offset = _read_varint(view, offset)
                ascent_dm, offset = _read_varint(view, offset)
                descent_dm, offset = _read_varint(view, offset)
                flags = view[offset]
                offset += 1
                grade = GRADES[flags >> 2]
                surface = SURFACES[flags & 0x03]
                result.append(
                    (prev_edge, other_node, length_dm / 10.0, ascent_dm / 10.0, descent_dm / 10.0, grade, surface)
                )
            return result
        for _ in range(degree):
            for _ in range(5):
                _, offset = _read_varint(view, offset)
            offset += 1
    return []


# ---------------------------------------------------------------------------
# Exact WGS84 search bounds, grid cells, and distance filtering
# ---------------------------------------------------------------------------


def search_bounds_e6(lat: float, lon: float, radius_m: float) -> tuple[int, int, int, int]:
    """Computes outward-rounded microdegree bounds ``(min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6)``."""
    meters_per_deg = 111_000.0
    lat_delta = max(0.0, radius_m) / meters_per_deg
    max_abs_lat = min(89.9999, abs(lat) + lat_delta)
    lon_delta = max(0.0, radius_m) / (meters_per_deg * max(1e-6, math.cos(math.radians(max_abs_lat))))
    min_lat_e6 = max(-90_000_000, math.floor((lat - lat_delta) * btg.COORD_SCALE) - 1)
    max_lat_e6 = min(90_000_000, math.ceil((lat + lat_delta) * btg.COORD_SCALE) + 1)
    min_lon_e6 = max(-180_000_000, math.floor((lon - lon_delta) * btg.COORD_SCALE) - 1)
    max_lon_e6 = min(180_000_000, math.ceil((lon + lon_delta) * btg.COORD_SCALE) + 1)
    return (min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6)


def probe_cells_for_bounds(
    bounds_e6: tuple[int, int, int, int],
    cell_size_deg: float = btg.CELL_SIZE_DEG,
) -> list[int]:
    """Matches ``GraphInventoryReader.probeCells`` with one-cell padding around the search box."""
    min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6 = bounds_e6
    min_lat = math.floor(((min_lat_e6 / btg.COORD_SCALE) + btg.LAT_OFFSET) / cell_size_deg) - 1
    max_lat = math.floor(((max_lat_e6 / btg.COORD_SCALE) + btg.LAT_OFFSET) / cell_size_deg) + 1
    min_lon = math.floor(((min_lon_e6 / btg.COORD_SCALE) + btg.LON_OFFSET) / cell_size_deg) - 1
    max_lon = math.floor(((max_lon_e6 / btg.COORD_SCALE) + btg.LON_OFFSET) / cell_size_deg) + 1
    return [
        lat_idx * btg.CELL_LON_MULTIPLIER + lon_idx
        for lat_idx in range(min_lat, max_lat + 1)
        for lon_idx in range(min_lon, max_lon + 1)
    ]


def point_to_polyline_distance_m(
    lat: float,
    lon: float,
    vertices_e6: list[tuple[int, int, int]],
) -> float:
    """Computes minimum Haversine distance (m) from ``(lat, lon)`` to a decoded polyline."""
    if not vertices_e6:
        return math.inf
    if len(vertices_e6) == 1:
        vlat, vlon, _ = vertices_e6[0]
        return btg.haversine_m(lat, lon, vlat / btg.COORD_SCALE, vlon / btg.COORD_SCALE)
    cos_lat = math.cos(math.radians(lat))
    best = math.inf
    for i in range(1, len(vertices_e6)):
        lat1 = vertices_e6[i - 1][0] / btg.COORD_SCALE
        lon1 = vertices_e6[i - 1][1] / btg.COORD_SCALE
        lat2 = vertices_e6[i][0] / btg.COORD_SCALE
        lon2 = vertices_e6[i][1] / btg.COORD_SCALE
        dx = (lon2 - lon1) * cos_lat
        dy = lat2 - lat1
        denom = dx * dx + dy * dy
        if denom <= 0.0:
            plat, plon = lat1, lon1
        else:
            t = (((lon - lon1) * cos_lat) * dx + (lat - lat1) * dy) / denom
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            plat = lat1 + t * (lat2 - lat1)
            plon = lon1 + t * (lon2 - lon1)
        dist = btg.haversine_m(lat, lon, plat, plon)
        if dist < best:
            best = dist
    return best


def _batched_fetch(conn: sqlite3.Connection, sql_prefix: str, ids: list[int], batch_size: int = 500) -> list[Any]:
    rows: list[Any] = []
    for start in range(0, len(ids), batch_size):
        chunk = ids[start : start + batch_size]
        placeholders = ",".join("?" for _ in chunk)
        rows.extend(conn.execute(sql_prefix.format(placeholders=placeholders), chunk).fetchall())
    return rows


def query_edges_edge_cells(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
    cell_size_deg: float = btg.CELL_SIZE_DEG,
) -> tuple[int, set[int]]:
    """Queries matching edges using ``edge_cells`` and exact polyline distance filtering."""
    bounds_e6 = search_bounds_e6(lat, lon, radius_m)
    cells = probe_cells_for_bounds(bounds_e6, cell_size_deg)
    cand_rows = _batched_fetch(conn, "SELECT edge_id FROM edge_cells WHERE cell IN ({placeholders})", cells)
    cand_ids = sorted({int(r[0]) for r in cand_rows})
    geom_rows = _batched_fetch(conn, "SELECT id, geometry FROM edges WHERE id IN ({placeholders})", cand_ids)
    matched = {
        int(edge_id)
        for edge_id, blob in geom_rows
        if point_to_polyline_distance_m(lat, lon, btg.decode_geometry(blob)) <= radius_m
    }
    return len(cand_ids), matched


def query_edges_rtree(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
    table: str = "edges_rtree",
) -> tuple[int, set[int]]:
    """Queries matching edges using a prototype R*Tree table and exact distance filtering."""
    min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6 = search_bounds_e6(lat, lon, radius_m)
    if table == "edges_rtree_f32":
        params: tuple[Any, ...] = (
            max_lat_e6 / btg.COORD_SCALE,
            min_lat_e6 / btg.COORD_SCALE,
            max_lon_e6 / btg.COORD_SCALE,
            min_lon_e6 / btg.COORD_SCALE,
        )
    else:
        params = (max_lat_e6, min_lat_e6, max_lon_e6, min_lon_e6)
    cand_ids = [
        int(r[0])
        for r in conn.execute(
            f"SELECT id FROM {table} WHERE min_lat <= ? AND max_lat >= ? AND min_lon <= ? AND max_lon >= ?",
            params,
        ).fetchall()
    ]
    geom_rows = _batched_fetch(conn, "SELECT id, geometry FROM edges WHERE id IN ({placeholders})", cand_ids)
    matched = {
        int(edge_id)
        for edge_id, blob in geom_rows
        if point_to_polyline_distance_m(lat, lon, btg.decode_geometry(blob)) <= radius_m
    }
    return len(cand_ids), matched


def exhaustive_edges_within(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
) -> tuple[int, set[int]]:
    """Ground-truth full table scan returning all edges within ``radius_m``."""
    rows = conn.execute("SELECT id, geometry FROM edges").fetchall()
    matched = {
        int(edge_id)
        for edge_id, blob in rows
        if point_to_polyline_distance_m(lat, lon, btg.decode_geometry(blob)) <= radius_m
    }
    return len(rows), matched


def query_pois_bbox(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
) -> tuple[int, set[int]]:
    """Queries matching POIs via ``BETWEEN`` bounding box (scan or ``idx_pois_lat_lon``)."""
    min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6 = search_bounds_e6(lat, lon, radius_m)
    rows = conn.execute(
        "SELECT id, lat_e6, lon_e6 FROM pois WHERE lat_e6 BETWEEN ? AND ? AND lon_e6 BETWEEN ? AND ?",
        (min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6),
    ).fetchall()
    matched = {
        int(pid)
        for pid, plat_e6, plon_e6 in rows
        if btg.haversine_m(lat, lon, plat_e6 / btg.COORD_SCALE, plon_e6 / btg.COORD_SCALE) <= radius_m
    }
    return len(rows), matched


def query_pois_rtree(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
) -> tuple[int, set[int]]:
    """Queries matching POIs using prototype ``pois_rtree`` (``rtree_i32``)."""
    min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6 = search_bounds_e6(lat, lon, radius_m)
    rows = conn.execute(
        "SELECT p.id, p.lat_e6, p.lon_e6 FROM pois_rtree r JOIN pois p ON p.id = r.id "
        "WHERE r.min_lat <= ? AND r.max_lat >= ? AND r.min_lon <= ? AND r.max_lon >= ?",
        (max_lat_e6, min_lat_e6, max_lon_e6, min_lon_e6),
    ).fetchall()
    matched = {
        int(pid)
        for pid, plat_e6, plon_e6 in rows
        if btg.haversine_m(lat, lon, plat_e6 / btg.COORD_SCALE, plon_e6 / btg.COORD_SCALE) <= radius_m
    }
    return len(rows), matched


def exhaustive_pois_within(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: float,
) -> tuple[int, set[int]]:
    """Ground-truth full table scan returning all POIs within ``radius_m``."""
    rows = conn.execute("SELECT id, lat_e6, lon_e6 FROM pois").fetchall()
    matched = {
        int(pid)
        for pid, plat_e6, plon_e6 in rows
        if btg.haversine_m(lat, lon, plat_e6 / btg.COORD_SCALE, plon_e6 / btg.COORD_SCALE) <= radius_m
    }
    return len(rows), matched


# ---------------------------------------------------------------------------
# Prototype layout builders
# ---------------------------------------------------------------------------


def build_adj_blocks_ids(source_db: Path, dest_db: Path, block_size: int = BLOCK_SIZE) -> float:
    """Clones ``source_db`` and adds prototype ``adj_blocks`` (edge-ID lists only)."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        node_count = int(conn.execute("SELECT value FROM meta WHERE key = 'node_count'").fetchone()[0])
        adj: dict[int, list[int]] = {}
        for edge_id, u, v in conn.execute("SELECT id, from_node, to_node FROM edges ORDER BY id").fetchall():
            adj.setdefault(int(u), []).append(int(edge_id))
            if v != u:
                adj.setdefault(int(v), []).append(int(edge_id))
        conn.execute("CREATE TABLE adj_blocks (block_id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
        rows = []
        max_block = (node_count - 1) // block_size
        for block_id in range(max_block + 1):
            start = block_id * block_size + 1
            end = min(node_count, start + block_size - 1)
            slots = [adj.get(nid, []) for nid in range(start, end + 1)]
            rows.append((block_id, _encode_adj_block_ids(slots)))
        conn.executemany("INSERT INTO adj_blocks VALUES (?, ?)", rows)
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


def build_adj_blocks_inline(source_db: Path, dest_db: Path, block_size: int = BLOCK_SIZE) -> float:
    """Clones ``source_db`` and adds prototype ``adj_blocks_inline`` (full edge metrics inline)."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        node_count = int(conn.execute("SELECT value FROM meta WHERE key = 'node_count'").fetchone()[0])
        adj: dict[int, list[tuple[int, int, int, int, int, int]]] = {}
        for eid, u, v, length_m, asc_m, desc_m, grade, surface in conn.execute(
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface FROM edges ORDER BY id"
        ).fetchall():
            flags = (GRADE_TO_IDX.get(str(grade), 5) << 2) | SURFACE_TO_IDX.get(str(surface), 0)
            len_dm = round(float(length_m) * 10.0)
            asc_dm = round(float(asc_m) * 10.0)
            desc_dm = round(float(desc_m) * 10.0)
            adj.setdefault(int(u), []).append((int(eid), int(v), len_dm, asc_dm, desc_dm, flags))
            if v != u:
                adj.setdefault(int(v), []).append((int(eid), int(u), len_dm, asc_dm, desc_dm, flags))
        conn.execute("CREATE TABLE adj_blocks_inline (block_id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
        rows = []
        max_block = (node_count - 1) // block_size
        for block_id in range(max_block + 1):
            start = block_id * block_size + 1
            end = min(node_count, start + block_size - 1)
            slots = [adj.get(nid, []) for nid in range(start, end + 1)]
            rows.append((block_id, _encode_adj_block_inline(start, slots)))
        conn.executemany("INSERT INTO adj_blocks_inline VALUES (?, ?)", rows)
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


def build_edges_rtree_i32(source_db: Path, dest_db: Path) -> float:
    """Clones ``source_db`` and adds prototype ``edges_rtree`` using ``rtree_i32``."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE edges_rtree USING rtree_i32(id, min_lat, max_lat, min_lon, max_lon)"
        )
        rows = []
        for edge_id, blob in conn.execute("SELECT id, geometry FROM edges ORDER BY id").fetchall():
            verts = btg.decode_geometry(blob)
            lats = [v[0] for v in verts]
            lons = [v[1] for v in verts]
            rows.append((int(edge_id), min(lats), max(lats), min(lons), max(lons)))
        conn.executemany("INSERT INTO edges_rtree VALUES (?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


def build_edges_rtree_f32(conn: sqlite3.Connection) -> None:
    """Adds a float32 ``edges_rtree_f32`` table inside an open connection for precision tests."""
    conn.execute("CREATE VIRTUAL TABLE edges_rtree_f32 USING rtree(id, min_lat, max_lat, min_lon, max_lon)")
    rows = []
    for edge_id, blob in conn.execute("SELECT id, geometry FROM edges ORDER BY id").fetchall():
        verts = btg.decode_geometry(blob)
        lats = [v[0] / btg.COORD_SCALE for v in verts]
        lons = [v[1] / btg.COORD_SCALE for v in verts]
        rows.append((int(edge_id), min(lats), max(lats), min(lons), max(lons)))
    conn.executemany("INSERT INTO edges_rtree_f32 VALUES (?, ?, ?, ?, ?)", rows)


def build_pois_rtree_i32(source_db: Path, dest_db: Path) -> float:
    """Clones ``source_db`` and adds prototype ``pois_rtree`` using ``rtree_i32``."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        conn.execute("CREATE VIRTUAL TABLE pois_rtree USING rtree_i32(id, min_lat, max_lat, min_lon, max_lon)")
        rows = [
            (int(pid), int(lat_e6), int(lat_e6), int(lon_e6), int(lon_e6))
            for pid, lat_e6, lon_e6 in conn.execute("SELECT id, lat_e6, lon_e6 FROM pois ORDER BY id").fetchall()
        ]
        conn.executemany("INSERT INTO pois_rtree VALUES (?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


def build_pois_btree_only(source_db: Path, dest_db: Path) -> float:
    """Clones ``source_db`` and adds only ``idx_pois_lat_lon`` for isolated size accounting."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        conn.execute(f"CREATE INDEX {btg.IDX_POIS_LAT_LON} ON pois (lat_e6, lon_e6)")
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


def build_adj_btree_only(source_db: Path, dest_db: Path) -> float:
    """Clones ``source_db`` and adds only ``idx_edges_from_node`` / ``idx_edges_to_node``."""
    started = time.perf_counter()
    shutil.copy2(source_db, dest_db)
    with contextlib.closing(sqlite3.connect(dest_db)) as conn:
        conn.execute(f"CREATE INDEX {btg.IDX_EDGES_FROM_NODE} ON edges (from_node)")
        conn.execute(f"CREATE INDEX {btg.IDX_EDGES_TO_NODE} ON edges (to_node)")
        conn.commit()
        conn.execute("VACUUM")
    return (time.perf_counter() - started) * 1000.0


# ---------------------------------------------------------------------------
# Adjacency query helpers across all 4 layouts
# ---------------------------------------------------------------------------


def incident_ids_sql(conn: sqlite3.Connection, node_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM edges WHERE from_node = ? UNION ALL "
        "SELECT id FROM edges WHERE to_node = ? AND from_node != ?",
        (node_id, node_id, node_id),
    ).fetchall()
    return sorted(int(r[0]) for r in rows)


def incident_topology_sql(conn: sqlite3.Connection, node_id: int) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
        "FROM edges WHERE from_node = ? "
        "UNION ALL "
        "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
        "FROM edges WHERE to_node = ? AND from_node != ?",
        (node_id, node_id, node_id),
    ).fetchall()
    return sorted(rows, key=lambda r: int(r[0]))


def batch_topology_sql(conn: sqlite3.Connection, node_ids: list[int]) -> set[int]:
    placeholders = ",".join("?" for _ in node_ids)
    rows = conn.execute(
        "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
        f"FROM edges WHERE from_node IN ({placeholders}) "
        "UNION ALL "
        "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
        f"FROM edges WHERE to_node IN ({placeholders}) AND from_node NOT IN ({placeholders})",
        [*node_ids, *node_ids, *node_ids],
    ).fetchall()
    return {int(r[0]) for r in rows}


def batch_topology_blocks_ids(conn: sqlite3.Connection, node_ids: list[int], block_size: int = BLOCK_SIZE) -> set[int]:
    block_ids = sorted({(nid - 1) // block_size for nid in node_ids})
    placeholders = ",".join("?" for _ in block_ids)
    blobs = {
        int(bid): bytes(blob)
        for bid, blob in conn.execute(
            f"SELECT block_id, payload FROM adj_blocks WHERE block_id IN ({placeholders})",
            block_ids,
        ).fetchall()
    }
    edge_ids: set[int] = set()
    for nid in node_ids:
        bid = (nid - 1) // block_size
        slot = (nid - 1) % block_size
        edge_ids.update(decode_adj_block_ids(blobs[bid], slot))
    if not edge_ids:
        return set()
    rows = _batched_fetch(
        conn,
        "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
        "FROM edges WHERE id IN ({placeholders})",
        sorted(edge_ids),
    )
    return {int(r[0]) for r in rows}


def batch_topology_blocks_inline(
    conn: sqlite3.Connection,
    node_ids: list[int],
    block_size: int = BLOCK_SIZE,
) -> set[int]:
    block_ids = sorted({(nid - 1) // block_size for nid in node_ids})
    placeholders = ",".join("?" for _ in block_ids)
    blobs = {
        int(bid): bytes(blob)
        for bid, blob in conn.execute(
            f"SELECT block_id, payload FROM adj_blocks_inline WHERE block_id IN ({placeholders})",
            block_ids,
        ).fetchall()
    }
    edge_ids: set[int] = set()
    for nid in node_ids:
        bid = (nid - 1) // block_size
        slot = (nid - 1) % block_size
        for entry in decode_adj_block_inline(blobs[bid], bid * block_size + 1, slot):
            edge_ids.add(entry[0])
    return edge_ids


def bfs_walk_sql(conn: sqlite3.Connection, start_node: int, limit: int = 200) -> set[int]:
    visited = {start_node}
    frontier = [start_node]
    edges_seen: set[int] = set()
    while frontier and len(visited) < limit:
        batch = frontier[:16]
        frontier = frontier[16:]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT id, from_node, to_node FROM edges WHERE from_node IN ({placeholders}) "
            "UNION ALL "
            f"SELECT id, from_node, to_node FROM edges WHERE to_node IN ({placeholders}) "
            f"AND from_node NOT IN ({placeholders})",
            [*batch, *batch, *batch],
        ).fetchall()
        discovered: list[int] = []
        for eid, u, v in rows:
            edges_seen.add(int(eid))
            for nxt in (int(u), int(v)):
                if nxt not in visited:
                    visited.add(nxt)
                    discovered.append(nxt)
        frontier.extend(sorted(discovered))
    return edges_seen


def bfs_walk_blocks_ids(
    conn: sqlite3.Connection,
    start_node: int,
    limit: int = 200,
    block_size: int = BLOCK_SIZE,
) -> set[int]:
    visited = {start_node}
    frontier = [start_node]
    edges_seen: set[int] = set()
    while frontier and len(visited) < limit:
        batch = frontier[:16]
        frontier = frontier[16:]
        block_ids = sorted({(nid - 1) // block_size for nid in batch})
        placeholders = ",".join("?" for _ in block_ids)
        blobs = {
            int(bid): bytes(blob)
            for bid, blob in conn.execute(
                f"SELECT block_id, payload FROM adj_blocks WHERE block_id IN ({placeholders})",
                block_ids,
            ).fetchall()
        }
        eids: list[int] = []
        for nid in batch:
            eids.extend(decode_adj_block_ids(blobs[(nid - 1) // block_size], (nid - 1) % block_size))
        rows = _batched_fetch(
            conn, "SELECT id, from_node, to_node FROM edges WHERE id IN ({placeholders})", sorted(set(eids))
        )
        discovered: list[int] = []
        for eid, u, v in rows:
            edges_seen.add(int(eid))
            for nxt in (int(u), int(v)):
                if nxt not in visited:
                    visited.add(nxt)
                    discovered.append(nxt)
        frontier.extend(sorted(discovered))
    return edges_seen


def bfs_walk_blocks_inline(
    conn: sqlite3.Connection,
    start_node: int,
    limit: int = 200,
    block_size: int = BLOCK_SIZE,
) -> set[int]:
    visited = {start_node}
    frontier = [start_node]
    edges_seen: set[int] = set()
    while frontier and len(visited) < limit:
        batch = frontier[:16]
        frontier = frontier[16:]
        block_ids = sorted({(nid - 1) // block_size for nid in batch})
        placeholders = ",".join("?" for _ in block_ids)
        blobs = {
            int(bid): bytes(blob)
            for bid, blob in conn.execute(
                f"SELECT block_id, payload FROM adj_blocks_inline WHERE block_id IN ({placeholders})",
                block_ids,
            ).fetchall()
        }
        discovered: list[int] = []
        for nid in batch:
            bid = (nid - 1) // block_size
            slot = (nid - 1) % block_size
            for entry in decode_adj_block_inline(blobs[bid], bid * block_size + 1, slot):
                edges_seen.add(entry[0])
                nxt = entry[1]
                if nxt not in visited:
                    visited.add(nxt)
                    discovered.append(nxt)
        frontier.extend(sorted(discovered))
    return edges_seen


# ---------------------------------------------------------------------------
# Deterministic synthetic OSM region generators
# ---------------------------------------------------------------------------


def _osm_builder():
    nodes: list[tuple[int, float, float]] = []
    ways: list[tuple[int, list[int], dict[str, str]]] = []
    next_node_id = 12_000_000_001
    next_way_id = 100_001

    def add_node(lat: float, lon: float) -> int:
        nonlocal next_node_id
        nid = next_node_id
        next_node_id += 1
        nodes.append((nid, lat, lon))
        return nid

    def add_way(nids: list[int], highway: str = "path", sac: str = "hiking", ref: str = "", name: str = "") -> int:
        nonlocal next_way_id
        wid = next_way_id
        next_way_id += 1
        tags = {"highway": highway}
        if sac:
            tags["sac_scale"] = sac
        if ref:
            tags["ref"] = ref
        if name:
            tags["name"] = name
        ways.append((wid, nids, tags))
        return wid

    def to_xml() -> str:
        lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6" generator="crinale-p3-01">']
        for nid, lat, lon in nodes:
            lines.append(f'  <node id="{nid}" lat="{lat:.6f}" lon="{lon:.6f}"/>')
        for wid, nids, tags in ways:
            lines.append(f'  <way id="{wid}">')
            for nid in nids:
                lines.append(f'    <nd ref="{nid}"/>')
            for k, v in tags.items():
                lines.append(f'    <tag k="{k}" v="{v}"/>')
            lines.append("  </way>")
        lines.append("</osm>")
        return "\n".join(lines) + "\n"

    return add_node, add_way, to_xml


def generate_synthetic_region_osm(kind: str) -> tuple[str, list[dict[str, Any]], btg.Bounds, list[QuerySpec]]:
    """Generates deterministic OSM XML, POIs, bounds, and spatial query specs for ``dense`` or ``sparse``."""
    add_node, add_way, to_xml = _osm_builder()
    pois: list[dict[str, Any]] = []
    queries: list[QuerySpec] = []

    if kind == "dense":
        bounds = DENSE_BOUNDS
        rows, cols = 86, 86
        step = 0.00115
        base_lat, base_lon = 46.0010, 13.0010
        grid: list[list[int]] = []
        for r in range(rows):
            row_ids = []
            lat = base_lat + r * step
            for c in range(cols):
                lon = base_lon + c * step
                row_ids.append(add_node(lat, lon))
            grid.append(row_ids)
        for r in range(rows):
            for c in range(cols):
                if c + 1 < cols:
                    surface = "track" if (r + c) % 5 == 0 else "path"
                    add_way([grid[r][c], grid[r][c + 1]], highway=surface, sac="hiking" if surface == "path" else "")
                if r + 1 < rows:
                    add_way([grid[r][c], grid[r + 1][c]], highway="path", sac="mountain_hiking")
                if r + 1 < rows and c + 1 < cols and (r % 3 == 0) and (c % 3 == 0):
                    add_way([grid[r][c], grid[r + 1][c + 1]], highway="path", sac="hiking")

        # Long diagonal edge spanning ~16 grid cells (~3.8 km), with slight bend.
        d1 = add_node(46.0120, 13.0120)
        d2 = add_node(46.0265, 13.0305)
        d3 = add_node(46.0410, 13.0490)
        add_way([d1, d2, d3], ref="L1", name="Long Diagonal Trail")
        # Edge aligned along exact 0.0025 cell boundary (46.0250).
        b1 = add_node(46.0250, 13.0025)
        b2 = add_node(46.0250, 13.0425)
        add_way([b1, b2], ref="B1", name="Cell Boundary Edge")
        # Self-loop edge (> 20 m).
        s0 = grid[40][40]
        s1 = add_node(base_lat + 40 * step + 0.0004, base_lon + 40 * step + 0.0004)
        s2 = add_node(base_lat + 40 * step + 0.0008, base_lon + 40 * step)
        add_way([s0, s1, s2, s0], ref="SL1", name="Self Loop Trail")

        for idx in range(1500):
            r = (idx * 37) % rows
            c = (idx * 53) % cols
            pois.append(
                {
                    "n": f"POI {idx}",
                    "c": "alpine_hut" if idx % 3 == 0 else "peak",
                    "lat": round(base_lat + r * step + 0.0001 * ((idx % 5) - 2), 6),
                    "lon": round(base_lon + c * step + 0.0001 * ((idx % 7) - 3), 6),
                    "e": 1200 + (idx % 900),
                }
            )
        # Ensure POIs right on cell boundary and in overlap strip.
        pois.append({"n": "Boundary POI", "c": "saddle", "lat": 46.025000, "lon": 13.025000, "e": 1500})
        pois.append({"n": "Overlap POI", "c": "alpine_hut", "lat": 46.050000, "lon": 13.095000, "e": 1350})

        queries = [
            QuerySpec("edge_radius", "r15m_interior", 46.0492, 13.0492, 15.0),
            QuerySpec("edge_radius", "r40m_interior", 46.0492, 13.0492, 40.0),
            QuerySpec("edge_radius", "r150m_interior", 46.0492, 13.0492, 150.0),
            QuerySpec("edge_radius", "r500m_interior", 46.0492, 13.0492, 500.0),
            QuerySpec("edge_radius", "r2000m_interior", 46.0492, 13.0492, 2000.0),
            QuerySpec("edge_boundary", "horiz_cell_edge_minus", 46.024999, 13.0225, 25.0),
            QuerySpec("edge_boundary", "horiz_cell_edge_plus", 46.025001, 13.0225, 25.0),
            QuerySpec("edge_boundary", "corner_cell_boundary", 46.025000, 13.025000, 40.0),
            QuerySpec("edge_long", "long_diag_midpoint", 46.0265, 13.0305, 40.0),
            QuerySpec("edge_long", "long_diag_aabb_empty_corner", 46.0405, 13.0125, 15.0),
            QuerySpec("edge_overlap", "overlap_strip_15m", 46.0492, 13.0960, 15.0),
            QuerySpec("edge_overlap", "overlap_strip_40m", 46.0492, 13.0960, 40.0),
            QuerySpec("poi_radius", "poi_40m", 46.0492, 13.0492, 40.0),
            QuerySpec("poi_radius", "poi_150m", 46.0492, 13.0492, 150.0),
            QuerySpec("poi_radius", "poi_500m", 46.0492, 13.0492, 500.0),
            QuerySpec("poi_radius", "poi_2000m", 46.0492, 13.0492, 2000.0),
            QuerySpec("poi_boundary", "poi_cell_corner", 46.025000, 13.025000, 40.0),
            QuerySpec("poi_overlap", "poi_overlap_strip", 46.050000, 13.095000, 150.0),
        ]
        return to_xml(), pois, bounds, queries

    if kind == "sparse":
        bounds = SPARSE_BOUNDS
        # 20 alpine valleys separated by empty ridges, ~4,800 edges with long multi-cell segments.
        corridors = 20
        segments_per_corridor = 120
        for v in range(corridors):
            base_lat = 46.0100 + v * 0.0140
            prev = add_node(base_lat, 13.0100)
            for s in range(1, segments_per_corridor + 1):
                lon = 13.0100 + s * 0.0023
                lat = base_lat + 0.0012 * math.sin(s * 0.35 + v)
                curr = add_node(lat, lon)
                add_way([prev, curr], highway="path", sac="mountain_hiking", ref=f"V{v}")
                prev = curr
            # Add a handful of side junctions linking neighboring valleys.
            if v > 0 and v % 2 == 0:
                for col_s in (20, 60, 100):
                    lon = 13.0100 + col_s * 0.0023
                    n_low = add_node(base_lat - 0.0140, lon)
                    n_high = add_node(base_lat, lon)
                    add_way([n_low, n_high], highway="path", sac="demanding_mountain_hiking")

        # Long curved alpine ridge spanning ~30 cells (~6.9 km).
        ridge_pts = [
            add_node(46.0200 + i * 0.0080, 13.0200 + i * 0.0090 + 0.0015 * math.sin(i))
            for i in range(8)
        ]
        add_way(ridge_pts, ref="R1", name="High Alpine Ridge")
        # Long straight diagonal crossing empty space between valleys (~4.5 km).
        ld1 = add_node(46.0500, 13.0500)
        ld2 = add_node(46.0850, 13.0950)
        add_way([ld1, ld2], ref="LD1", name="Long Valley Connector")
        # Exact cell-boundary trail.
        cb1 = add_node(46.1000, 13.0200)
        cb2 = add_node(46.1000, 13.0800)
        add_way([cb1, cb2], ref="CB1", name="Sparse Boundary Trail")

        for idx in range(400):
            v = idx % corridors
            s = (idx * 17) % segments_per_corridor
            pois.append(
                {
                    "n": f"Alpine POI {idx}",
                    "c": "peak" if idx % 2 == 0 else "alpine_hut",
                    "lat": round(46.0100 + v * 0.0140 + 0.0005 * ((idx % 3) - 1), 6),
                    "lon": round(13.0100 + s * 0.0023, 6),
                    "e": 1800 + (idx % 1200),
                }
            )
        pois.append({"n": "Sparse Boundary POI", "c": "saddle", "lat": 46.100000, "lon": 13.050000, "e": 2400})
        pois.append({"n": "Sparse Overlap POI", "c": "peak", "lat": 46.150000, "lon": 13.288000, "e": 2600})

        queries = [
            QuerySpec("edge_radius", "r15m_valley", 46.1500, 13.1480, 15.0),
            QuerySpec("edge_radius", "r40m_valley", 46.1500, 13.1480, 40.0),
            QuerySpec("edge_radius", "r150m_valley", 46.1500, 13.1480, 150.0),
            QuerySpec("edge_radius", "r500m_valley", 46.1500, 13.1480, 500.0),
            QuerySpec("edge_radius", "r2000m_valley", 46.1500, 13.1480, 2000.0),
            QuerySpec("edge_boundary", "horiz_cell_edge_minus", 46.099999, 13.0500, 25.0),
            QuerySpec("edge_boundary", "horiz_cell_edge_plus", 46.100001, 13.0500, 25.0),
            QuerySpec("edge_boundary", "corner_cell_boundary", 46.100000, 13.050000, 40.0),
            QuerySpec("edge_long", "long_diag_midpoint", 46.0675, 13.0725, 40.0),
            QuerySpec("edge_long", "long_diag_aabb_empty_corner", 46.0840, 13.0510, 40.0),
            QuerySpec("edge_overlap", "overlap_strip_15m", 46.1500, 13.2860, 15.0),
            QuerySpec("edge_overlap", "overlap_strip_40m", 46.1500, 13.2860, 40.0),
            QuerySpec("poi_radius", "poi_40m", 46.1500, 13.1480, 40.0),
            QuerySpec("poi_radius", "poi_150m", 46.1500, 13.1480, 150.0),
            QuerySpec("poi_radius", "poi_500m", 46.1500, 13.1480, 500.0),
            QuerySpec("poi_radius", "poi_2000m", 46.1500, 13.1480, 2000.0),
            QuerySpec("poi_boundary", "poi_cell_corner", 46.100000, 13.050000, 40.0),
            QuerySpec("poi_overlap", "poi_overlap_strip", 46.150000, 13.288000, 150.0),
        ]
        return to_xml(), pois, bounds, queries

    raise ValueError(f"Unsupported synthetic region kind: {kind!r}")


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------


def _time_cold(db_path: Path, fn: Callable[[sqlite3.Connection], Any], iterations: int = 12) -> dict[str, float]:
    times: list[float] = []
    for _ in range(iterations):
        conn = _open_ro(db_path, cache_kib=512)
        try:
            t0 = time.perf_counter()
            fn(conn)
            times.append((time.perf_counter() - t0) * 1000.0)
        finally:
            conn.close()
    return {"p50Ms": round(_percentile(times, 0.50), 3), "p95Ms": round(_percentile(times, 0.95), 3)}


def _time_warm(
    db_path: Path,
    fn: Callable[[sqlite3.Connection], Any],
    warmup: int = 3,
    iterations: int = 25,
) -> dict[str, float]:
    conn = _open_ro(db_path, cache_kib=2000)
    try:
        for _ in range(warmup):
            fn(conn)
        times: list[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            fn(conn)
            times.append((time.perf_counter() - t0) * 1000.0)
    finally:
        conn.close()
    return {"p50Ms": round(_percentile(times, 0.50), 3), "p95Ms": round(_percentile(times, 0.95), 3)}


def _explain(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def benchmark_database(
    label: str,
    legacy_db: Path,
    queries: list[QuerySpec],
    work_dir: Path,
    *,
    build_legacy_ms: float | None = None,
    cold_iterations: int = 10,
    warm_iterations: int = 20,
) -> dict[str, Any]:
    """Benchmarks all adjacency and spatial layouts on a single region graph database."""
    work_dir.mkdir(parents=True, exist_ok=True)
    adj_btree_db = work_dir / f"{label}-adj-btree.sqlite"
    adj_ids_db = work_dir / f"{label}-adj-blocks-ids.sqlite"
    adj_inline_db = work_dir / f"{label}-adj-blocks-inline.sqlite"
    edges_rtree_db = work_dir / f"{label}-edges-rtree.sqlite"
    pois_btree_db = work_dir / f"{label}-pois-btree.sqlite"
    pois_rtree_db = work_dir / f"{label}-pois-rtree.sqlite"
    combined_db = work_dir / f"{label}-selected.sqlite"

    build_ms: dict[str, float] = {}
    if build_legacy_ms is not None:
        build_ms["legacy_unindexed"] = round(build_legacy_ms, 2)
    build_ms["adj_btree"] = round(build_adj_btree_only(legacy_db, adj_btree_db), 2)
    build_ms["adj_blocks_ids"] = round(build_adj_blocks_ids(legacy_db, adj_ids_db), 2)
    build_ms["adj_blocks_inline"] = round(build_adj_blocks_inline(legacy_db, adj_inline_db), 2)
    build_ms["edges_rtree_i32"] = round(build_edges_rtree_i32(legacy_db, edges_rtree_db), 2)
    build_ms["pois_btree"] = round(build_pois_btree_only(legacy_db, pois_btree_db), 2)
    build_ms["pois_rtree_i32"] = round(build_pois_rtree_i32(legacy_db, pois_rtree_db), 2)
    t_comb = time.perf_counter()
    shutil.copy2(adj_btree_db, combined_db)
    with contextlib.closing(sqlite3.connect(combined_db)) as conn:
        conn.execute(f"CREATE INDEX {btg.IDX_POIS_LAT_LON} ON pois (lat_e6, lon_e6)")
        conn.commit()
        conn.execute("VACUUM")
    build_ms["selected_combined"] = round((time.perf_counter() - t_comb) * 1000.0 + build_ms["adj_btree"], 2)

    base_bytes = legacy_db.stat().st_size
    with contextlib.closing(_open_ro(legacy_db)) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        node_count = int(meta["node_count"])
        edge_count = int(meta["edge_count"])
        poi_count = int(meta["poi_count"])
        cell_size_deg = float(meta.get("cell_size_deg", btg.CELL_SIZE_DEG))

    sizes: dict[str, dict[str, Any]] = {}
    for name, path, denom in (
        ("legacy_unindexed", legacy_db, edge_count),
        ("adj_btree", adj_btree_db, edge_count),
        ("adj_blocks_ids", adj_ids_db, edge_count),
        ("adj_blocks_inline", adj_inline_db, edge_count),
        ("edges_rtree_i32", edges_rtree_db, edge_count),
        ("pois_btree", pois_btree_db, max(1, poi_count)),
        ("pois_rtree_i32", pois_rtree_db, max(1, poi_count)),
        ("selected_combined", combined_db, edge_count),
    ):
        size_bytes = path.stat().st_size
        delta = size_bytes - base_bytes
        sizes[name] = {
            "bytes": size_bytes,
            "deltaBytes": delta,
            "deltaBytesPerUnit": round(delta / max(1, denom), 2),
        }

    # Deterministic representative sample nodes (including high-degree and interior nodes).
    sample_node = max(1, node_count // 2)
    batch16 = [max(1, min(node_count, 1 + (i * max(1, node_count // 23)) % node_count)) for i in range(16)]
    batch64 = [max(1, min(node_count, 1 + (i * max(1, node_count // 71)) % node_count)) for i in range(64)]

    # Verify exact incident-edge parity across all 4 adjacency layouts.
    with (
        contextlib.closing(_open_ro(legacy_db)) as c_leg,
        contextlib.closing(_open_ro(adj_btree_db)) as c_bt,
        contextlib.closing(_open_ro(adj_ids_db)) as c_ids,
        contextlib.closing(_open_ro(adj_inline_db)) as c_inl,
    ):
        ref_b16 = batch_topology_sql(c_leg, batch16)
        assert ref_b16 == batch_topology_sql(c_bt, batch16)
        assert ref_b16 == batch_topology_blocks_ids(c_ids, batch16)
        assert ref_b16 == batch_topology_blocks_inline(c_inl, batch16)
        ref_b64 = batch_topology_sql(c_leg, batch64)
        assert ref_b64 == batch_topology_sql(c_bt, batch64)
        assert ref_b64 == batch_topology_blocks_ids(c_ids, batch64)
        assert ref_b64 == batch_topology_blocks_inline(c_inl, batch64)
        ref_bfs = bfs_walk_sql(c_leg, sample_node, 200)
        assert ref_bfs == bfs_walk_sql(c_bt, sample_node, 200)
        assert ref_bfs == bfs_walk_blocks_ids(c_ids, sample_node, 200)
        assert ref_bfs == bfs_walk_blocks_inline(c_inl, sample_node, 200)

        query_plans = {
            "adj_single_ids_legacy": _explain(
                c_leg,
                "SELECT id FROM edges WHERE from_node = ? UNION ALL "
                "SELECT id FROM edges WHERE to_node = ? AND from_node != ?",
                (sample_node, sample_node, sample_node),
            ),
            "adj_single_ids_btree": _explain(
                c_bt,
                "SELECT id FROM edges WHERE from_node = ? UNION ALL "
                "SELECT id FROM edges WHERE to_node = ? AND from_node != ?",
                (sample_node, sample_node, sample_node),
            ),
            "adj_single_topo_btree": _explain(
                c_bt,
                "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
                "FROM edges WHERE from_node = ? UNION ALL "
                "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
                "FROM edges WHERE to_node = ? AND from_node != ?",
                (sample_node, sample_node, sample_node),
            ),
            "adj_blocks_ids": _explain(
                c_ids, "SELECT block_id, payload FROM adj_blocks WHERE block_id IN (0, 1)"
            ),
            "adj_blocks_inline": _explain(
                c_inl, "SELECT block_id, payload FROM adj_blocks_inline WHERE block_id IN (0, 1)"
            ),
            "edge_cells": _explain(c_leg, "SELECT edge_id FROM edge_cells WHERE cell IN (1, 2)"),
        }
    with contextlib.closing(_open_ro(edges_rtree_db)) as c_er:
        query_plans["edges_rtree_i32"] = _explain(
            c_er,
            "SELECT id FROM edges_rtree WHERE min_lat <= ? AND max_lat >= ? AND min_lon <= ? AND max_lon >= ?",
            (46_030_000, 46_020_000, 13_030_000, 13_020_000),
        )
    with (
        contextlib.closing(_open_ro(pois_btree_db)) as c_pb,
        contextlib.closing(_open_ro(pois_rtree_db)) as c_pr,
        contextlib.closing(_open_ro(legacy_db)) as c_leg,
    ):
        query_plans["pois_scan"] = _explain(
            c_leg,
            "SELECT id, lat_e6, lon_e6 FROM pois WHERE lat_e6 BETWEEN ? AND ? AND lon_e6 BETWEEN ? AND ?",
            (46_020_000, 46_030_000, 13_020_000, 13_030_000),
        )
        query_plans["pois_btree"] = _explain(
            c_pb,
            "SELECT id, lat_e6, lon_e6 FROM pois WHERE lat_e6 BETWEEN ? AND ? AND lon_e6 BETWEEN ? AND ?",
            (46_020_000, 46_030_000, 13_020_000, 13_030_000),
        )
        query_plans["pois_rtree_i32"] = _explain(
            c_pr,
            "SELECT p.id, p.lat_e6, p.lon_e6 FROM pois_rtree r JOIN pois p ON p.id = r.id "
            "WHERE r.min_lat <= ? AND r.max_lat >= ? AND r.min_lon <= ? AND r.max_lon >= ?",
            (46_030_000, 46_020_000, 13_030_000, 13_020_000),
        )

    def _bench_pair(path: Path, fn: Callable[[sqlite3.Connection], Any]) -> dict[str, Any]:
        return {
            "cold": _time_cold(path, fn, iterations=cold_iterations),
            "warm": _time_warm(path, fn, iterations=warm_iterations),
        }

    adjacency_bench = {
        "single_ids": {
            "legacy_unindexed": _bench_pair(legacy_db, lambda c: incident_ids_sql(c, sample_node)),
            "adj_btree": _bench_pair(adj_btree_db, lambda c: incident_ids_sql(c, sample_node)),
            "adj_blocks_ids": _bench_pair(
                adj_ids_db,
                lambda c: decode_adj_block_ids(
                    c.execute(
                        "SELECT payload FROM adj_blocks WHERE block_id = ?",
                        ((sample_node - 1) // BLOCK_SIZE,),
                    ).fetchone()[0],
                    (sample_node - 1) % BLOCK_SIZE,
                ),
            ),
            "adj_blocks_inline": _bench_pair(
                adj_inline_db,
                lambda c: decode_adj_block_inline(
                    c.execute(
                        "SELECT payload FROM adj_blocks_inline WHERE block_id = ?",
                        ((sample_node - 1) // BLOCK_SIZE,),
                    ).fetchone()[0],
                    ((sample_node - 1) // BLOCK_SIZE) * BLOCK_SIZE + 1,
                    (sample_node - 1) % BLOCK_SIZE,
                ),
            ),
        },
        "single_topology": {
            "legacy_unindexed": _bench_pair(legacy_db, lambda c: incident_topology_sql(c, sample_node)),
            "adj_btree": _bench_pair(adj_btree_db, lambda c: incident_topology_sql(c, sample_node)),
            "adj_blocks_ids": _bench_pair(adj_ids_db, lambda c: batch_topology_blocks_ids(c, [sample_node])),
            "adj_blocks_inline": _bench_pair(adj_inline_db, lambda c: batch_topology_blocks_inline(c, [sample_node])),
        },
        "batch16_topology": {
            "legacy_unindexed": _bench_pair(legacy_db, lambda c: batch_topology_sql(c, batch16)),
            "adj_btree": _bench_pair(adj_btree_db, lambda c: batch_topology_sql(c, batch16)),
            "adj_blocks_ids": _bench_pair(adj_ids_db, lambda c: batch_topology_blocks_ids(c, batch16)),
            "adj_blocks_inline": _bench_pair(adj_inline_db, lambda c: batch_topology_blocks_inline(c, batch16)),
        },
        "batch64_topology": {
            "legacy_unindexed": _bench_pair(legacy_db, lambda c: batch_topology_sql(c, batch64)),
            "adj_btree": _bench_pair(adj_btree_db, lambda c: batch_topology_sql(c, batch64)),
            "adj_blocks_ids": _bench_pair(adj_ids_db, lambda c: batch_topology_blocks_ids(c, batch64)),
            "adj_blocks_inline": _bench_pair(adj_inline_db, lambda c: batch_topology_blocks_inline(c, batch64)),
        },
        "bfs200_walk": {
            "legacy_unindexed": _bench_pair(legacy_db, lambda c: bfs_walk_sql(c, sample_node, 200)),
            "adj_btree": _bench_pair(adj_btree_db, lambda c: bfs_walk_sql(c, sample_node, 200)),
            "adj_blocks_ids": _bench_pair(adj_ids_db, lambda c: bfs_walk_blocks_ids(c, sample_node, 200)),
            "adj_blocks_inline": _bench_pair(adj_inline_db, lambda c: bfs_walk_blocks_inline(c, sample_node, 200)),
        },
    }

    spatial_results: list[dict[str, Any]] = []
    for q in queries:
        if q.category.startswith("edge_"):
            with contextlib.closing(_open_ro(legacy_db)) as c_leg, contextlib.closing(_open_ro(edges_rtree_db)) as c_er:
                _, truth = exhaustive_edges_within(c_leg, q.lat, q.lon, q.radius_m)
                ec_raw, ec_match = query_edges_edge_cells(c_leg, q.lat, q.lon, q.radius_m, cell_size_deg)
                rt_raw, rt_match = query_edges_rtree(c_er, q.lat, q.lon, q.radius_m)
            if ec_match != truth:
                raise AssertionError(
                    f"[{label}] edge_cells mismatch on {q.name}: "
                    f"missing={sorted(truth - ec_match)}, extra={sorted(ec_match - truth)}"
                )
            if rt_match != truth:
                raise AssertionError(
                    f"[{label}] edges_rtree mismatch on {q.name}: "
                    f"missing={sorted(truth - rt_match)}, extra={sorted(rt_match - truth)}"
                )
            spatial_results.append(
                {
                    "category": q.category,
                    "name": q.name,
                    "radiusM": q.radius_m,
                    "exactMatches": len(truth),
                    "edge_cells": {
                        "rawCandidates": ec_raw,
                        **_bench_pair(legacy_db, lambda c, q=q: query_edges_edge_cells(c, q.lat, q.lon, q.radius_m, cell_size_deg)),
                    },
                    "edges_rtree_i32": {
                        "rawCandidates": rt_raw,
                        **_bench_pair(edges_rtree_db, lambda c, q=q: query_edges_rtree(c, q.lat, q.lon, q.radius_m)),
                    },
                }
            )
        else:
            with (
                contextlib.closing(_open_ro(legacy_db)) as c_leg,
                contextlib.closing(_open_ro(pois_btree_db)) as c_pb,
                contextlib.closing(_open_ro(pois_rtree_db)) as c_pr,
            ):
                _, truth = exhaustive_pois_within(c_leg, q.lat, q.lon, q.radius_m)
                ps_raw, ps_match = query_pois_bbox(c_leg, q.lat, q.lon, q.radius_m)
                pb_raw, pb_match = query_pois_bbox(c_pb, q.lat, q.lon, q.radius_m)
                pr_raw, pr_match = query_pois_rtree(c_pr, q.lat, q.lon, q.radius_m)
            for layout, got in (("pois_scan", ps_match), ("pois_btree", pb_match), ("pois_rtree_i32", pr_match)):
                if got != truth:
                    raise AssertionError(
                        f"[{label}] {layout} mismatch on {q.name}: "
                        f"missing={sorted(truth - got)}, extra={sorted(got - truth)}"
                    )
            spatial_results.append(
                {
                    "category": q.category,
                    "name": q.name,
                    "radiusM": q.radius_m,
                    "exactMatches": len(truth),
                    "pois_scan": {
                        "rawCandidates": ps_raw,
                        **_bench_pair(legacy_db, lambda c, q=q: query_pois_bbox(c, q.lat, q.lon, q.radius_m)),
                    },
                    "pois_btree": {
                        "rawCandidates": pb_raw,
                        **_bench_pair(pois_btree_db, lambda c, q=q: query_pois_bbox(c, q.lat, q.lon, q.radius_m)),
                    },
                    "pois_rtree_i32": {
                        "rawCandidates": pr_raw,
                        **_bench_pair(pois_rtree_db, lambda c, q=q: query_pois_rtree(c, q.lat, q.lon, q.radius_m)),
                    },
                }
            )

    return {
        "label": label,
        "counts": {"nodes": node_count, "edges": edge_count, "pois": poi_count},
        "buildMs": build_ms,
        "sizes": sizes,
        "queryPlans": query_plans,
        "adjacency": adjacency_bench,
        "spatial": spatial_results,
    }


def run_benchmark(
    kinds: list[str],
    *,
    existing_db: Path | None = None,
    cold_iterations: int = 10,
    warm_iterations: int = 20,
) -> dict[str, Any]:
    """Runs synthetic (and optional existing-DB) benchmarks and returns JSON-serializable results."""
    with contextlib.closing(sqlite3.connect(":memory:")) as mem_conn:
        compile_options = [
            r[0]
            for r in mem_conn.execute("PRAGMA compile_options").fetchall()
            if "RTREE" in r[0] or "FTS" in r[0]
        ]
    results: dict[str, Any] = {
        "sqliteVersion": sqlite3.sqlite_version,
        "compileOptions": compile_options,
        "blockSize": BLOCK_SIZE,
        "coldIterations": cold_iterations,
        "warmIterations": warm_iterations,
        "regions": [],
    }
    with tempfile.TemporaryDirectory(prefix="crinale-p3-01-") as tmp:
        tmp_path = Path(tmp)
        for kind in kinds:
            xml, pois, bounds, queries = generate_synthetic_region_osm(kind)
            osm_path = tmp_path / f"{kind}.osm"
            places_path = tmp_path / f"{kind}-places.json"
            legacy_db = tmp_path / f"{kind}-legacy.sqlite"
            osm_path.write_text(xml, encoding="utf-8")
            places_path.write_text(json.dumps(pois), encoding="utf-8")
            t0 = time.perf_counter()
            btg.build_graph(
                osm_path,
                bounds,
                places_path,
                legacy_db,
                _flat_elevation,
                f"bench-{kind}",
                index_adjacency=False,
                index_pois=False,
            )
            legacy_ms = (time.perf_counter() - t0) * 1000.0
            results["regions"].append(
                benchmark_database(
                    kind,
                    legacy_db,
                    queries,
                    tmp_path / f"work-{kind}",
                    build_legacy_ms=legacy_ms,
                    cold_iterations=cold_iterations,
                    warm_iterations=warm_iterations,
                )
            )
        if existing_db is not None:
            cloned = tmp_path / "existing-copy.sqlite"
            shutil.copy2(existing_db, cloned)
            with contextlib.closing(_open_ro(cloned)) as conn:
                row = conn.execute("SELECT lat_e6, lon_e6 FROM nodes ORDER BY id LIMIT 1 OFFSET 100").fetchone()
                if row is None:
                    row = conn.execute("SELECT lat_e6, lon_e6 FROM nodes ORDER BY id LIMIT 1").fetchone()
                lat, lon = row[0] / btg.COORD_SCALE, row[1] / btg.COORD_SCALE
            ext_queries = [
                QuerySpec("edge_radius", f"r{int(r)}m", lat, lon, r) for r in (15.0, 40.0, 150.0, 500.0, 2000.0)
            ] + [
                QuerySpec("poi_radius", f"poi_{int(r)}m", lat, lon, r) for r in (40.0, 150.0, 500.0, 2000.0)
            ]
            results["regions"].append(
                benchmark_database(
                    existing_db.stem,
                    cloned,
                    ext_queries,
                    tmp_path / "work-existing",
                    cold_iterations=cold_iterations,
                    warm_iterations=warm_iterations,
                )
            )
    return results


# ---------------------------------------------------------------------------
# Android query-plan fixture exporter
# ---------------------------------------------------------------------------


def export_query_plan_fixtures(out_dir: Path) -> dict[str, Any]:
    """Exports deterministic SQLite fixtures and manifest JSON for Android query-plan tests."""
    out_dir.mkdir(parents=True, exist_ok=True)
    region_bounds = [
        (FIXTURE_REGION_ID, FIXTURE_REGION_BOUNDS),
        (FIXTURE_NEIGHBOR_ID, FIXTURE_NEIGHBOR_BOUNDS),
    ]

    xml_region = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-p3-01-fixture">
  <!-- Main junction hub (degree 4) -->
  <node id="12000000001" lat="46.010000" lon="13.010000"/>
  <node id="12000000002" lat="46.010000" lon="13.015000"/>
  <node id="12000000003" lat="46.010000" lon="13.005000"/>
  <node id="12000000004" lat="46.014000" lon="13.010000"/>
  <node id="12000000005" lat="46.006000" lon="13.010000"/>
  <!-- Self-loop (> 20 m) attached to hub -->
  <node id="12000000006" lat="46.010500" lon="13.010500"/>
  <node id="12000000007" lat="46.010800" lon="13.010000"/>
  <!-- Exact 0.0025 cell-boundary horizontal trail (lat = 46.005000) -->
  <node id="12000000010" lat="46.005000" lon="13.002500"/>
  <node id="12000000011" lat="46.005000" lon="13.017500"/>
  <!-- Long diagonal trail spanning 8+ cells -->
  <node id="12000000020" lat="46.002000" lon="13.002000"/>
  <node id="12000000021" lat="46.026000" lon="13.024000"/>
  <!-- Overlap cross-region trail into fixture-neighbor -->
  <node id="12000000030" lat="46.020000" lon="13.020000"/>
  <node id="12000000031" lat="46.020000" lon="13.027500"/>
  <node id="12000000032" lat="46.020000" lon="13.035000"/>
  <way id="101"><nd ref="12000000003"/><nd ref="12000000001"/><nd ref="12000000002"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="101"/></way>
  <way id="102"><nd ref="12000000005"/><nd ref="12000000001"/><nd ref="12000000004"/><tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="102"/></way>
  <way id="103"><nd ref="12000000001"/><nd ref="12000000006"/><nd ref="12000000007"/><nd ref="12000000001"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="SL1"/></way>
  <way id="104"><nd ref="12000000010"/><nd ref="12000000011"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="CB1"/></way>
  <way id="105"><nd ref="12000000020"/><nd ref="12000000021"/><tag k="highway" v="path"/><tag k="sac_scale" v="demanding_mountain_hiking"/><tag k="ref" v="LD1"/></way>
  <way id="106"><nd ref="12000000030"/><nd ref="12000000031"/><nd ref="12000000032"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="X1"/></way>
</osm>
"""
    xml_neighbor = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-p3-01-fixture">
  <node id="12000000030" lat="46.020000" lon="13.020000"/>
  <node id="12000000031" lat="46.020000" lon="13.027500"/>
  <node id="12000000032" lat="46.020000" lon="13.035000"/>
  <node id="12000000033" lat="46.020000" lon="13.045000"/>
  <way id="106"><nd ref="12000000030"/><nd ref="12000000031"/><nd ref="12000000032"/><nd ref="12000000033"/><tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="X1"/></way>
</osm>
"""
    pois_region = [
        {"n": "Hub Rifugio", "c": "alpine_hut", "lat": 46.010000, "lon": 13.010000, "e": 1500},
        {"n": "Boundary Saddle", "c": "saddle", "lat": 46.005000, "lon": 13.010000, "e": 1800},
        {"n": "Overlap Peak", "c": "peak", "lat": 46.020000, "lon": 13.027500, "e": 2200},
    ]

    with tempfile.TemporaryDirectory(prefix="crinale-p3-01-fix-") as tmp:
        tmp_path = Path(tmp)
        osm_reg = tmp_path / "region.osm"
        osm_nb = tmp_path / "neighbor.osm"
        places_reg = tmp_path / "places.json"
        osm_reg.write_text(xml_region, encoding="utf-8")
        osm_nb.write_text(xml_neighbor, encoding="utf-8")
        places_reg.write_text(json.dumps(pois_region), encoding="utf-8")

        indexed_path = out_dir / "indexed-region-graph.sqlite"
        neighbor_path = out_dir / "indexed-neighbor-graph.sqlite"
        legacy_path = out_dir / "legacy-unindexed-graph.sqlite"
        rtree_path = out_dir / "rtree-prototype-graph.sqlite"

        btg.build_graph(
            osm_reg,
            FIXTURE_REGION_BOUNDS,
            places_reg,
            indexed_path,
            _flat_elevation,
            FIXTURE_REGION_ID,
            emit_junctions=True,
            region_bounds=region_bounds,
            source_snapshot="fixture:p3-01",
            index_adjacency=True,
            index_pois=True,
        )
        btg.build_graph(
            osm_nb,
            FIXTURE_NEIGHBOR_BOUNDS,
            None,
            neighbor_path,
            _flat_elevation,
            FIXTURE_NEIGHBOR_ID,
            emit_junctions=True,
            region_bounds=region_bounds,
            source_snapshot="fixture:p3-01",
            index_adjacency=True,
            index_pois=True,
        )
        btg.build_graph(
            osm_reg,
            FIXTURE_REGION_BOUNDS,
            places_reg,
            legacy_path,
            _flat_elevation,
            FIXTURE_REGION_ID,
            emit_junctions=False,
            index_adjacency=False,
            index_pois=False,
        )
        # Prototype R*Tree artifact (edges_rtree + pois_rtree on top of indexed-region).
        tmp_er = tmp_path / "with-edges-rtree.sqlite"
        build_edges_rtree_i32(indexed_path, tmp_er)
        build_pois_rtree_i32(tmp_er, rtree_path)

    with contextlib.closing(_open_ro(indexed_path)) as conn:
        hub_node_id = int(
            conn.execute("SELECT id FROM nodes WHERE lat_e6 = 46010000 AND lon_e6 = 13010000").fetchone()[0]
        )
        hub_edges = incident_ids_sql(conn, hub_node_id)
        cb_edges = sorted(exhaustive_edges_within(conn, 46.004999, 13.010000, 25.0)[1])
        ld_mid_edges = sorted(exhaustive_edges_within(conn, 46.014000, 13.013000, 30.0)[1])
        ov_edges = sorted(exhaustive_edges_within(conn, 46.020000, 13.027500, 15.0)[1])
        pois_boundary = sorted(exhaustive_pois_within(conn, 46.005000, 13.010000, 40.0)[1])
        adj_plan = _explain(
            conn,
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
            "FROM edges WHERE from_node = ? UNION ALL "
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
            "FROM edges WHERE to_node = ? AND from_node != ?",
            (hub_node_id, hub_node_id, hub_node_id),
        )
        poi_plan = _explain(
            conn,
            "SELECT id, name, kind, lat_e6, lon_e6, ele, node_id FROM pois "
            "WHERE lat_e6 BETWEEN 46000000 AND 46010000 AND lon_e6 BETWEEN 13000000 AND 13010000",
        )

    files_manifest = {}
    for path in (indexed_path, neighbor_path, legacy_path, rtree_path):
        files_manifest[path.name] = {
            "sizeBytes": path.stat().st_size,
            "sha256": gc.compute_sha256(path),
        }

    manifest = {
        "schemaVersion": btg.SCHEMA_VERSION,
        "fixtureSet": "p3-01-query-plans",
        "regionId": FIXTURE_REGION_ID,
        "neighborRegionId": FIXTURE_NEIGHBOR_ID,
        "files": files_manifest,
        "expectedIndexes": {
            "indexed-region-graph.sqlite": [
                btg.IDX_EDGES_FROM_NODE,
                btg.IDX_EDGES_TO_NODE,
                btg.IDX_POIS_LAT_LON,
                "idx_shared_junctions_node_id",
            ],
            "indexed-neighbor-graph.sqlite": [
                btg.IDX_EDGES_FROM_NODE,
                btg.IDX_EDGES_TO_NODE,
                btg.IDX_POIS_LAT_LON,
                "idx_shared_junctions_node_id",
            ],
            "legacy-unindexed-graph.sqlite": [],
            "rtree-prototype-graph.sqlite": [
                btg.IDX_EDGES_FROM_NODE,
                btg.IDX_EDGES_TO_NODE,
                btg.IDX_POIS_LAT_LON,
                "edges_rtree",
                "pois_rtree",
            ],
        },
        "expectedQueryPlans": {
            "adjacencyUnionAll": adj_plan,
            "poisBoundingBox": poi_plan,
        },
        "referenceQueries": {
            "hubNodeId": hub_node_id,
            "hubIncidentEdgeIds": hub_edges,
            "cellBoundarySnap": {"lat": 46.004999, "lon": 13.010000, "radiusM": 25.0, "expectedEdgeIds": cb_edges},
            "longDiagonalMidpointSnap": {
                "lat": 46.014000,
                "lon": 13.013000,
                "radiusM": 30.0,
                "expectedEdgeIds": ld_mid_edges,
            },
            "overlapBorderSnap": {"lat": 46.020000, "lon": 13.027500, "radiusM": 15.0, "expectedEdgeIds": ov_edges},
            "boundaryPois": {"lat": 46.005000, "lon": 13.010000, "radiusM": 40.0, "expectedPoiIds": pois_boundary},
        },
    }
    (out_dir / "query-plan-fixtures.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _format_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"SQLite version: `{report['sqliteVersion']}`",
        f"Compile options: `{report['compileOptions']}`",
        "",
    ]
    for region in report["regions"]:
        c = region["counts"]
        lines.append(f"## Region `{region['label']}` ({c['nodes']} nodes, {c['edges']} edges, {c['pois']} POIs)")
        lines.append("")
        lines.append("| Layout | Bytes | Delta vs legacy (B) | B / unit | Build ms |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for name, info in region["sizes"].items():
            bms = region["buildMs"].get(name, "—")
            lines.append(
                f"| `{name}` | {info['bytes']:,} | {info['deltaBytes']:+,} | {info['deltaBytesPerUnit']:.2f} | {bms} |"
            )
        lines.append("")
        lines.append("### Adjacency latency (cold / warm p50 / p95 ms)")
        lines.append("")
        lines.append("| Workload | Layout | Cold p50 | Cold p95 | Warm p50 | Warm p95 |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: |")
        for workload, layouts in region["adjacency"].items():
            for layout, timing in layouts.items():
                lines.append(
                    f"| `{workload}` | `{layout}` | {timing['cold']['p50Ms']:.3f} | "
                    f"{timing['cold']['p95Ms']:.3f} | {timing['warm']['p50Ms']:.3f} | "
                    f"{timing['warm']['p95Ms']:.3f} |"
                )
        lines.append("")
        lines.append("### Spatial queries (raw candidates, exact matches, cold/warm p50/p95 ms)")
        lines.append("")
        lines.append("| Query | Exact | Layout | Raw cand | Cold p50 | Cold p95 | Warm p50 | Warm p95 |")
        lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |")
        for entry in region["spatial"]:
            for key in ("edge_cells", "edges_rtree_i32", "pois_scan", "pois_btree", "pois_rtree_i32"):
                if key not in entry:
                    continue
                d = entry[key]
                lines.append(
                    f"| `{entry['name']}` ({entry['radiusM']:g} m) | {entry['exactMatches']} | `{key}` | "
                    f"{d['rawCandidates']} | {d['cold']['p50Ms']:.3f} | {d['cold']['p95Ms']:.3f} | "
                    f"{d['warm']['p50Ms']:.3f} | {d['warm']['p95Ms']:.3f} |"
                )
        lines.append("")
        lines.append("### Query plans")
        lines.append("")
        for key, plan in region["queryPlans"].items():
            lines.append(f"- `{key}`: `{' | '.join(plan)}`")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark P3-01 trail graph indexing and spatial queries")
    sub = parser.add_subparsers(dest="command", required=True)

    bench = sub.add_parser("run-benchmark", help="Run adjacency and spatial layout benchmarks")
    bench.add_argument("--regions", nargs="+", choices=("dense", "sparse"), default=["dense", "sparse"])
    bench.add_argument("--existing-db", type=Path, default=None)
    bench.add_argument("--cold-iterations", type=int, default=10)
    bench.add_argument("--warm-iterations", type=int, default=20)
    bench.add_argument("--format", choices=("json", "markdown"), default="markdown")
    bench.add_argument("--json-out", type=Path, default=None)

    exp = sub.add_parser("export-fixtures", help="Export deterministic Android query-plan fixtures")
    exp.add_argument("--out-dir", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command == "run-benchmark":
        report = run_benchmark(
            args.regions,
            existing_db=args.existing_db,
            cold_iterations=args.cold_iterations,
            warm_iterations=args.warm_iterations,
        )
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2) if args.format == "json" else _format_markdown(report))
        return 0

    manifest = export_query_plan_fixtures(args.out_dir)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
