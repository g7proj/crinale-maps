#!/usr/bin/env python3
"""Repeatable geographic cell generator and manifest validator for worldwide Crinale coverage."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import math
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_terrain as bt  # noqa: E402
from generate_catalog import compute_sha256, terrain_max_zoom  # noqa: E402

CELL_SCHEMA_VERSION = 1
DEFAULT_CELL_SIZE_DEG = 1
MAX_MERCATOR_CELL_LAT = 85
MIN_MERCATOR_CELL_LAT = -85
MAX_CELL_TERRAIN_BYTES = 250 * 1024 * 1024
MAX_CELL_PLACES_BYTES = 10 * 1024 * 1024
CELL_ID_RE = re.compile(r"^cell_[ns](?:0[0-9]|[1-7][0-9]|8[0-5])_[ew](?:0[0-9]{2}|1[0-7][0-9]|180)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_PLACE_KEYS = {"n", "c", "lat", "lon", "e"}
PMTILES_HEADER_BYTES = 127
PMTILES_MAGIC_V3 = b"PMTiles\x03"
PMTILES_COMPRESSION_NONE = 1
PMTILES_COMPRESSION_GZIP = 2
PMTILES_TILE_TYPE_PNG = 2


@dataclass(frozen=True, order=True)
class CellSpec:
    """Degree-aligned geographic coverage cell using half-open [min, max) bounds."""

    cell_id: str
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float


def format_cell_id(lat_floor: int, lon_floor: int) -> str:
    """Formats an integer southwest corner into a canonical cell identifier."""
    if not MIN_MERCATOR_CELL_LAT <= lat_floor < MAX_MERCATOR_CELL_LAT:
        raise ValueError(f"lat_floor out of supported Web Mercator range [-85, 84]: {lat_floor}")
    if not -180 <= lon_floor < 180:
        raise ValueError(f"lon_floor out of range [-180, 179]: {lon_floor}")
    lat_prefix = "n" if lat_floor >= 0 else "s"
    lon_prefix = "e" if lon_floor >= 0 else "w"
    cell_id = f"cell_{lat_prefix}{abs(lat_floor):02d}_{lon_prefix}{abs(lon_floor):03d}"
    if not CELL_ID_RE.match(cell_id):
        raise ValueError(f"Generated invalid cell ID: {cell_id!r}")
    return cell_id


def parse_cell_id(cell_id: str, cell_size_deg: int = DEFAULT_CELL_SIZE_DEG) -> CellSpec:
    """Parses a canonical cell identifier into its geographic [CellSpec]."""
    if not isinstance(cell_id, str) or not CELL_ID_RE.match(cell_id):
        raise ValueError(f"Invalid cell ID: {cell_id!r}")
    if cell_size_deg <= 0 or cell_size_deg > 10:
        raise ValueError(f"Unsupported cell_size_deg: {cell_size_deg}")
    parts = cell_id.split("_")
    lat_sign = 1 if parts[1][0] == "n" else -1
    lon_sign = 1 if parts[2][0] == "e" else -1
    lat_floor = lat_sign * int(parts[1][1:])
    lon_floor = lon_sign * int(parts[2][1:])
    if lat_floor < MIN_MERCATOR_CELL_LAT or lat_floor >= MAX_MERCATOR_CELL_LAT:
        raise ValueError(f"Cell latitude out of Web Mercator bounds: {cell_id}")
    if lon_floor < -180 or lon_floor >= 180:
        raise ValueError(f"Cell longitude out of WGS84 bounds: {cell_id}")
    max_lat = min(MAX_MERCATOR_CELL_LAT, lat_floor + cell_size_deg)
    max_lon = min(180, lon_floor + cell_size_deg)
    return CellSpec(
        cell_id=cell_id,
        min_lon=float(lon_floor),
        min_lat=float(lat_floor),
        max_lon=float(max_lon),
        max_lat=float(max_lat),
    )


def _derive_lon_ranges(min_lon: float, max_lon: float) -> list[tuple[float, float]]:
    if min_lon < max_lon:
        return [(min_lon, max_lon)]
    if min_lon > max_lon:
        # Antimeridian wrap: split cleanly into [min_lon, 180] and [-180, max_lon].
        return [(min_lon, 180.0), (-180.0, max_lon)]
    raise ValueError(f"Degenerate longitude span: min_lon == max_lon == {min_lon}")


def derive_cells_for_bounds(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    *,
    cell_size_deg: int = DEFAULT_CELL_SIZE_DEG,
    buffer_deg: float = 0.0,
) -> list[CellSpec]:
    """Derives unique, deterministic coverage cells covering the requested WGS84 bounds."""
    if not all(math.isfinite(v) for v in (min_lon, min_lat, max_lon, max_lat, buffer_deg)):
        raise ValueError("Bounds and buffer_deg must be finite numbers")
    if buffer_deg < 0.0:
        raise ValueError("buffer_deg must be non-negative")
    if cell_size_deg <= 0 or cell_size_deg > 10:
        raise ValueError(f"Unsupported cell_size_deg: {cell_size_deg}")
    if min_lat >= max_lat or min_lat < -90.0 or max_lat > 90.0:
        raise ValueError(f"Invalid latitude bounds: [{min_lat}, {max_lat}]")
    if not (-180.0 <= min_lon <= 180.0 and -180.0 <= max_lon <= 180.0):
        raise ValueError(f"Invalid longitude bounds: [{min_lon}, {max_lon}]")

    eff_min_lat = max(float(MIN_MERCATOR_CELL_LAT), min_lat - buffer_deg)
    eff_max_lat = min(float(MAX_MERCATOR_CELL_LAT), max_lat + buffer_deg)
    if eff_min_lat >= eff_max_lat:
        return []

    lat_start = int(math.floor(eff_min_lat / cell_size_deg) * cell_size_deg)
    lat_end = int(math.ceil(eff_max_lat / cell_size_deg) * cell_size_deg)

    seen: dict[str, CellSpec] = {}
    for seg_min_lon, seg_max_lon in _derive_lon_ranges(min_lon, max_lon):
        eff_min_lon = max(-180.0, seg_min_lon - buffer_deg)
        eff_max_lon = min(180.0, seg_max_lon + buffer_deg)
        lon_start = int(math.floor(eff_min_lon / cell_size_deg) * cell_size_deg)
        lon_end = int(math.ceil(eff_max_lon / cell_size_deg) * cell_size_deg)
        for lat_floor in range(lat_start, lat_end, cell_size_deg):
            if lat_floor < MIN_MERCATOR_CELL_LAT or lat_floor >= MAX_MERCATOR_CELL_LAT:
                continue
            for lon_floor in range(lon_start, lon_end, cell_size_deg):
                if lon_floor < -180 or lon_floor >= 180:
                    continue
                spec = CellSpec(
                    cell_id=format_cell_id(lat_floor, lon_floor),
                    min_lon=float(lon_floor),
                    min_lat=float(lat_floor),
                    max_lon=float(min(180, lon_floor + cell_size_deg)),
                    max_lat=float(min(MAX_MERCATOR_CELL_LAT, lat_floor + cell_size_deg)),
                )
                seen[spec.cell_id] = spec
    return sorted(seen.values(), key=lambda c: c.cell_id)


def _point_in_half_open_cell(lat: float, lon: float, cell: CellSpec) -> bool:
    lat_ok = cell.min_lat <= lat < cell.max_lat or (cell.max_lat == MAX_MERCATOR_CELL_LAT and lat == cell.max_lat)
    lon_ok = cell.min_lon <= lon < cell.max_lon or (cell.max_lon == 180.0 and lon == cell.max_lon)
    return lat_ok and lon_ok


def partition_places_for_cell(places: Iterable[dict[str, Any]], cell: CellSpec) -> list[dict[str, Any]]:
    """Selects valid places belonging to ``cell`` using half-open borders to avoid duplicates."""
    selected: list[dict[str, Any]] = []
    for raw in places:
        if not isinstance(raw, dict):
            continue
        name = raw.get("n")
        lat = raw.get("lat")
        lon = raw.get("lon")
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            continue
        lat_f = float(lat)
        lon_f = float(lon)
        if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
            continue
        if not _point_in_half_open_cell(lat_f, lon_f, cell):
            continue
        cleaned = {k: v for k, v in raw.items() if k in ALLOWED_PLACE_KEYS}
        cleaned["n"] = name.strip()
        cleaned["c"] = str(cleaned.get("c") or "locality").strip() or "locality"
        cleaned["lat"] = lat_f
        cleaned["lon"] = lon_f
        selected.append(cleaned)
    selected.sort(key=lambda item: (item["n"].casefold(), item["lat"], item["lon"]))
    return selected


def _encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError(f"Varint requires non-negative integer, got {value}")
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _rot(n: int, x: int, y: int, rx: int, ry: int) -> tuple[int, int]:
    if ry == 0:
        if rx == 1:
            x = n - 1 - x
            y = n - 1 - y
        return y, x
    return x, y


def zxy_to_tile_id(z: int, x: int, y: int) -> int:
    """Converts XYZ tile coordinates into a PMTiles v3 Hilbert tile ID."""
    if z == 0:
        return 0
    acc = sum((1 << (2 * level)) for level in range(z))
    n = 1 << z
    tx = x
    ty = y
    d = 0
    s = n >> 1
    while s > 0:
        rx = 1 if (tx & s) > 0 else 0
        ry = 1 if (ty & s) > 0 else 0
        d += s * s * ((3 * rx) ^ ry)
        tx, ty = _rot(s, tx, ty, rx, ry)
        s >>= 1
    return acc + d


def _encode_pmtiles_directory(entries: list[tuple[int, int, int, int]]) -> bytes:
    """Encodes PMTiles v3 directory entries [(tile_id, offset, length, run_length)]."""
    buf = bytearray()
    buf.extend(_encode_varint(len(entries)))
    last_id = 0
    for tile_id, _, _, _ in entries:
        buf.extend(_encode_varint(tile_id - last_id))
        last_id = tile_id
    for _, _, _, run_length in entries:
        buf.extend(_encode_varint(run_length))
    for _, _, length, _ in entries:
        buf.extend(_encode_varint(length))
    prev_offset = 0
    prev_len = 0
    for idx, (_, offset, length, _) in enumerate(entries):
        if idx > 0 and offset == prev_offset + prev_len:
            buf.extend(_encode_varint(0))
        else:
            buf.extend(_encode_varint(offset + 1))
        prev_offset = offset
        prev_len = length
    return gzip.compress(bytes(buf))


def write_terrarium_pmtiles(
    tiles: list[tuple[int, int, int, bytes]],
    *,
    cell: CellSpec,
    min_zoom: int,
    max_zoom: int,
    output_path: Path,
) -> None:
    """Writes a spec-compliant PMTiles v3 Terrarium PNG archive readable by PmtilesTileReader."""
    if not tiles:
        raise ValueError(f"Cannot write empty PMTiles archive for {cell.cell_id}")
    sorted_tiles = sorted(
        ((zxy_to_tile_id(z, x, y), payload) for z, x, y, payload in tiles),
        key=lambda item: item[0],
    )
    dir_entries: list[tuple[int, int, int, int]] = []
    tile_data = bytearray()
    for tile_id, payload in sorted_tiles:
        dir_entries.append((tile_id, len(tile_data), len(payload), 1))
        tile_data.extend(payload)

    root_dir = _encode_pmtiles_directory(dir_entries)
    metadata = gzip.compress(
        json.dumps({"format": "png", "type": "dem", "encoding": "terrarium", "cellId": cell.cell_id}).encode("utf-8")
    )

    root_offset = PMTILES_HEADER_BYTES
    metadata_offset = root_offset + len(root_dir)
    leaf_offset = metadata_offset + len(metadata)
    data_offset = leaf_offset

    header = bytearray(PMTILES_HEADER_BYTES)
    header[:8] = PMTILES_MAGIC_V3
    struct.pack_into(
        "<11Q",
        header,
        8,
        root_offset,
        len(root_dir),
        metadata_offset,
        len(metadata),
        leaf_offset,
        0,
        data_offset,
        len(tile_data),
        len(sorted_tiles),
        len(dir_entries),
        len(sorted_tiles),
    )
    header[96] = 1  # clustered
    header[97] = PMTILES_COMPRESSION_GZIP
    header[98] = PMTILES_COMPRESSION_NONE
    header[99] = PMTILES_TILE_TYPE_PNG
    header[100] = min_zoom
    header[101] = max_zoom
    center_lon = (cell.min_lon + cell.max_lon) / 2.0
    center_lat = (cell.min_lat + cell.max_lat) / 2.0
    struct.pack_into(
        "<4i",
        header,
        102,
        round(cell.min_lon * 1e7),
        round(cell.min_lat * 1e7),
        round(cell.max_lon * 1e7),
        round(cell.max_lat * 1e7),
    )
    header[118] = min_zoom
    struct.pack_into("<2i", header, 119, round(center_lon * 1e7), round(center_lat * 1e7))

    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("wb") as handle:
            handle.write(header)
            handle.write(root_dir)
            handle.write(metadata)
            handle.write(tile_data)
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _render_cell_tiles(
    cell: CellSpec,
    sampler: Callable[[int, int, int], np.ndarray],
    min_zoom: int,
    max_zoom: int,
) -> list[tuple[int, int, int, bytes]]:
    tiles: list[tuple[int, int, int, bytes]] = []
    eps = 1e-6
    for zoom in range(min_zoom, max_zoom + 1):
        x0 = bt.lon_to_tile_x(cell.min_lon, zoom)
        x1 = bt.lon_to_tile_x(cell.max_lon - eps, zoom)
        y0 = bt.lat_to_tile_y(cell.max_lat - eps, zoom)
        y1 = bt.lat_to_tile_y(cell.min_lat, zoom)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                elev = sampler(zoom, x, y)
                rgb = bt.encode_terrarium_rgb(elev)
                buf = io.BytesIO()
                Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
                tiles.append((zoom, x, y, buf.getvalue()))
    return tiles


def _is_valid_existing_cell(
    existing_entry: dict[str, Any] | None,
    cell: CellSpec,
    out_dir: Path,
) -> bool:
    if not existing_entry or existing_entry.get("cellId") != cell.cell_id:
        return False
    if existing_entry.get("schemaVersion") != CELL_SCHEMA_VERSION:
        return False
    terrain_name = Path(urlparse(str(existing_entry.get("terrainUrl", ""))).path).name
    places_name = Path(urlparse(str(existing_entry.get("placesUrl", ""))).path).name
    terrain_path = out_dir / terrain_name
    places_path = out_dir / places_name
    if not (terrain_path.is_file() and places_path.is_file()):
        return False
    try:
        terrain_sha = compute_sha256(terrain_path)
        places_sha = compute_sha256(places_path)
        terrain_max_zoom(terrain_path)
        json.loads(places_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return (
        terrain_sha == existing_entry.get("terrainSha256")
        and places_sha == existing_entry.get("placesSha256")
        and terrain_path.stat().st_size == existing_entry.get("terrainSizeBytes")
        and places_path.stat().st_size == existing_entry.get("placesSizeBytes")
    )


def build_cell_artifacts(
    cell: CellSpec,
    *,
    elevation_sampler: Callable[[int, int, int], np.ndarray],
    places: Iterable[dict[str, Any]],
    out_dir: Path,
    base_url: str,
    min_zoom: int = bt.DEFAULT_MIN_ZOOM,
    max_zoom: int = bt.DEFAULT_MAX_ZOOM,
    existing_entry: dict[str, Any] | None = None,
    force: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Builds or reuses content-addressed terrain and places artifacts for a single cell."""
    if not base_url.startswith("https://"):
        raise ValueError(f"base_url must use HTTPS: {base_url!r}")
    if not force and _is_valid_existing_cell(existing_entry, cell, out_dir):
        return dict(existing_entry or {}), False

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_terrain = out_dir / f".{cell.cell_id}-terrain.pmtiles"
    tiles = _render_cell_tiles(cell, elevation_sampler, min_zoom, max_zoom)
    write_terrarium_pmtiles(tiles, cell=cell, min_zoom=min_zoom, max_zoom=max_zoom, output_path=raw_terrain)
    terrain_sha = compute_sha256(raw_terrain)
    terrain_size = raw_terrain.stat().st_size
    if terrain_size <= 0 or terrain_size > MAX_CELL_TERRAIN_BYTES:
        raw_terrain.unlink(missing_ok=True)
        raise ValueError(f"Cell terrain exceeds bounds ({terrain_size} bytes): {cell.cell_id}")
    terrain_name = f"{cell.cell_id}-terrain-{terrain_sha}.pmtiles"
    raw_terrain.replace(out_dir / terrain_name)

    cell_places = partition_places_for_cell(places, cell)
    places_bytes = json.dumps(cell_places, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(places_bytes) > MAX_CELL_PLACES_BYTES:
        raise ValueError(f"Cell places exceeds bounds ({len(places_bytes)} bytes): {cell.cell_id}")
    places_sha = hashlib.sha256(places_bytes).hexdigest()
    places_name = f"{cell.cell_id}-places-{places_sha}.json"
    places_tmp = out_dir / f".{places_name}.tmp"
    try:
        places_tmp.write_bytes(places_bytes)
        places_tmp.replace(out_dir / places_name)
    finally:
        places_tmp.unlink(missing_ok=True)

    prefix = base_url.rstrip("/")
    entry = {
        "cellId": cell.cell_id,
        "schemaVersion": CELL_SCHEMA_VERSION,
        "bounds": [cell.min_lon, cell.min_lat, cell.max_lon, cell.max_lat],
        "terrainUrl": f"{prefix}/{terrain_name}",
        "terrainSha256": terrain_sha,
        "terrainSizeBytes": terrain_size,
        "terrainMaxZoom": max_zoom,
        "placesUrl": f"{prefix}/{places_name}",
        "placesSha256": places_sha,
        "placesSizeBytes": len(places_bytes),
        "placeCount": len(cell_places),
    }
    return entry, True


def _validate_https_asset_url(url: str, expected_base_url: str | None) -> str:
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError(f"Asset URL must use HTTPS: {url!r}")
    if expected_base_url is not None:
        prefix = expected_base_url.rstrip("/") + "/"
        if not url.startswith(prefix):
            raise ValueError(f"Asset URL outside expected base prefix: {url!r}")
    parsed = urlparse(url)
    name = parsed.path.rsplit("/", 1)[-1]
    if not name or name in {".", ".."} or ".." in name or "/" in name or "\\" in name:
        raise ValueError(f"Unsafe asset filename in URL: {url!r}")
    return name


def validate_cell_manifest(
    manifest: dict[str, Any],
    *,
    artifacts_dir: Path | None = None,
    expected_base_url: str | None = None,
) -> None:
    """Validates a cell coverage manifest and optionally verifies every local artifact on disk."""
    if manifest.get("schemaVersion") != CELL_SCHEMA_VERSION:
        raise ValueError(f"Unsupported manifest schemaVersion: {manifest.get('schemaVersion')}")
    cells = manifest.get("cells")
    if not isinstance(cells, list) or not cells:
        raise ValueError("Manifest must contain a non-empty 'cells' list")

    seen_ids: set[str] = set()
    for entry in cells:
        cell_id = entry.get("cellId")
        spec = parse_cell_id(cell_id)
        if cell_id in seen_ids:
            raise ValueError(f"Duplicate cellId in manifest: {cell_id}")
        seen_ids.add(cell_id)

        bounds = entry.get("bounds")
        expected_bounds = [spec.min_lon, spec.min_lat, spec.max_lon, spec.max_lat]
        if bounds != expected_bounds:
            raise ValueError(f"Bounds mismatch for {cell_id}: {bounds} != {expected_bounds}")

        t_sha = entry.get("terrainSha256", "")
        p_sha = entry.get("placesSha256", "")
        if not SHA256_RE.match(t_sha) or not SHA256_RE.match(p_sha):
            raise ValueError(f"Invalid SHA-256 digest in cell {cell_id}")

        t_size = int(entry.get("terrainSizeBytes", 0))
        p_size = int(entry.get("placesSizeBytes", 0))
        if not 0 < t_size <= MAX_CELL_TERRAIN_BYTES:
            raise ValueError(f"Invalid terrainSizeBytes for {cell_id}: {t_size}")
        if not 0 < p_size <= MAX_CELL_PLACES_BYTES:
            raise ValueError(f"Invalid placesSizeBytes for {cell_id}: {p_size}")

        t_name = _validate_https_asset_url(entry.get("terrainUrl", ""), expected_base_url)
        p_name = _validate_https_asset_url(entry.get("placesUrl", ""), expected_base_url)
        if artifacts_dir is not None:
            _verify_cell_files_on_disk(artifacts_dir, spec, t_name, t_sha, t_size, p_name, p_sha, p_size)


def _verify_cell_files_on_disk(
    artifacts_dir: Path,
    cell: CellSpec,
    terrain_name: str,
    terrain_sha: str,
    terrain_size: int,
    places_name: str,
    places_sha: str,
    places_size: int,
) -> None:
    terrain_path = (artifacts_dir / terrain_name).resolve()
    places_path = (artifacts_dir / places_name).resolve()
    root = artifacts_dir.resolve()
    if terrain_path.parent != root or places_path.parent != root:
        raise ValueError(f"Cell artifact escapes artifacts directory: {cell.cell_id}")
    if terrain_path.stat().st_size != terrain_size or compute_sha256(terrain_path) != terrain_sha:
        raise ValueError(f"Terrain digest or size mismatch for {cell.cell_id}")
    terrain_max_zoom(terrain_path)
    if places_path.stat().st_size != places_size or compute_sha256(places_path) != places_sha:
        raise ValueError(f"Places digest or size mismatch for {cell.cell_id}")
    raw_places = json.loads(places_path.read_text(encoding="utf-8"))
    for place in raw_places:
        if not _point_in_half_open_cell(float(place["lat"]), float(place["lon"]), cell):
            raise ValueError(f"Place outside cell bounds in {cell.cell_id}: {place}")


def compute_pilot_storage_summary(
    areas: list[dict[str, Any]],
    cell_entries: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Summarizes per-area sizes, shared-cell overlap savings, and continent coverage."""
    area_reports: list[dict[str, Any]] = []
    continents: set[str] = set()
    ref_counts: dict[str, int] = {}
    unshared_bytes = 0

    for area in areas:
        continents.add(str(area["continent"]))
        bounds = area["bounds"]
        cells = derive_cells_for_bounds(bounds[0], bounds[1], bounds[2], bounds[3])
        area_bytes = 0
        for cell in cells:
            entry = cell_entries[cell.cell_id]
            size = int(entry["terrainSizeBytes"]) + int(entry["placesSizeBytes"])
            area_bytes += size
            unshared_bytes += size
            ref_counts[cell.cell_id] = ref_counts.get(cell.cell_id, 0) + 1
        area_reports.append({
            "id": area["id"],
            "continent": area["continent"],
            "cellIds": [c.cell_id for c in cells],
            "totalBytes": area_bytes,
        })

    dedup_bytes = sum(
        int(cell_entries[cid]["terrainSizeBytes"]) + int(cell_entries[cid]["placesSizeBytes"])
        for cid in ref_counts
    )
    shared_cells = sorted(cid for cid, count in ref_counts.items() if count > 1)
    return {
        "areaCount": len(areas),
        "continents": sorted(continents),
        "uniqueCellCount": len(ref_counts),
        "sharedCellIds": shared_cells,
        "unsharedTotalBytes": unshared_bytes,
        "deduplicatedTotalBytes": dedup_bytes,
        "savedBytes": unshared_bytes - dedup_bytes,
        "areas": area_reports,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    derive_cmd = sub.add_parser("derive", help="Derive canonical cell IDs for a bounding box")
    derive_cmd.add_argument("--bounds", required=True, help="min_lon,min_lat,max_lon,max_lat")
    derive_cmd.add_argument("--buffer-deg", type=float, default=0.0)

    validate_cmd = sub.add_parser("validate", help="Validate a cell coverage manifest")
    validate_cmd.add_argument("--manifest", type=Path, required=True)
    validate_cmd.add_argument("--artifacts-dir", type=Path)
    validate_cmd.add_argument("--expected-base-url")

    args = parser.parse_args()
    if args.command == "derive":
        min_lon, min_lat, max_lon, max_lat = (float(x.strip()) for x in args.bounds.split(","))
        cells = derive_cells_for_bounds(min_lon, min_lat, max_lon, max_lat, buffer_deg=args.buffer_deg)
        print(json.dumps([c.__dict__ for c in cells], indent=2))
    elif args.command == "validate":
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        validate_cell_manifest(
            manifest,
            artifacts_dir=args.artifacts_dir,
            expected_base_url=args.expected_base_url,
        )
        print(f"Manifest valid: {len(manifest['cells'])} cells")


if __name__ == "__main__":
    main()
