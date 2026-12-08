#!/usr/bin/env python3
"""Builds Crinale's offline routable trail graph (``<region>-graph.sqlite``, schema v1) from an OSM PBF.

The graph contains walkable ways (paths, tracks, minor roads) split at junctions. Every vertex gets an
elevation from SRTM HGT tiles so the app can compute ascent/descent without a local DEM.

Schema (read-only for the app):
  meta(key, value)            schema_version, region_id, osm_timestamp, generated_at, bbox, cell_size_deg, counts
  nodes(id, lat_e6, lon_e6, ele)
  edges(id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface, ref, name, geometry)
  edge_cells(cell, edge_id)   spatial grid: cell = lat_idx * 1_000_000 + lon_idx, idx = floor((coord+offset)/cell_size)
  pois(id, name, kind, lat_e6, lon_e6, ele, node_id)

``edges.geometry`` BLOB: unsigned LEB128 varints. ``count`` then, per vertex, zigzag deltas of
(lat_e6, lon_e6, ele_m) relative to the previous vertex (the first one relative to 0,0,0).
Direction follows ``from_node`` -> ``to_node``; first/last vertices equal the end nodes.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import heapq
import sqlite3
import sys
import urllib.error
import urllib.request
from array import array
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import osmium

sys.path.insert(0, str(Path(__file__).resolve().parent))
from extract_hiking_and_places import (  # noqa: E402
    RelationCollector,
    normalize_cai_grade,
    parse_bounds,
    pick_name,
)

SCHEMA_VERSION = 1
CELL_SIZE_DEG = 0.0025
LAT_OFFSET = 90.0
LON_OFFSET = 180.0
CELL_LON_MULTIPLIER = 1_000_000
MIN_COMPONENT_LENGTH_M = 200.0
POI_SNAP_RADIUS_M = 150.0
ELEVATION_SMOOTHING_M = 3.0
SIMPLIFY_TOLERANCE_M = 3.0
MAX_ROAD_DISTANCE_FROM_TRAIL_M = 5000.0
MAX_GRAPH_BYTES = 60 * 1024 * 1024
EARTH_RADIUS_M = 6371008.8

PATH_HIGHWAYS = {"path", "footway", "bridleway", "steps", "via_ferrata", "pedestrian"}
TRACK_HIGHWAYS = {"track"}
ROAD_HIGHWAYS = {"living_street", "residential", "unclassified", "tertiary"}
WALKABLE_HIGHWAYS = PATH_HIGHWAYS | TRACK_HIGHWAYS | ROAD_HIGHWAYS
BLOCKED_ACCESS = {"private", "no"}
ALLOWED_FOOT = {"yes", "designated", "permissive"}

ElevationFn = Callable[[float, float], float]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def zigzag(value: int) -> int:
    return (value << 1) ^ (value >> 63)


def write_varint(out: bytearray, value: int) -> None:
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)


def encode_geometry(vertices: list[tuple[int, int, int]]) -> bytes:
    """Encodes (lat_e6, lon_e6, ele_m) vertices; see module docstring."""
    out = bytearray()
    write_varint(out, len(vertices))
    prev = (0, 0, 0)
    for vertex in vertices:
        for current, previous in zip(vertex, prev):
            write_varint(out, zigzag(current - previous))
        prev = vertex
    return bytes(out)


def decode_geometry(blob: bytes) -> list[tuple[int, int, int]]:
    raw: list[int] = []
    shift = 0
    acc = 0
    for byte in blob:
        acc |= (byte & 0x7F) << shift
        if byte & 0x80:
            shift += 7
        else:
            raw.append(acc)
            acc = 0
            shift = 0
    count = raw[0]
    values = [(v >> 1) ^ -(v & 1) for v in raw[1:]]
    vertices = []
    prev = [0, 0, 0]
    for i in range(count):
        deltas = values[i * 3 : i * 3 + 3]
        prev = [p + d for p, d in zip(prev, deltas)]
        vertices.append((prev[0], prev[1], prev[2]))
    return vertices


def simplify_polyline(points: list[tuple[float, float]], tolerance_m: float = SIMPLIFY_TOLERANCE_M) -> list[tuple[float, float]]:
    """Douglas-Peucker on a local equirectangular projection; end points are always kept."""
    if len(points) <= 2:
        return points
    lat0 = math.radians(points[0][0])
    scale_lon = math.cos(lat0) * 111_320.0
    xy = [(lon * scale_lon, lat * 110_540.0) for lat, lon in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        (x1, y1), (x2, y2) = xy[first], xy[last]
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy)
        best, best_index = -1.0, -1
        for index in range(first + 1, last):
            x, y = xy[index]
            if norm == 0.0:
                dist = math.hypot(x - x1, y - y1)
            else:
                dist = abs(dy * (x - x1) - dx * (y - y1)) / norm
            if dist > best:
                best, best_index = dist, index
        if best > tolerance_m:
            keep[best_index] = True
            stack.append((first, best_index))
            stack.append((best_index, last))
    return [point for point, flag in zip(points, keep) if flag]


def ascent_descent(elevations: list[float], threshold: float = ELEVATION_SMOOTHING_M) -> tuple[float, float]:
    if not elevations:
        return 0.0, 0.0
    reference = elevations[0]
    ascent = descent = 0.0
    for value in elevations[1:]:
        if value - reference >= threshold:
            ascent += value - reference
            reference = value
        elif reference - value >= threshold:
            descent += reference - value
            reference = value
    return ascent, descent


class HgtDem:
    """SRTM HGT elevation lookup with bilinear interpolation (AWS Terrain Tiles `skadi` layout)."""

    URL = "https://elevation-tiles-prod.s3.amazonaws.com/skadi/{lat_dir}/{name}.hgt.gz"
    VOID = -32768

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.tiles: dict[str, tuple[int, array] | None] = {}

    @staticmethod
    def tile_name(lat_floor: int, lon_floor: int) -> str:
        return f"{'N' if lat_floor >= 0 else 'S'}{abs(lat_floor):02d}{'E' if lon_floor >= 0 else 'W'}{abs(lon_floor):03d}"

    def _load(self, name: str) -> tuple[int, array] | None:
        if name in self.tiles:
            return self.tiles[name]
        raw_path = self.cache_dir / f"{name}.hgt"
        if not raw_path.is_file():
            url = self.URL.format(lat_dir=name[:3], name=name)
            try:
                with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - fixed https host
                    data = gzip.decompress(response.read())
            except urllib.error.HTTPError as error:
                if error.code in (403, 404):
                    self.tiles[name] = None  # no tile: open sea
                    return None
                raise
            raw_path.write_bytes(data)
        data = raw_path.read_bytes()
        side = math.isqrt(len(data) // 2)
        if side * side * 2 != len(data) or side not in (1201, 3601):
            raise ValueError(f"Unexpected HGT size for {name}: {len(data)} bytes")
        samples = array("h")
        samples.frombytes(data)
        if sys.byteorder == "little":
            samples.byteswap()
        self.tiles[name] = (side, samples)
        return self.tiles[name]

    def elevation(self, lat: float, lon: float) -> float:
        lat_floor, lon_floor = math.floor(lat), math.floor(lon)
        tile = self._load(self.tile_name(lat_floor, lon_floor))
        if tile is None:
            return 0.0
        side, samples = tile
        row_f = (lat_floor + 1 - lat) * (side - 1)
        col_f = (lon - lon_floor) * (side - 1)
        r0, c0 = min(int(row_f), side - 2), min(int(col_f), side - 2)
        fr, fc = row_f - r0, col_f - c0
        corners = [
            samples[r0 * side + c0],
            samples[r0 * side + c0 + 1],
            samples[(r0 + 1) * side + c0],
            samples[(r0 + 1) * side + c0 + 1],
        ]
        valid = [v for v in corners if v != self.VOID]
        if not valid:
            return 0.0
        fallback = sum(valid) / len(valid)
        h00, h01, h10, h11 = [fallback if v == self.VOID else v for v in corners]
        top = h00 * (1 - fc) + h01 * fc
        bottom = h10 * (1 - fc) + h11 * fc
        return top * (1 - fr) + bottom * fr


def surface_for(highway: str) -> str:
    if highway in PATH_HIGHWAYS:
        return "path"
    if highway in TRACK_HIGHWAYS:
        return "track"
    return "road"


def is_walkable(tags) -> bool:
    highway = tags.get("highway", "").strip()
    if highway not in WALKABLE_HIGHWAYS:
        return False
    if tags.get("area", "") == "yes":
        return False
    foot = tags.get("foot", "").strip()
    if foot == "no":
        return False
    access = tags.get("access", "").strip()
    if access in BLOCKED_ACCESS and foot not in ALLOWED_FOOT:
        return False
    return True


class WayCollector(osmium.SimpleHandler):
    """Pass 2: collects walkable ways (with node locations) that touch the bounds."""

    def __init__(self, bounds: tuple[float, float, float, float], rel_by_way: dict[int, dict[str, str]]) -> None:
        super().__init__()
        self.bounds = bounds
        self.rel_by_way = rel_by_way
        self.ways: list[dict] = []

    def way(self, w) -> None:
        if not is_walkable(w.tags):
            return
        node_ids: list[int] = []
        coords: list[tuple[float, float]] = []
        for node_ref in w.nodes:
            try:
                if node_ref.location.valid():
                    node_ids.append(node_ref.ref)
                    coords.append((node_ref.location.lat, node_ref.location.lon))
            except osmium.InvalidLocationError:
                continue
        if len(coords) < 2:
            return
        min_lon, min_lat, max_lon, max_lat = self.bounds
        if not any(min_lon <= lon <= max_lon and min_lat <= lat <= max_lat for lat, lon in coords):
            return

        highway = w.tags.get("highway", "").strip()
        rel_info = self.rel_by_way.get(w.id)
        grade = normalize_cai_grade(
            cai_scale=w.tags.get("cai_scale", "").strip(),
            sac_scale=w.tags.get("sac_scale", "").strip(),
            highway=highway,
            via_ferrata_scale=w.tags.get("via_ferrata_scale", "").strip(),
            route_type=None,
        ) or (rel_info.get("grade", "") if rel_info else "")
        ref = w.tags.get("ref", "").strip() or (rel_info["ref"] if rel_info else "")
        name = pick_name(w.tags) or (rel_info["name"] if rel_info else "")
        if not grade and rel_info is not None and ref:
            grade = "UNKNOWN"
        self.ways.append(
            {
                "node_ids": node_ids,
                "coords": coords,
                "grade": grade,
                "surface": surface_for(highway),
                "ref": ref,
                "name": name,
                "is_trail": bool(grade) or highway in {"path", "via_ferrata"},
            }
        )


def is_trail_edge(way: dict) -> bool:
    return bool(way.get("is_trail")) or bool(way["grade"])


def prune_far_roads(edges: list, max_distance_m: float = MAX_ROAD_DISTANCE_FROM_TRAIL_M) -> list:
    """Keeps trails plus tracks/roads within ``max_distance_m`` (network distance) of a trail.

    Drops lowland/urban road networks that are useless for hiking and dominate the file size.
    """
    adjacency: dict[int, list[tuple[int, float]]] = {}
    sources: list[int] = []
    for way, a, b, _coords, length, *_ in edges:
        adjacency.setdefault(a, []).append((b, length))
        adjacency.setdefault(b, []).append((a, length))
        if is_trail_edge(way):
            sources.extend((a, b))
    dist: dict[int, float] = {node: 0.0 for node in sources}
    heap = [(0.0, node) for node in dist]
    heapq.heapify(heap)
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        for neighbor, length in adjacency.get(node, ()):
            nd = d + length
            if nd <= max_distance_m and nd < dist.get(neighbor, math.inf):
                dist[neighbor] = nd
                heapq.heappush(heap, (nd, neighbor))
    return [e for e in edges if is_trail_edge(e[0]) or e[1] in dist or e[2] in dist]


class UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def cell_index(lat: float, lon: float) -> tuple[int, int]:
    return int((lat + LAT_OFFSET) // CELL_SIZE_DEG), int((lon + LON_OFFSET) // CELL_SIZE_DEG)


def cell_key(lat_idx: int, lon_idx: int) -> int:
    return lat_idx * CELL_LON_MULTIPLIER + lon_idx


def cells_for_polyline(points: list[tuple[float, float]]) -> set[int]:
    """All grid cells touched by a polyline (segments are sampled at ~half a cell)."""
    cells: set[int] = set()
    for index, (lat, lon) in enumerate(points):
        cells.add(cell_key(*cell_index(lat, lon)))
        if index == 0:
            continue
        plat, plon = points[index - 1]
        span = max(abs(lat - plat), abs(lon - plon))
        steps = int(span / (CELL_SIZE_DEG / 2)) + 1
        for step in range(1, steps):
            fraction = step / steps
            cells.add(cell_key(*cell_index(plat + (lat - plat) * fraction, plon + (lon - plon) * fraction)))
    return cells


def split_ways(ways: list[dict]):
    """Splits ways at junctions/endpoints. Returns (osm_id -> (lat, lon), segments)."""
    usage: Counter[int] = Counter()
    for way in ways:
        usage.update(way["node_ids"])
    positions: dict[int, tuple[float, float]] = {}
    segments = []
    for way in ways:
        ids, coords = way["node_ids"], way["coords"]
        last = len(ids) - 1
        start = 0
        for index in range(1, last + 1):
            if index == last or usage[ids[index]] > 1:
                seg_ids = ids[start : index + 1]
                seg_coords = coords[start : index + 1]
                positions[seg_ids[0]] = seg_coords[0]
                positions[seg_ids[-1]] = seg_coords[-1]
                segments.append((way, seg_ids[0], seg_ids[-1], seg_coords))
                start = index
    return positions, segments


def build_graph(
    pbf_path: Path,
    bounds: tuple[float, float, float, float],
    places_path: Path | None,
    output_path: Path,
    elevation: ElevationFn,
    region_id: str,
) -> dict[str, int]:
    rel_collector = RelationCollector()
    rel_collector.apply_file(str(pbf_path), locations=False)
    collector = WayCollector(bounds, rel_collector.rel_by_way)
    collector.apply_file(str(pbf_path), locations=True, idx="flex_mem")

    positions, segments = split_ways(collector.ways)
    node_ids: dict[int, int] = {}
    node_rows: list[tuple[int, int, int, int]] = []
    node_coords: list[tuple[float, float]] = []

    def graph_node(osm_id: int) -> int:
        existing = node_ids.get(osm_id)
        if existing is not None:
            return existing
        lat, lon = positions[osm_id]
        ele = round(elevation(lat, lon))
        new_id = len(node_rows) + 1
        node_ids[osm_id] = new_id
        node_rows.append((new_id, round(lat * 1e6), round(lon * 1e6), ele))
        node_coords.append((lat, lon))
        return new_id

    edges = []
    for way, from_osm, to_osm, coords in segments:
        length = sum(haversine_m(*coords[i - 1], *coords[i]) for i in range(1, len(coords)))
        if from_osm == to_osm and length < 5.0:
            continue
        coords = simplify_polyline(coords)
        eles = [elevation(lat, lon) for lat, lon in coords]
        ascent, descent = ascent_descent(eles)
        vertices = [(round(lat * 1e6), round(lon * 1e6), round(e)) for (lat, lon), e in zip(coords, eles)]
        edges.append((way, graph_node(from_osm), graph_node(to_osm), coords, length, ascent, descent, vertices))

    edges = prune_far_roads(edges)

    # Drop tiny disconnected islands.
    union = UnionFind(len(node_rows) + 1)
    for _, a, b, *_ in edges:
        union.union(a, b)
    component_length: Counter[int] = Counter()
    for _, a, _b, _c, length, *_ in edges:
        component_length[union.find(a)] += length
    kept = [e for e in edges if component_length[union.find(e[1])] >= MIN_COMPONENT_LENGTH_M]
    used_nodes = sorted({e[1] for e in kept} | {e[2] for e in kept})
    remap = {old: new for new, old in enumerate(used_nodes, start=1)}

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()
    conn = sqlite3.connect(output_path)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE nodes (id INTEGER PRIMARY KEY, lat_e6 INTEGER NOT NULL, lon_e6 INTEGER NOT NULL, ele INTEGER NOT NULL);
            CREATE TABLE edges (
                id INTEGER PRIMARY KEY, from_node INTEGER NOT NULL, to_node INTEGER NOT NULL,
                length_m REAL NOT NULL, ascent_m REAL NOT NULL, descent_m REAL NOT NULL,
                grade TEXT NOT NULL, surface TEXT NOT NULL, ref TEXT NOT NULL, name TEXT NOT NULL,
                geometry BLOB NOT NULL);
            CREATE TABLE edge_cells (cell INTEGER NOT NULL, edge_id INTEGER NOT NULL, PRIMARY KEY (cell, edge_id)) WITHOUT ROWID;
            CREATE TABLE pois (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                lat_e6 INTEGER NOT NULL, lon_e6 INTEGER NOT NULL, ele INTEGER, node_id INTEGER);
            """
        )
        kept_node_coords = {}
        for old in used_nodes:
            row = node_rows[old - 1]
            conn.execute("INSERT INTO nodes VALUES (?, ?, ?, ?)", (remap[old], row[1], row[2], row[3]))
            kept_node_coords[remap[old]] = node_coords[old - 1]

        cell_rows = []
        for edge_id, (way, a, b, coords, length, ascent, descent, vertices) in enumerate(kept, start=1):
            conn.execute(
                "INSERT INTO edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    edge_id,
                    remap[a],
                    remap[b],
                    round(length, 1),
                    round(ascent, 1),
                    round(descent, 1),
                    way["grade"],
                    way["surface"],
                    way["ref"],
                    way["name"],
                    encode_geometry(vertices),
                ),
            )
            cell_rows.extend((cell, edge_id) for cell in cells_for_polyline(coords))
        conn.executemany("INSERT OR IGNORE INTO edge_cells VALUES (?, ?)", sorted(cell_rows))

        poi_count = insert_pois(conn, places_path, kept_node_coords, elevation)

        counts = {"nodes": len(used_nodes), "edges": len(kept), "pois": poi_count}
        meta = {
            "schema_version": str(SCHEMA_VERSION),
            "region_id": region_id,
            "osm_timestamp": read_osm_timestamp(pbf_path),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bbox": ",".join(str(v) for v in bounds),
            "cell_size_deg": str(CELL_SIZE_DEG),
            "node_count": str(counts["nodes"]),
            "edge_count": str(counts["edges"]),
            "poi_count": str(counts["pois"]),
        }
        conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()

    size = output_path.stat().st_size
    if size > MAX_GRAPH_BYTES:
        raise RuntimeError(f"Graph is {size} bytes, above the {MAX_GRAPH_BYTES} byte limit")
    print(f"Wrote {output_path} ({size / 1_000_000:.1f} MB): {counts}")
    return counts


def read_osm_timestamp(pbf_path: Path) -> str:
    try:
        with osmium.io.Reader(str(pbf_path)) as reader:
            return str(reader.header().get("osmosis_replication_timestamp") or "")
    except Exception:  # noqa: BLE001 - metadata only, never fail the build
        return ""


def insert_pois(
    conn: sqlite3.Connection,
    places_path: Path | None,
    node_coords: dict[int, tuple[float, float]],
    elevation: ElevationFn,
) -> int:
    if places_path is None or not places_path.is_file():
        return 0
    places = json.loads(places_path.read_text(encoding="utf-8"))
    grid: dict[tuple[int, int], list[int]] = {}
    for node_id, (lat, lon) in node_coords.items():
        grid.setdefault(cell_index(lat, lon), []).append(node_id)
    count = 0
    for place in places:
        lat, lon = float(place["lat"]), float(place["lon"])
        lat_idx, lon_idx = cell_index(lat, lon)
        best, best_dist = None, POI_SNAP_RADIUS_M
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for node_id in grid.get((lat_idx + di, lon_idx + dj), ()):
                    nlat, nlon = node_coords[node_id]
                    dist = haversine_m(lat, lon, nlat, nlon)
                    if dist <= best_dist:
                        best, best_dist = node_id, dist
        ele = place.get("e")
        if ele is None:
            ele = round(elevation(lat, lon))
        count += 1
        conn.execute(
            "INSERT INTO pois (name, kind, lat_e6, lon_e6, ele, node_id) VALUES (?, ?, ?, ?, ?, ?)",
            (place["n"], place["c"], round(lat * 1e6), round(lon * 1e6), ele, best),
        )
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build Crinale offline trail graph from OSM PBF")
    parser.add_argument("--pbf", type=Path, required=True)
    parser.add_argument("--bounds", type=str, required=True)
    parser.add_argument("--region-id", type=str, required=True)
    parser.add_argument("--places", type=Path, default=None, help="<region>-places.json used for POIs")
    parser.add_argument("--dem-cache", type=Path, default=Path("work/dem"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    dem = HgtDem(args.dem_cache)
    build_graph(
        pbf_path=args.pbf,
        bounds=parse_bounds(args.bounds),
        places_path=args.places,
        output_path=args.output,
        elevation=dem.elevation,
        region_id=args.region_id,
    )
