#!/usr/bin/env python3
"""Generates Crinale's catalog.json manifest from built .pmtiles/.mbtiles files."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_REGIONS_FILE = Path(__file__).resolve().parent / "regions.json"
GRAPH_SCHEMA_VERSION = 1
TERRAIN_SCHEMA_VERSION = 1
MAX_GRAPH_BYTES = 60 * 1024 * 1024
REGION_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GRAPH_ASSET_RE = re.compile(r"^(?P<region>[a-z0-9_-]+)-graph(?:-(?P<sha>[0-9a-f]{64}))?\.sqlite$")
TERRAIN_ASSET_RE = re.compile(r"^(?P<region>[a-z0-9_-]+)-terrain(?:-(?P<sha>[0-9a-f]{64}))?\.pmtiles$")
CATALOG_ASSET_KEYS = ("downloadUrl", "placesUrl", "graphUrl", "terrainUrl")


def terrain_max_zoom(file_path: Path) -> int:
    """Read the actual maximum terrain zoom from the PMTiles v3 header."""
    with file_path.open("rb") as handle:
        header = handle.read(127)
    if len(header) != 127 or header[:8] != b"PMTiles\x03" or header[99] != 2:
        raise ValueError(f"Invalid Terrarium PMTiles header: {file_path}")
    if not 0 <= header[100] <= header[101] <= 22:
        raise ValueError(f"Invalid terrain zoom range: {file_path}")
    return header[101]


def _load_regions(regions_file: Path) -> list[dict[str, Any]]:
    raw = json.loads(regions_file.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON list in {regions_file}")
    return raw


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_base_map_file(dist_dir: Path, region_id: str, expected_format: str) -> Path | None:
    preferred_ext = ".mbtiles" if expected_format.upper() == "MBTILES" else ".pmtiles"
    fallback_ext = ".pmtiles" if preferred_ext == ".mbtiles" else ".mbtiles"
    for ext in (preferred_ext, fallback_ext):
        candidate = dist_dir / f"{region_id}{ext}"
        if candidate.is_file():
            return candidate
    return None


def content_addressed_graph_name(region_id: str, sha256: str) -> str:
    """Return the immutable content-addressed filename for a trail graph package."""
    if not REGION_ID_RE.match(region_id):
        raise ValueError(f"Invalid region id: {region_id!r}")
    if not SHA256_RE.match(sha256):
        raise ValueError(f"Invalid SHA-256 digest: {sha256!r}")
    return f"{region_id}-graph-{sha256}.sqlite"


def extract_asset_name(url: str, expected_base_url: str | None = None) -> str:
    """Validate an asset URL and return its safe basename."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"Invalid empty asset URL: {url!r}")
    if expected_base_url is not None:
        prefix = expected_base_url.rstrip("/") + "/"
        if not url.startswith(prefix):
            raise ValueError(f"Asset URL {url!r} does not start with expected base URL {prefix!r}")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Expected HTTPS asset URL, got {url!r}")
    name = parsed.path.rsplit("/", 1)[-1]
    if not name or name in {".", ".."} or ".." in name or "/" in name or "\\" in name:
        raise ValueError(f"Unsafe asset filename derived from URL: {url!r}")
    return name


def find_graph_file(dist_dir: Path, region_id: str) -> Path | None:
    """Locate exactly one legacy or content-addressed graph artifact for ``region_id``."""
    matches: list[tuple[Path, str | None]] = []
    if dist_dir.is_dir():
        for candidate in sorted(dist_dir.iterdir()):
            if not candidate.is_file():
                continue
            match = GRAPH_ASSET_RE.match(candidate.name)
            if match and match.group("region") == region_id:
                matches.append((candidate, match.group("sha")))
    if not matches:
        return None
    if len(matches) > 1:
        names = [path.name for path, _ in matches]
        raise ValueError(f"Multiple graph artifacts found for {region_id}: {names}")
    graph_path, expected_sha = matches[0]
    if expected_sha is not None:
        actual_sha = compute_sha256(graph_path)
        if actual_sha != expected_sha:
            raise ValueError(
                f"Graph filename digest mismatch for {graph_path.name}: expected {expected_sha}, got {actual_sha}"
            )
    return graph_path


def _terrain_fields(terrain_file: Path, base_url: str) -> dict[str, Any]:
    return {
        "terrainUrl": f"{base_url}/{terrain_file.name}",
        "terrainSha256": compute_sha256(terrain_file),
        "terrainSizeBytes": terrain_file.stat().st_size,
        "terrainSchemaVersion": TERRAIN_SCHEMA_VERSION,
        "terrainMaxZoom": terrain_max_zoom(terrain_file),
    }


def _graph_fields(
    graph_file: Path,
    region_id: str,
    base_url: str,
    *,
    content_addressed: bool = True,
) -> dict[str, Any]:
    size_bytes = graph_file.stat().st_size
    if size_bytes <= 0 or size_bytes > MAX_GRAPH_BYTES:
        raise ValueError(f"Graph artifact for {region_id} has invalid size {size_bytes} bytes (max {MAX_GRAPH_BYTES})")
    sha256 = compute_sha256(graph_file)
    asset_name = content_addressed_graph_name(region_id, sha256) if content_addressed else f"{region_id}-graph.sqlite"
    return {
        "graphUrl": f"{base_url}/{asset_name}",
        "graphSha256": sha256,
        "graphSizeBytes": size_bytes,
        "graphSchemaVersion": GRAPH_SCHEMA_VERSION,
    }


def compute_obsolete_assets(
    release_assets: list[str],
    new_catalog: list[dict[str, Any]],
    previous_catalog: list[dict[str, Any]] | None = None,
    *,
    retain_previous_graphs: bool = True,
    retain_previous_terrains: bool = True,
) -> list[str]:
    """Return sorted release assets safe to prune after switching to ``new_catalog``.

    Always retains ``catalog.json``, ``catalog-previous.json``, every asset referenced by
    ``new_catalog``, and (by default) previous graph and terrain assets so rollback remains usable.
    """
    if not new_catalog:
        raise ValueError("Cannot compute obsolete assets for an empty catalog")
    keep = {"catalog.json", "catalog-previous.json"}
    for entry in new_catalog:
        for key in CATALOG_ASSET_KEYS:
            url = entry.get(key)
            if url:
                keep.add(extract_asset_name(url))
    if previous_catalog:
        retained_keys: list[str] = []
        if retain_previous_graphs:
            retained_keys.append("graphUrl")
        if retain_previous_terrains:
            retained_keys.append("terrainUrl")
        for entry in previous_catalog:
            for key in retained_keys:
                url = entry.get(key)
                if url:
                    keep.add(extract_asset_name(url))
    return sorted(asset for asset in set(release_assets) if asset not in keep)


def _build_entry_from_dist(
    dist_dir: Path,
    base_url: str,
    meta: dict[str, Any],
    file_path: Path,
    *,
    content_addressed_graphs: bool = True,
) -> dict[str, Any]:
    region_id = meta["id"]
    entry: dict[str, Any] = {
        "id": region_id,
        "displayName": meta["displayName"],
        "macroArea": meta["macroArea"],
        "area": meta["area"],
        "format": meta["format"],
        "downloadUrl": f"{base_url}/{file_path.name}",
        "sha256Checksum": compute_sha256(file_path),
        "estimatedSizeBytes": file_path.stat().st_size,
        "bounds": [float(v) for v in meta["bounds"]],
        "centerLat": float(meta["centerLat"]),
        "centerLon": float(meta["centerLon"]),
    }
    places_file = dist_dir / f"{region_id}-places.json"
    if places_file.is_file():
        entry["placesUrl"] = f"{base_url}/{places_file.name}"
    graph_file = find_graph_file(dist_dir, region_id)
    if graph_file is not None:
        entry.update(_graph_fields(graph_file, region_id, base_url, content_addressed=content_addressed_graphs))
    terrain_file = dist_dir / f"{region_id}-terrain.pmtiles"
    if terrain_file.is_file():
        entry.update(_terrain_fields(terrain_file, base_url))
    return entry


def _refresh_existing_entry(existing: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    refreshed = dict(existing)
    refreshed["id"] = meta["id"]
    refreshed["displayName"] = meta["displayName"]
    refreshed["macroArea"] = meta["macroArea"]
    refreshed["area"] = meta["area"]
    refreshed["bounds"] = [float(v) for v in meta["bounds"]]
    refreshed["centerLat"] = float(meta["centerLat"])
    refreshed["centerLon"] = float(meta["centerLon"])
    return refreshed


def _load_existing_catalog(existing_catalog: Path | None) -> dict[str, dict[str, Any]]:
    if existing_catalog is None or not existing_catalog.is_file():
        return {}
    raw = json.loads(existing_catalog.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            result[item["id"]] = item
    return result


def build_catalog(
    dist_dir: Path,
    base_download_url: str,
    regions_file: Path = DEFAULT_REGIONS_FILE,
    existing_catalog: Path | None = None,
    *,
    content_addressed_graphs: bool = True,
    preserve_untouched: bool = False,
) -> list[dict[str, Any]]:
    """Build the ordered catalog, merging standalone graph or terrain updates into published entries."""
    regions = _load_regions(regions_file)
    existing_by_id = _load_existing_catalog(existing_catalog)
    base_url = base_download_url.rstrip("/")

    region_ids = {meta["id"] for meta in regions}
    for terrain_file in dist_dir.glob("*-terrain.pmtiles"):
        region_id = terrain_file.name.removesuffix("-terrain.pmtiles")
        if region_id not in region_ids and _find_base_map_file(dist_dir, region_id, "PMTILES") is None:
            raise ValueError(f"Unknown terrain-only region: {region_id}")
    if dist_dir.is_dir():
        for candidate in sorted(dist_dir.iterdir()):
            if not candidate.is_file():
                continue
            match = GRAPH_ASSET_RE.match(candidate.name)
            if match:
                region_id = match.group("region")
                if region_id not in region_ids and _find_base_map_file(dist_dir, region_id, "PMTILES") is None:
                    raise ValueError(f"Unknown graph-only region: {region_id}")

    entries: list[dict[str, Any]] = []
    for meta in regions:
        region_id = meta["id"]
        file_path = _find_base_map_file(dist_dir, region_id, meta.get("format", "PMTILES"))
        terrain_file = dist_dir / f"{region_id}-terrain.pmtiles"
        graph_file = find_graph_file(dist_dir, region_id)
        if file_path is not None:
            entries.append(
                _build_entry_from_dist(
                    dist_dir,
                    base_url,
                    meta,
                    file_path,
                    content_addressed_graphs=content_addressed_graphs,
                )
            )
        elif terrain_file.is_file() or graph_file is not None:
            if region_id not in existing_by_id:
                if graph_file is not None and not terrain_file.is_file():
                    raise ValueError(f"Graph-only update requires an existing catalog entry: {region_id}")
                raise ValueError(f"Terrain-only update requires an existing catalog entry: {region_id}")
            entry = dict(existing_by_id[region_id])
            if terrain_file.is_file():
                entry.update(_terrain_fields(terrain_file, base_url))
            if graph_file is not None:
                entry.update(
                    _graph_fields(graph_file, region_id, base_url, content_addressed=content_addressed_graphs)
                )
            entries.append(entry)
        elif region_id in existing_by_id:
            if preserve_untouched:
                entries.append(dict(existing_by_id[region_id]))
            else:
                entries.append(_refresh_existing_entry(existing_by_id[region_id], meta))

    if preserve_untouched:
        present_ids = {entry["id"] for entry in entries}
        missing = sorted(set(existing_by_id) - present_ids)
        if missing:
            raise ValueError(f"Partial catalog update would remove existing regions: {missing}")
    return entries


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build Crinale offline map catalog.json")
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--base-url", type=str, required=True)
    parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    parser.add_argument("--existing-catalog", type=Path, default=None)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--legacy-graph-urls",
        action="store_true",
        help="Emit legacy <region>-graph.sqlite URLs instead of content-addressed filenames",
    )
    parser.add_argument(
        "--preserve-untouched",
        action="store_true",
        help="Keep untouched existing catalog entries verbatim and fail if any existing region would be removed",
    )
    args = parser.parse_args()

    catalog = build_catalog(
        dist_dir=args.dist_dir,
        base_download_url=args.base_url,
        regions_file=args.regions_file,
        existing_catalog=args.existing_catalog,
        content_addressed_graphs=not args.legacy_graph_urls,
        preserve_untouched=args.preserve_untouched,
    )
    args.output.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(catalog)} region(s) to {args.output}")
