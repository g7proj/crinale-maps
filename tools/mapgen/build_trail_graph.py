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

Non-breaking v1 lookup indexes (enabled by default, disable with ``--no-index-adjacency`` / ``--no-index-pois``):
  idx_edges_from_node ON edges(from_node)
  idx_edges_to_node   ON edges(to_node)
  idx_pois_lat_lon    ON pois(lat_e6, lon_e6)

Optional additive extension (``--emit-junctions``, see ``docs/CROSS_REGION_JUNCTIONS_SPEC.md``):
  junction_coverage(neighbor_region_id, min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6)
  shared_junctions(osm_node_id, node_id, lat_e6, lon_e6) + unique covering index idx_shared_junctions_node_id

``edges.geometry`` BLOB: unsigned LEB128 varints. ``count`` then, per vertex, zigzag deltas of
(lat_e6, lon_e6, ele_m) relative to the previous vertex (the first one relative to 0,0,0).
Direction follows ``from_node`` -> ``to_node``; first/last vertices equal the end nodes.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import heapq
import json
import math
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from array import array
from collections import Counter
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
IDX_EDGES_FROM_NODE = "idx_edges_from_node"
IDX_EDGES_TO_NODE = "idx_edges_to_node"
IDX_POIS_LAT_LON = "idx_pois_lat_lon"
JUNCTION_EXT_VERSION = 1
JUNCTION_OVERLAP_BUFFER_DEG = 0.005
JUNCTION_COMPLETENESS_COMPLETE = "complete"
MAX_JUNCTION_ROWS = 500_000
MAX_JUNCTION_NEIGHBORS = 64
MAX_META_VALUE_LENGTH = 256
MAX_SOURCE_SNAPSHOT_LENGTH = 128
MAX_REGION_ID_LENGTH = 64
MAX_INT64 = (1 << 63) - 1
REGION_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
SOURCE_SNAPSHOT_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,127}$")
DEFAULT_REGIONS_FILE = Path(__file__).resolve().parent / "regions.json"
COORD_SCALE = 1_000_000
CELL_SIZE_DEG = 0.0025
LAT_OFFSET = 90.0
LON_OFFSET = 180.0
CELL_LON_MULTIPLIER = 1_000_000
MIN_COMPONENT_LENGTH_M = 200.0
POI_SNAP_RADIUS_M = 150.0
ELEVATION_SMOOTHING_M = 3.0
SIMPLIFY_TOLERANCE_M = 3.0
MAX_ROAD_DISTANCE_FROM_TRAIL_M = 1000.0
MAX_TRACK_DISTANCE_FROM_TRAIL_M = 2000.0
MAX_GRAPH_BYTES = 60 * 1024 * 1024
EARTH_RADIUS_M = 6371008.8

PATH_HIGHWAYS = {"path", "footway", "bridleway", "steps", "via_ferrata", "pedestrian"}
TRACK_HIGHWAYS = {"track"}
ROAD_HIGHWAYS = {"living_street", "residential", "unclassified", "tertiary"}
WALKABLE_HIGHWAYS = PATH_HIGHWAYS | TRACK_HIGHWAYS | ROAD_HIGHWAYS
BLOCKED_ACCESS = {"private", "no"}
ALLOWED_FOOT = {"yes", "designated", "permissive"}
NON_HIKING_FOOTWAYS = {"sidewalk", "crossing", "traffic_island", "island", "access_aisle"}
PAVED_SURFACES = {
    "asphalt",
    "paved",
    "concrete",
    "concrete:plates",
    "concrete:lanes",
    "paving_stones",
    "sett",
    "cobblestone",
    "metal",
}

Bounds = tuple[float, float, float, float]
BoundsE6 = tuple[int, int, int, int]
ElevationFn = Callable[[float, float], float]


def quantize_bounds_e6(bounds: Bounds) -> BoundsE6:
    """Rounds WGS84 (min_lon, min_lat, max_lon, max_lat) bounds to microdegree integers."""
    if len(bounds) != 4:
        raise ValueError(f"Expected 4 bounds values, got {len(bounds)}")
    min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6 = (round(float(v) * COORD_SCALE) for v in bounds)
    if not (-180_000_000 <= min_lon_e6 < max_lon_e6 <= 180_000_000):
        raise ValueError(f"Invalid longitude bounds (e6): {(min_lon_e6, max_lon_e6)}")
    if not (-90_000_000 <= min_lat_e6 < max_lat_e6 <= 90_000_000):
        raise ValueError(f"Invalid latitude bounds (e6): {(min_lat_e6, max_lat_e6)}")
    return (min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6)


def expand_bounds_e6(bounds_e6: BoundsE6, buffer_e6: int) -> BoundsE6:
    """Expands microdegree bounds symmetrically by ``buffer_e6``."""
    return (
        bounds_e6[0] - buffer_e6,
        bounds_e6[1] - buffer_e6,
        bounds_e6[2] + buffer_e6,
        bounds_e6[3] + buffer_e6,
    )


def bounds_intersect_e6(a: BoundsE6, b: BoundsE6) -> bool:
    """Returns True when two closed microdegree bounding boxes intersect."""
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def intersect_bounds_e6(a: BoundsE6, b: BoundsE6) -> BoundsE6 | None:
    """Returns the closed intersection of two microdegree boxes, or None if disjoint."""
    if not bounds_intersect_e6(a, b):
        return None
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def point_in_bounds_e6(lat_e6: int, lon_e6: int, box: BoundsE6) -> bool:
    """Returns True when a microdegree point lies inside a closed bounding box."""
    return box[0] <= lon_e6 <= box[2] and box[1] <= lat_e6 <= box[3]


def load_region_bounds(regions_file: Path) -> list[tuple[str, Bounds]]:
    """Loads validated (region_id, bounds) pairs from a regions.json configuration file."""
    raw = json.loads(regions_file.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON list in {regions_file}")
    seen: set[str] = set()
    result: list[tuple[str, Bounds]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(f"Expected object entry in {regions_file}")
        region_id = entry.get("id")
        if not isinstance(region_id, str) or not REGION_ID_RE.match(region_id):
            raise ValueError(f"Invalid region id: {region_id!r}")
        if region_id in seen:
            raise ValueError(f"Duplicate region id: {region_id}")
        seen.add(region_id)
        bounds_raw = entry.get("bounds")
        if not isinstance(bounds_raw, list) or len(bounds_raw) != 4:
            raise ValueError(f"Region '{region_id}' must define 4-element bounds")
        bounds = (float(bounds_raw[0]), float(bounds_raw[1]), float(bounds_raw[2]), float(bounds_raw[3]))
        quantize_bounds_e6(bounds)
        result.append((region_id, bounds))
    return result


def derive_overlap_neighbors(
    region_id: str,
    bounds: Bounds,
    all_regions: list[tuple[str, Bounds]],
    buffer_deg: float = JUNCTION_OVERLAP_BUFFER_DEG,
) -> list[tuple[str, BoundsE6]]:
    """Derives sorted symmetric overlap neighbors from the complete region list."""
    if not REGION_ID_RE.match(region_id):
        raise ValueError(f"Invalid region id: {region_id!r}")
    if not math.isfinite(buffer_deg) or buffer_deg <= 0.0:
        raise ValueError(f"Invalid overlap buffer_deg: {buffer_deg!r}")
    buffer_e6 = round(buffer_deg * COORD_SCALE)
    if buffer_e6 <= 0:
        raise ValueError(f"Overlap buffer rounds to non-positive microdegrees: {buffer_deg!r}")
    self_e6 = quantize_bounds_e6(bounds)
    expanded_self = expand_bounds_e6(self_e6, buffer_e6)

    seen: set[str] = set()
    neighbors: list[tuple[str, BoundsE6]] = []
    for other_id, other_bounds in all_regions:
        if not REGION_ID_RE.match(other_id):
            raise ValueError(f"Invalid neighbor region id: {other_id!r}")
        if other_id in seen:
            raise ValueError(f"Duplicate region id in configuration: {other_id}")
        seen.add(other_id)
        other_e6 = quantize_bounds_e6(other_bounds)
        if other_id == region_id:
            if other_e6 != self_e6:
                raise ValueError(f"Bounds mismatch for region '{region_id}': {self_e6} != {other_e6}")
            continue
        if bounds_intersect_e6(expanded_self, other_e6):
            neighbors.append((other_id, other_e6))

    neighbors.sort(key=lambda item: item[0])
    if len(neighbors) > MAX_JUNCTION_NEIGHBORS:
        raise ValueError(f"Region '{region_id}' has {len(neighbors)} neighbors, exceeding {MAX_JUNCTION_NEIGHBORS}")
    return neighbors


def compute_coverage_fingerprint(
    region_id: str,
    self_e6: BoundsE6,
    buffer_e6: int,
    neighbors: list[tuple[str, BoundsE6]],
) -> str:
    """Computes the canonical SHA-256 fingerprint for junction coverage metadata."""
    lines = [
        "crinale-junction-coverage-v1",
        f"self:{region_id}:{self_e6[0]},{self_e6[1]},{self_e6[2]},{self_e6[3]}",
        f"buffer_e6:{buffer_e6}",
    ]
    for neighbor_id, nb_e6 in sorted(neighbors, key=lambda item: item[0]):
        lines.append(f"neighbor:{neighbor_id}:{nb_e6[0]},{nb_e6[1]},{nb_e6[2]},{nb_e6[3]}")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _sha256_file_hex(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_source_snapshot(
    pbf_path: Path,
    osm_timestamp: str,
    explicit_snapshot: str | None = None,
) -> str:
    """Resolves a validated provenance identifier for ``junction_source_snapshot``."""
    if explicit_snapshot is not None:
        cleaned = explicit_snapshot.strip()
        if not SOURCE_SNAPSHOT_RE.match(cleaned):
            raise ValueError(f"Invalid source snapshot: {explicit_snapshot!r}")
        return cleaned
    ts = osm_timestamp.strip().lower()
    if ts:
        candidate = f"osm:{ts}"
        if SOURCE_SNAPSHOT_RE.match(candidate):
            return candidate
    return f"pbf-sha256:{_sha256_file_hex(pbf_path)}"


def find_boundary_straddling_nodes(
    ways: list[dict],
    self_e6: BoundsE6,
    neighbors: list[tuple[str, BoundsE6]],
    buffer_e6: int,
) -> set[int]:
    """Finds OSM node IDs whose consecutive way segments straddle a relevant region boundary.

    Neighbor boundaries promote both endpoints unconditionally. Self-boundary crossings promote
    both endpoints only when the straddling segment intersects an expanded neighbor box, preserving
    symmetry with adjacent regions while leaving unrelated outer edges and isolated regions untouched.
    """
    if not neighbors:
        return set()
    neighbor_boxes = [nb_e6 for _, nb_e6 in neighbors]
    expanded_neighbors = [expand_bounds_e6(nb_e6, buffer_e6) for nb_e6 in neighbor_boxes]
    promoted: set[int] = set()
    for way in ways:
        ids = way["node_ids"]
        coords = way["coords"]
        prev_id = ids[0]
        prev_lat_e6 = round(coords[0][0] * COORD_SCALE)
        prev_lon_e6 = round(coords[0][1] * COORD_SCALE)
        for index in range(1, len(ids)):
            curr_id = ids[index]
            curr_lat_e6 = round(coords[index][0] * COORD_SCALE)
            curr_lon_e6 = round(coords[index][1] * COORD_SCALE)
            straddles = False
            for nb_box in neighbor_boxes:
                if point_in_bounds_e6(prev_lat_e6, prev_lon_e6, nb_box) != point_in_bounds_e6(
                    curr_lat_e6, curr_lon_e6, nb_box
                ):
                    straddles = True
                    break
            if not straddles and point_in_bounds_e6(prev_lat_e6, prev_lon_e6, self_e6) != point_in_bounds_e6(
                curr_lat_e6, curr_lon_e6, self_e6
            ):
                seg_box = (
                    min(prev_lon_e6, curr_lon_e6),
                    min(prev_lat_e6, curr_lat_e6),
                    max(prev_lon_e6, curr_lon_e6),
                    max(prev_lat_e6, curr_lat_e6),
                )
                if any(bounds_intersect_e6(seg_box, exp_box) for exp_box in expanded_neighbors):
                    straddles = True
            if straddles:
                promoted.add(prev_id)
                promoted.add(curr_id)
            prev_id, prev_lat_e6, prev_lon_e6 = curr_id, curr_lat_e6, curr_lon_e6
    return promoted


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


def _is_paved_surface(surface_tag: str) -> bool:
    tokens = {tok.strip() for tok in surface_tag.lower().split(";") if tok.strip()}
    return bool(tokens) and tokens.issubset(PAVED_SURFACES)


def is_walkable(tags, *, in_hiking_relation: bool = False) -> bool:
    highway = tags.get("highway", "").strip()
    if highway not in WALKABLE_HIGHWAYS:
        return False
    if tags.get("area", "") == "yes":
        return False
    if tags.get("indoor", "").strip().lower() == "yes":
        return False
    foot = tags.get("foot", "").strip()
    if foot == "no":
        return False
    access = tags.get("access", "").strip()
    if access in BLOCKED_ACCESS and foot not in ALLOWED_FOOT:
        return False
    if (
        highway == "footway"
        and not in_hiking_relation
        and not tags.get("sac_scale", "").strip()
        and not tags.get("cai_scale", "").strip()
        and tags.get("footway", "").strip() in NON_HIKING_FOOTWAYS
    ):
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
        rel_info = self.rel_by_way.get(w.id)
        if not is_walkable(w.tags, in_hiking_relation=rel_info is not None):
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
        is_urban_non_trail_path = (
            highway == "path"
            and not grade
            and rel_info is None
            and (
                _is_paved_surface(w.tags.get("surface", ""))
                or w.tags.get("lit", "").strip().lower() == "yes"
                or (
                    w.tags.get("bicycle", "").strip().lower() == "designated"
                    and w.tags.get("foot", "").strip().lower() != "designated"
                )
            )
        )
        self.ways.append(
            {
                "node_ids": node_ids,
                "coords": coords,
                "grade": grade,
                "surface": surface_for(highway),
                "ref": ref,
                "name": name,
                "is_trail": bool(grade) or highway == "via_ferrata" or (highway == "path" and not is_urban_non_trail_path),
            }
        )


def is_trail_edge(way: dict) -> bool:
    return bool(way.get("is_trail")) or bool(way["grade"])


def prune_far_roads(
    edges: list,
    max_distance_m: float = MAX_ROAD_DISTANCE_FROM_TRAIL_M,
    max_track_distance_m: float = MAX_TRACK_DISTANCE_FROM_TRAIL_M,
) -> list:
    """Keeps trails plus tracks within ``max_track_distance_m`` and roads within ``max_distance_m``.

    Drops lowland/urban road networks that are useless for hiking and dominate the file size.
    """
    adjacency: dict[int, list[tuple[int, float, bool]]] = {}
    sources: list[int] = []
    for way, a, b, _coords, length, *_ in edges:
        is_track = way.get("surface") == "track"
        adjacency.setdefault(a, []).append((b, length, is_track))
        adjacency.setdefault(b, []).append((a, length, is_track))
        if is_trail_edge(way):
            sources.extend((a, b))
    dist: dict[int, float] = {node: 0.0 for node in sources}
    heap = [(0.0, node) for node in dist]
    heapq.heapify(heap)
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        for neighbor, length, is_track in adjacency.get(node, ()):
            edge_limit = max_track_distance_m if is_track else max_distance_m
            nd = d + length
            if nd <= edge_limit and nd < dist.get(neighbor, math.inf):
                dist[neighbor] = nd
                heapq.heappush(heap, (nd, neighbor))
    kept = []
    for e in edges:
        way, a, b = e[0], e[1], e[2]
        if is_trail_edge(way):
            kept.append(e)
            continue
        limit = max_track_distance_m if way.get("surface") == "track" else max_distance_m
        if dist.get(a, math.inf) <= limit or dist.get(b, math.inf) <= limit:
            kept.append(e)
    return kept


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


def split_ways(ways: list[dict], forced_split_osm_ids: set[int] | None = None):
    """Splits ways at junctions, endpoints, and optional forced OSM node IDs."""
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
            is_forced = forced_split_osm_ids is not None and ids[index] in forced_split_osm_ids
            if index == last or usage[ids[index]] > 1 or is_forced:
                seg_ids = ids[start : index + 1]
                seg_coords = coords[start : index + 1]
                positions[seg_ids[0]] = seg_coords[0]
                positions[seg_ids[-1]] = seg_coords[-1]
                segments.append((way, seg_ids[0], seg_ids[-1], seg_coords))
                start = index
    return positions, segments


def validate_junction_extension(
    conn: sqlite3.Connection,
    expected_region_id: str,
    expected_self_e6: BoundsE6,
    expected_buffer_e6: int,
) -> dict[str, int]:
    """Validates extension v1 metadata, tables, indexes, bounds, FKs, and coordinate consistency."""
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    for key, value in meta.items():
        if len(str(value).encode("utf-8")) > MAX_META_VALUE_LENGTH:
            raise ValueError(f"Meta value for '{key}' exceeds {MAX_META_VALUE_LENGTH} UTF-8 bytes")

    required_keys = (
        "junction_ext_version",
        "junction_source_snapshot",
        "junction_coverage_fingerprint",
        "junction_overlap_buffer_deg",
        "junction_completeness",
        "junction_count",
    )
    for key in required_keys:
        if key not in meta:
            raise ValueError(f"Missing required junction meta key: {key}")

    if meta["junction_ext_version"] != str(JUNCTION_EXT_VERSION):
        raise ValueError(f"Unexpected junction_ext_version: {meta['junction_ext_version']!r}")
    if meta["junction_completeness"] != JUNCTION_COMPLETENESS_COMPLETE:
        raise ValueError(f"Unexpected junction_completeness: {meta['junction_completeness']!r}")
    if not SOURCE_SNAPSHOT_RE.match(meta["junction_source_snapshot"]):
        raise ValueError(f"Invalid junction_source_snapshot: {meta['junction_source_snapshot']!r}")

    try:
        meta_buffer_e6 = round(float(meta["junction_overlap_buffer_deg"]) * COORD_SCALE)
    except ValueError as error:
        raise ValueError(f"Invalid junction_overlap_buffer_deg: {meta['junction_overlap_buffer_deg']!r}") from error
    if meta_buffer_e6 != expected_buffer_e6:
        raise ValueError(f"Overlap buffer mismatch: {meta_buffer_e6} != {expected_buffer_e6}")

    node_count = int(meta["node_count"])
    junction_count = int(meta["junction_count"])
    if junction_count < 0 or junction_count > MAX_JUNCTION_ROWS or junction_count > node_count:
        raise ValueError(f"Invalid junction_count: {junction_count} (node_count={node_count})")

    index_rows = conn.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'shared_junctions'"
    ).fetchall()
    index_names = [row[0] for row in index_rows]
    if index_names != ["idx_shared_junctions_node_id"]:
        raise ValueError(f"Unexpected indexes on shared_junctions: {index_names}")
    indexed_cols = [
        row[2] for row in conn.execute("PRAGMA index_info('idx_shared_junctions_node_id')").fetchall()
    ]
    if indexed_cols != ["node_id"]:
        raise ValueError(f"Unexpected columns in idx_shared_junctions_node_id: {indexed_cols}")

    coverage_rows = conn.execute(
        "SELECT neighbor_region_id, min_lon_e6, min_lat_e6, max_lon_e6, max_lat_e6 FROM junction_coverage"
    ).fetchall()
    if len(coverage_rows) > MAX_JUNCTION_NEIGHBORS:
        raise ValueError(f"junction_coverage has {len(coverage_rows)} rows, exceeding {MAX_JUNCTION_NEIGHBORS}")
    neighbors: list[tuple[str, BoundsE6]] = []
    prev_neighbor: str | None = None
    for nb_id, min_lon, min_lat, max_lon, max_lat in coverage_rows:
        if not REGION_ID_RE.match(nb_id) or nb_id == expected_region_id:
            raise ValueError(f"Invalid neighbor_region_id in junction_coverage: {nb_id!r}")
        if prev_neighbor is not None and nb_id <= prev_neighbor:
            raise ValueError(f"junction_coverage not strictly sorted ascending: {prev_neighbor!r} >= {nb_id!r}")
        prev_neighbor = nb_id
        neighbors.append((nb_id, (min_lon, min_lat, max_lon, max_lat)))

    expected_fp = compute_coverage_fingerprint(expected_region_id, expected_self_e6, expected_buffer_e6, neighbors)
    if meta["junction_coverage_fingerprint"] != expected_fp:
        raise ValueError("junction_coverage_fingerprint mismatch")

    junction_rows = conn.execute(
        "SELECT osm_node_id, node_id, lat_e6, lon_e6 FROM shared_junctions"
    ).fetchall()
    if len(junction_rows) != junction_count:
        raise ValueError(f"junction_count mismatch: meta={junction_count}, rows={len(junction_rows)}")
    prev_osm = 0
    seen_nodes: set[int] = set()
    for osm_id, node_id, lat_e6, lon_e6 in junction_rows:
        if osm_id <= 0 or osm_id > MAX_INT64 or osm_id <= prev_osm:
            raise ValueError(f"Invalid or unsorted osm_node_id in shared_junctions: {osm_id}")
        if node_id < 1 or node_id > node_count or node_id in seen_nodes:
            raise ValueError(f"Invalid or duplicate node_id in shared_junctions: {node_id}")
        node_row = conn.execute("SELECT lat_e6, lon_e6 FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if node_row is None or node_row != (lat_e6, lon_e6):
            raise ValueError(f"Coordinate mismatch for shared_junctions node_id={node_id}")
        prev_osm = osm_id
        seen_nodes.add(node_id)

    fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise ValueError(f"Foreign key violations detected: {fk_errors[:5]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        raise ValueError(f"SQLite integrity check failed: {integrity}")

    return {"junctions": junction_count, "junction_neighbors": len(neighbors)}


def _has_non_partial_index(
    conn: sqlite3.Connection,
    table: str,
    index_name: str,
    expected_columns: tuple[str, ...],
) -> bool:
    """Returns True when ``index_name`` is a non-partial index on ``table`` matching ``expected_columns``."""
    found = False
    for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
        # PRAGMA index_list columns: seq, name, unique, origin, partial
        if row[1] == index_name and int(row[4]) == 0:
            found = True
            break
    if not found:
        return False
    info_rows = sorted(conn.execute(f"PRAGMA index_info('{index_name}')").fetchall(), key=lambda r: int(r[0]))
    cols = [str(row[2]) for row in info_rows]
    return cols == list(expected_columns)


def has_adjacency_indexes(conn: sqlite3.Connection) -> bool:
    """Returns True when both non-partial bidirectional edge adjacency indexes are present."""
    return _has_non_partial_index(conn, "edges", IDX_EDGES_FROM_NODE, ("from_node",)) and _has_non_partial_index(
        conn, "edges", IDX_EDGES_TO_NODE, ("to_node",)
    )


def has_pois_spatial_index(conn: sqlite3.Connection) -> bool:
    """Returns True when the non-partial ``pois(lat_e6, lon_e6)`` spatial lookup index is present."""
    return _has_non_partial_index(conn, "pois", IDX_POIS_LAT_LON, ("lat_e6", "lon_e6"))


def validate_adjacency_indexes(conn: sqlite3.Connection) -> None:
    """Verifies bidirectional adjacency index structure and SQLite query plans without ``ANALYZE``."""
    if not has_adjacency_indexes(conn):
        raise ValueError(f"Missing required adjacency indexes: {IDX_EDGES_FROM_NODE}, {IDX_EDGES_TO_NODE}")

    plan_from = [
        str(row[3])
        for row in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM edges WHERE from_node = 1").fetchall()
    ]
    if not any(f"COVERING INDEX {IDX_EDGES_FROM_NODE}" in detail for detail in plan_from):
        raise ValueError(f"Unexpected query plan for from_node ID lookup: {plan_from}")

    plan_to = [
        str(row[3])
        for row in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM edges WHERE to_node = 1").fetchall()
    ]
    if not any(f"COVERING INDEX {IDX_EDGES_TO_NODE}" in detail for detail in plan_to):
        raise ValueError(f"Unexpected query plan for to_node ID lookup: {plan_to}")

    plan_union = [
        str(row[3])
        for row in conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
            "FROM edges WHERE from_node IN (1, 2) "
            "UNION ALL "
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface "
            "FROM edges WHERE to_node IN (1, 2) AND from_node != to_node"
        ).fetchall()
    ]
    if any("SCAN edges" in detail for detail in plan_union):
        raise ValueError(f"Unexpected full table scan in adjacency UNION ALL plan: {plan_union}")
    if not any(f"INDEX {IDX_EDGES_FROM_NODE}" in detail for detail in plan_union):
        raise ValueError(f"Missing {IDX_EDGES_FROM_NODE} in adjacency UNION ALL plan: {plan_union}")
    if not any(f"INDEX {IDX_EDGES_TO_NODE}" in detail for detail in plan_union):
        raise ValueError(f"Missing {IDX_EDGES_TO_NODE} in adjacency UNION ALL plan: {plan_union}")


def validate_pois_spatial_index(conn: sqlite3.Connection) -> None:
    """Verifies POI spatial index structure and SQLite range query plan without ``ANALYZE``."""
    if not has_pois_spatial_index(conn):
        raise ValueError(f"Missing required POI spatial index: {IDX_POIS_LAT_LON}")

    plan = [
        str(row[3])
        for row in conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id, name, kind, lat_e6, lon_e6, ele, node_id FROM pois "
            "WHERE lat_e6 BETWEEN 46000000 AND 46010000 AND lon_e6 BETWEEN 13000000 AND 13010000"
        ).fetchall()
    ]
    if any("SCAN pois" in detail for detail in plan):
        raise ValueError(f"Unexpected full table scan in POI bounding-box plan: {plan}")
    if not any(f"INDEX {IDX_POIS_LAT_LON}" in detail for detail in plan):
        raise ValueError(f"Missing {IDX_POIS_LAT_LON} in POI bounding-box plan: {plan}")


def build_graph(
    pbf_path: Path,
    bounds: Bounds,
    places_path: Path | None,
    output_path: Path,
    elevation: ElevationFn,
    region_id: str,
    *,
    emit_junctions: bool = False,
    regions_file: Path | None = None,
    region_bounds: list[tuple[str, Bounds]] | None = None,
    source_snapshot: str | None = None,
    generated_at: str | None = None,
    overlap_buffer_deg: float = JUNCTION_OVERLAP_BUFFER_DEG,
    max_graph_bytes: int = MAX_GRAPH_BYTES,
    index_adjacency: bool = True,
    index_pois: bool = True,
) -> dict[str, int]:
    started = time.perf_counter()
    self_e6 = quantize_bounds_e6(bounds)
    buffer_e6 = round(overlap_buffer_deg * COORD_SCALE)
    neighbors: list[tuple[str, BoundsE6]] = []
    overlap_zones_e6: list[BoundsE6] = []

    if emit_junctions:
        all_regions = (
            region_bounds
            if region_bounds is not None
            else load_region_bounds(regions_file or DEFAULT_REGIONS_FILE)
        )
        if region_bounds is None and not any(rid == region_id for rid, _ in all_regions):
            raise ValueError(f"Region '{region_id}' not found in {regions_file or DEFAULT_REGIONS_FILE}")
        neighbors = derive_overlap_neighbors(region_id, bounds, all_regions, buffer_deg=overlap_buffer_deg)
        expanded_self = expand_bounds_e6(self_e6, buffer_e6)
        for _, nb_e6 in neighbors:
            zone = intersect_bounds_e6(expanded_self, expand_bounds_e6(nb_e6, buffer_e6))
            if zone is not None:
                overlap_zones_e6.append(zone)

    rel_collector = RelationCollector()
    rel_collector.apply_file(str(pbf_path), locations=False)
    collector = WayCollector(bounds, rel_collector.rel_by_way)
    collector.apply_file(str(pbf_path), locations=True, idx="flex_mem")

    promoted_osm_ids = (
        find_boundary_straddling_nodes(collector.ways, self_e6, neighbors, buffer_e6)
        if emit_junctions
        else set()
    )
    positions, segments = split_ways(collector.ways, promoted_osm_ids or None)
    node_ids: dict[int, int] = {}
    node_rows: list[tuple[int, int, int, int]] = []
    node_coords: list[tuple[float, float]] = []
    old_to_osm: list[int] = []

    def graph_node(osm_id: int) -> int:
        existing = node_ids.get(osm_id)
        if existing is not None:
            return existing
        lat, lon = positions[osm_id]
        ele = round(elevation(lat, lon))
        new_id = len(node_rows) + 1
        node_ids[osm_id] = new_id
        node_rows.append((new_id, round(lat * COORD_SCALE), round(lon * COORD_SCALE), ele))
        node_coords.append((lat, lon))
        old_to_osm.append(osm_id)
        return new_id

    edges = []
    for way, from_osm, to_osm, coords in segments:
        length = sum(haversine_m(*coords[i - 1], *coords[i]) for i in range(1, len(coords)))
        if from_osm == to_osm and length < 5.0:
            continue
        coords = simplify_polyline(coords)
        eles = [elevation(lat, lon) for lat, lon in coords]
        ascent, descent = ascent_descent(eles)
        vertices = [(round(lat * COORD_SCALE), round(lon * COORD_SCALE), round(e)) for (lat, lon), e in zip(coords, eles)]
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

    osm_timestamp = read_osm_timestamp(pbf_path)
    snapshot = resolve_source_snapshot(pbf_path, osm_timestamp, source_snapshot) if emit_junctions else ""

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
        if emit_junctions:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(
                """
                CREATE TABLE junction_coverage (
                    neighbor_region_id TEXT PRIMARY KEY NOT NULL,
                    min_lon_e6 INTEGER NOT NULL,
                    min_lat_e6 INTEGER NOT NULL,
                    max_lon_e6 INTEGER NOT NULL,
                    max_lat_e6 INTEGER NOT NULL,
                    CHECK (min_lon_e6 >= -180000000 AND max_lon_e6 <= 180000000 AND min_lon_e6 < max_lon_e6),
                    CHECK (min_lat_e6 >= -90000000 AND max_lat_e6 <= 90000000 AND min_lat_e6 < max_lat_e6)
                ) WITHOUT ROWID;
                CREATE TABLE shared_junctions (
                    osm_node_id INTEGER PRIMARY KEY NOT NULL,
                    node_id INTEGER NOT NULL,
                    lat_e6 INTEGER NOT NULL,
                    lon_e6 INTEGER NOT NULL,
                    CHECK (osm_node_id > 0),
                    CHECK (node_id > 0),
                    CHECK (lat_e6 BETWEEN -90000000 AND 90000000),
                    CHECK (lon_e6 BETWEEN -180000000 AND 180000000),
                    FOREIGN KEY (node_id) REFERENCES nodes(id)
                );
                CREATE UNIQUE INDEX idx_shared_junctions_node_id
                    ON shared_junctions (node_id);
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

        surface_counts = Counter(e[0]["surface"] for e in kept)
        counts = {
            "nodes": len(used_nodes),
            "edges": len(kept),
            "pois": poi_count,
            "path_edges": surface_counts.get("path", 0),
            "track_edges": surface_counts.get("track", 0),
            "road_edges": surface_counts.get("road", 0),
        }
        osm_timestamp = read_osm_timestamp(pbf_path)
        resolved_generated_at = generated_at if generated_at is not None else osm_timestamp
        meta = {
            "schema_version": str(SCHEMA_VERSION),
            "region_id": region_id,
            "osm_timestamp": osm_timestamp,
            "generated_at": resolved_generated_at,
            "bbox": ",".join(str(v) for v in bounds),
            "cell_size_deg": str(CELL_SIZE_DEG),
            "node_count": str(counts["nodes"]),
            "edge_count": str(counts["edges"]),
            "poi_count": str(counts["pois"]),
        }

        if emit_junctions:
            conn.executemany(
                "INSERT INTO junction_coverage VALUES (?, ?, ?, ?, ?)",
                [(nb_id, *nb_e6) for nb_id, nb_e6 in neighbors],
            )
            junction_rows: list[tuple[int, int, int, int]] = []
            if neighbors:
                for old in used_nodes:
                    osm_id = old_to_osm[old - 1]
                    row = node_rows[old - 1]
                    lat_e6, lon_e6 = row[1], row[2]
                    if osm_id in promoted_osm_ids or any(
                        point_in_bounds_e6(lat_e6, lon_e6, zone) for zone in overlap_zones_e6
                    ):
                        if not (1 <= osm_id <= MAX_INT64):
                            raise ValueError(f"OSM node ID out of signed 64-bit positive range: {osm_id}")
                        junction_rows.append((osm_id, remap[old], lat_e6, lon_e6))
            if len(junction_rows) > MAX_JUNCTION_ROWS:
                raise ValueError(
                    f"shared_junctions has {len(junction_rows)} rows, exceeding {MAX_JUNCTION_ROWS}"
                )
            junction_rows.sort(key=lambda item: item[0])
            conn.executemany("INSERT INTO shared_junctions VALUES (?, ?, ?, ?)", junction_rows)

            counts["junctions"] = len(junction_rows)
            counts["junction_neighbors"] = len(neighbors)
            meta.update(
                {
                    "junction_ext_version": str(JUNCTION_EXT_VERSION),
                    "junction_source_snapshot": snapshot,
                    "junction_coverage_fingerprint": compute_coverage_fingerprint(
                        region_id, self_e6, buffer_e6, neighbors
                    ),
                    "junction_overlap_buffer_deg": f"{overlap_buffer_deg:g}",
                    "junction_completeness": JUNCTION_COMPLETENESS_COMPLETE,
                    "junction_count": str(len(junction_rows)),
                }
            )

        for key, value in meta.items():
            if len(str(value).encode("utf-8")) > MAX_META_VALUE_LENGTH:
                raise ValueError(f"Meta value for '{key}' exceeds {MAX_META_VALUE_LENGTH} UTF-8 bytes")

        if index_adjacency:
            conn.execute(f"CREATE INDEX {IDX_EDGES_FROM_NODE} ON edges (from_node)")
            conn.execute(f"CREATE INDEX {IDX_EDGES_TO_NODE} ON edges (to_node)")
        if index_pois:
            conn.execute(f"CREATE INDEX {IDX_POIS_LAT_LON} ON pois (lat_e6, lon_e6)")

        conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        if emit_junctions:
            validate_junction_extension(conn, region_id, self_e6, buffer_e6)
        conn.commit()
        conn.execute("VACUUM")
        if index_adjacency:
            validate_adjacency_indexes(conn)
        if index_pois:
            validate_pois_spatial_index(conn)
    finally:
        conn.close()

    size = output_path.stat().st_size
    if size > max_graph_bytes:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"Graph is {size} bytes, above the {max_graph_bytes} byte limit ({counts})")
    elapsed = time.perf_counter() - started
    print(f"Wrote {output_path} ({size / 1_000_000:.2f} MB in {elapsed:.2f}s): {counts}")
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
    parser.add_argument(
        "--emit-junctions",
        action="store_true",
        help="Emit opt-in extension v1 tables (junction_coverage, shared_junctions)",
    )
    parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    parser.add_argument("--source-snapshot", type=str, default=None)
    parser.add_argument(
        "--generated-at",
        type=str,
        default=None,
        help="Optional override for meta.generated_at (defaults to osm_timestamp for deterministic builds)",
    )
    parser.add_argument("--overlap-buffer-deg", type=float, default=JUNCTION_OVERLAP_BUFFER_DEG)
    parser.add_argument("--max-graph-bytes", type=int, default=MAX_GRAPH_BYTES)
    parser.add_argument(
        "--no-index-adjacency",
        action="store_true",
        help="Omit bidirectional edges(from_node)/edges(to_node) B-tree lookup indexes",
    )
    parser.add_argument(
        "--no-index-pois",
        action="store_true",
        help="Omit pois(lat_e6, lon_e6) B-tree spatial lookup index",
    )
    args = parser.parse_args()

    dem = HgtDem(args.dem_cache)
    build_graph(
        pbf_path=args.pbf,
        bounds=parse_bounds(args.bounds),
        places_path=args.places,
        output_path=args.output,
        elevation=dem.elevation,
        region_id=args.region_id,
        emit_junctions=args.emit_junctions,
        regions_file=args.regions_file,
        source_snapshot=args.source_snapshot,
        generated_at=args.generated_at,
        overlap_buffer_deg=args.overlap_buffer_deg,
        max_graph_bytes=args.max_graph_bytes,
        index_adjacency=not args.no_index_adjacency,
        index_pois=not args.no_index_pois,
    )
