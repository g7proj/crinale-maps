#!/usr/bin/env python3
"""Prepares a clipped, optionally merged and deduplicated OSM PBF extract for a region."""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import osmium

DEFAULT_REGIONS_FILE = Path(__file__).resolve().parent / "regions.json"
DEFAULT_PAD_DEG = 0.15
GEOFABRIK_BASE_URL = "https://download.geofabrik.de/europe"
REGION_ID_RE = re.compile(r"^[a-z0-9_-]+$")
SOURCE_RE = re.compile(r"^[a-z0-9/_-]+$")


def load_regions(regions_file: Path = DEFAULT_REGIONS_FILE) -> list[dict[str, Any]]:
    """Loads and validates region definitions from ``regions_file``."""
    raw = json.loads(regions_file.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON list in {regions_file}")

    seen_ids: set[str] = set()
    regions: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(f"Expected object entry in {regions_file}")
        region_id = entry.get("id")
        if not isinstance(region_id, str) or not REGION_ID_RE.match(region_id):
            raise ValueError(f"Invalid region id: {region_id!r}")
        if region_id in seen_ids:
            raise ValueError(f"Duplicate region id: {region_id}")
        seen_ids.add(region_id)

        bounds = entry.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            raise ValueError(f"Region '{region_id}' must define 4-element bounds")
        min_lon, min_lat, max_lon, max_lat = [float(v) for v in bounds]
        if not (-180.0 <= min_lon < max_lon <= 180.0 and -90.0 <= min_lat < max_lat <= 90.0):
            raise ValueError(f"Region '{region_id}' has invalid bounds: {bounds}")

        sources = entry.get("pbfSources")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"Region '{region_id}' must define non-empty pbfSources")
        for source in sources:
            if not isinstance(source, str) or not SOURCE_RE.match(source) or ".." in source:
                raise ValueError(f"Region '{region_id}' has invalid pbfSource: {source!r}")

        regions.append(entry)
    return regions


def get_region(regions_file: Path, region_id: str) -> dict[str, Any]:
    """Returns the validated metadata dictionary for ``region_id``."""
    for entry in load_regions(regions_file):
        if entry["id"] == region_id:
            return entry
    raise KeyError(f"Unknown region id: {region_id}")


def pad_bounds(bounds: list[float] | tuple[float, float, float, float], pad_deg: float = DEFAULT_PAD_DEG) -> tuple[float, float, float, float]:
    """Expands [min_lon, min_lat, max_lon, max_lat] by ``pad_deg`` clamped to WGS84 limits."""
    if len(bounds) != 4:
        raise ValueError(f"Expected 4 bounds values, got {len(bounds)}")
    if pad_deg < 0:
        raise ValueError(f"pad_deg must be non-negative, got {pad_deg}")
    min_lon, min_lat, max_lon, max_lat = [float(v) for v in bounds]
    return (
        max(-180.0, min_lon - pad_deg),
        max(-90.0, min_lat - pad_deg),
        min(180.0, max_lon + pad_deg),
        min(90.0, max_lat + pad_deg),
    )


def geofabrik_url(source: str) -> str:
    """Returns the HTTPS Geofabrik daily extract URL for a European sub-region key."""
    cleaned = source.strip().strip("/")
    if not cleaned or not SOURCE_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid Geofabrik source key: {source!r}")
    return f"{GEOFABRIK_BASE_URL}/{cleaned}-latest.osm.pbf"


class _DuplicateVersionScanner(osmium.SimpleHandler):
    """Pass 1: identifies OSM objects appearing multiple times and tracks their highest version."""

    def __init__(self) -> None:
        super().__init__()
        self.seen_versions: dict[tuple[str, int], int] = {}
        self.duplicate_max_version: dict[tuple[str, int], int] = {}

    def _record(self, obj_type: str, obj_id: int, version: int) -> None:
        key = (obj_type, obj_id)
        previous = self.seen_versions.get(key)
        if previous is None:
            self.seen_versions[key] = version
        else:
            best = max(previous, self.duplicate_max_version.get(key, previous), version)
            self.duplicate_max_version[key] = best

    def node(self, n) -> None:
        self._record("n", n.id, n.version)

    def way(self, w) -> None:
        self._record("w", w.id, w.version)

    def relation(self, r) -> None:
        self._record("r", r.id, r.version)


class _DeduplicatingWriter(osmium.SimpleHandler):
    """Pass 2: streams OSM objects to a writer while keeping only one copy of duplicate IDs."""

    def __init__(self, writer: osmium.SimpleWriter, duplicate_max_version: dict[tuple[str, int], int]) -> None:
        super().__init__()
        self.writer = writer
        self.duplicate_max_version = duplicate_max_version
        self.emitted_duplicates: set[tuple[str, int]] = set()
        self.dropped_count = 0

    def _should_emit(self, obj_type: str, obj_id: int, version: int) -> bool:
        key = (obj_type, obj_id)
        target_version = self.duplicate_max_version.get(key)
        if target_version is None:
            return True
        if version == target_version and key not in self.emitted_duplicates:
            self.emitted_duplicates.add(key)
            return True
        self.dropped_count += 1
        return False

    def node(self, n) -> None:
        if self._should_emit("n", n.id, n.version):
            self.writer.add_node(n)

    def way(self, w) -> None:
        if self._should_emit("w", w.id, w.version):
            self.writer.add_way(w)

    def relation(self, r) -> None:
        if self._should_emit("r", r.id, r.version):
            self.writer.add_relation(r)


def deduplicate_pbf(input_path: Path, output_path: Path) -> int:
    """Removes duplicate object IDs (keeping the highest version) from a merged OSM file.

    Returns the number of dropped duplicate objects. When no duplicates exist, moves or copies
    ``input_path`` directly to ``output_path`` without rewriting.
    """
    scanner = _DuplicateVersionScanner()
    scanner.apply_file(str(input_path), locations=False)
    duplicates = scanner.duplicate_max_version

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not duplicates:
        if input_path.resolve() != output_path.resolve():
            output_path.unlink(missing_ok=True)
            shutil.move(str(input_path), str(output_path))
        return 0

    tmp_output = output_path.with_name(f"dedup-{output_path.name}")
    tmp_output.unlink(missing_ok=True)
    writer = osmium.SimpleWriter(str(tmp_output))
    try:
        deduper = _DeduplicatingWriter(writer, duplicates)
        deduper.apply_file(str(input_path), locations=False)
    finally:
        writer.close()

    output_path.unlink(missing_ok=True)
    shutil.move(str(tmp_output), str(output_path))
    return deduper.dropped_count


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def _download_geofabrik_extract(source: str, target_path: Path) -> None:
    if target_path.is_file() and target_path.stat().st_size > 0:
        print(f"Reusing existing extract: {target_path}")
        return
    url = geofabrik_url(source)
    jitter = random.uniform(0.0, 4.0)
    if jitter > 0:
        time.sleep(jitter)
    print(f"Downloading {url} -> {target_path}")
    _run(
        [
            "curl",
            "-fL",
            "--retry",
            "5",
            "--retry-delay",
            "10",
            "--retry-all-errors",
            "-A",
            "CrinaleMapBuilder/1.0",
            "-o",
            str(target_path),
            url,
        ]
    )


def prepare_region_pbf(
    region_id: str,
    regions_file: Path,
    work_dir: Path,
    output_path: Path,
    pad_deg: float = DEFAULT_PAD_DEG,
    keep_downloads: bool = False,
) -> Path:
    """Downloads, clips, merges, and deduplicates Geofabrik PBF extracts for ``region_id``."""
    region = get_region(regions_file, region_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    min_lon, min_lat, max_lon, max_lat = pad_bounds(region["bounds"], pad_deg=pad_deg)
    bbox_arg = f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}"
    clipped_files: list[Path] = []

    for idx, source in enumerate(region["pbfSources"]):
        safe_slug = source.replace("/", "_")
        raw_pbf = work_dir / f"raw-{safe_slug}.osm.pbf"
        clipped_pbf = work_dir / f"clip-{idx}-{safe_slug}.osm.pbf"

        _download_geofabrik_extract(source, raw_pbf)
        print(f"Clipping {raw_pbf.name} to bbox {bbox_arg}")
        _run(
            [
                "osmium",
                "extract",
                "--bbox",
                bbox_arg,
                "--strategy=smart",
                "--overwrite",
                str(raw_pbf),
                "-o",
                str(clipped_pbf),
            ]
        )
        if not keep_downloads:
            raw_pbf.unlink(missing_ok=True)
        clipped_files.append(clipped_pbf)

    if len(clipped_files) == 1:
        output_path.unlink(missing_ok=True)
        shutil.move(str(clipped_files[0]), str(output_path))
        print(f"Prepared single-source PBF: {output_path}")
        return output_path

    merged_raw = work_dir / f"{region_id}-merged-raw.osm.pbf"
    print(f"Merging {len(clipped_files)} clipped extracts into {merged_raw.name}")
    _run(
        [
            "osmium",
            "merge",
            "--overwrite",
            *[str(path) for path in clipped_files],
            "-o",
            str(merged_raw),
        ]
    )
    for clip in clipped_files:
        clip.unlink(missing_ok=True)

    dropped = deduplicate_pbf(merged_raw, output_path)
    merged_raw.unlink(missing_ok=True)
    print(f"Prepared merged PBF {output_path} (dropped {dropped} duplicate object(s))")
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare clipped/merged Geofabrik PBF for a Crinale region")
    parser.add_argument("--region", required=True, help="Region ID from regions.json")
    parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pad-deg", type=float, default=DEFAULT_PAD_DEG)
    parser.add_argument("--keep-downloads", action="store_true")
    args = parser.parse_args()

    prepare_region_pbf(
        region_id=args.region,
        regions_file=args.regions_file,
        work_dir=args.work_dir,
        output_path=args.output,
        pad_deg=args.pad_deg,
        keep_downloads=args.keep_downloads,
    )


if __name__ == "__main__":
    main()
