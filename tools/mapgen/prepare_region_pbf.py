#!/usr/bin/env python3
"""Prepares clipped, merged, and deduplicated OSM PBF extracts for Crinale regions."""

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
OSMFR_BASE_URL = "https://download.openstreetmap.fr/extracts/europe"
GEOFABRIK_BASE_URL = "https://download.geofabrik.de"
GEOFABRIK_CONTINENTS = frozenset({
    "africa",
    "antarctica",
    "asia",
    "australia-oceania",
    "central-america",
    "europe",
    "north-america",
    "south-america",
})
NORTHEAST_REGIONS = (
    "alpi-giulie-carniche",
    "dolomiti",
    "alto-adige-nord",
    "ortles-brenta-garda",
    "prealpi-venete",
    "carso-pianura-friulana",
    "pianura-veneta-colli",
)
NEW_MOUNTAIN_REGIONS = ("mount-rainier", "chamonix-mont-blanc")
REGION_GROUPS: dict[str, tuple[str, ...]] = {
    "northeast": NORTHEAST_REGIONS,
    "new-mountain-regions": NEW_MOUNTAIN_REGIONS,
}
REGION_ID_RE = re.compile(r"^[a-z0-9_-]+$")
SOURCE_RE = re.compile(r"^(?:osmfr|geofabrik):[a-z0-9/_-]+$")


def _parse_source(source: str) -> tuple[str, str]:
    cleaned = source.strip()
    if not cleaned or not SOURCE_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid OSM extract source key: {source!r}")
    provider, subpath = cleaned.split(":", 1)
    normalized_subpath = subpath.strip("/")
    if not normalized_subpath:
        raise ValueError(f"Empty extract subpath in source key: {source!r}")
    return provider, normalized_subpath


def source_slug(source: str) -> str:
    """Converts a provider-prefixed source key (e.g. ``osmfr:italy/veneto``) to a safe slug."""
    provider, subpath = _parse_source(source)
    return f"{provider}_{subpath.replace('/', '_')}"


def source_url(source: str) -> str:
    """Resolves a provider-prefixed source key to its HTTPS ``-latest.osm.pbf`` download URL."""
    provider, subpath = _parse_source(source)
    if provider == "osmfr":
        return f"{OSMFR_BASE_URL}/{subpath}-latest.osm.pbf"
    if provider == "geofabrik":
        # Existing continent-less source keys refer to Europe. Explicit continent-qualified
        # keys can address other Geofabrik extracts using the same fixed HTTPS host.
        continent, separator, _ = subpath.partition("/")
        if not separator or continent not in GEOFABRIK_CONTINENTS:
            subpath = f"europe/{subpath}"
        return f"{GEOFABRIK_BASE_URL}/{subpath}-latest.osm.pbf"
    raise ValueError(f"Unsupported provider: {provider!r}")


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
            if not isinstance(source, str):
                raise ValueError(f"Region '{region_id}' has non-string pbfSource: {source!r}")
            _parse_source(source)

        regions.append(entry)
    return regions


def get_region(regions_file: Path, region_id: str) -> dict[str, Any]:
    """Returns the validated metadata dictionary for ``region_id``."""
    for entry in load_regions(regions_file):
        if entry["id"] == region_id:
            return entry
    raise KeyError(f"Unknown region id: {region_id}")


def select_regions(regions: list[dict[str, Any]], requested: str, scheduled: bool = False) -> tuple[list[str], bool]:
    """Returns region IDs and whether the requested build replaces the full published catalog."""
    all_ids = [region["id"] for region in regions]
    if scheduled or requested == "all":
        return all_ids, True
    selected = list(REGION_GROUPS[requested]) if requested in REGION_GROUPS else [requested]
    if not set(selected).issubset(all_ids):
        raise ValueError(f"Unknown region selection: {requested!r}")
    return selected, False


def pad_bounds(
    bounds: list[float] | tuple[float, float, float, float],
    pad_deg: float = DEFAULT_PAD_DEG,
) -> tuple[float, float, float, float]:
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


class _DuplicateVersionScanner(osmium.SimpleHandler):
    """Pass 1: identifies duplicate OSM objects on a sorted stream in O(1) memory."""

    def __init__(self) -> None:
        super().__init__()
        self._last_type: str | None = None
        self._last_id: int = -1
        self._last_version: int = -1
        self.duplicate_max_version: dict[tuple[str, int], int] = {}

    def _record(self, obj_type: str, obj_id: int, version: int) -> None:
        if obj_type == self._last_type and obj_id == self._last_id:
            best = max(self._last_version, version)
            self.duplicate_max_version[(obj_type, obj_id)] = best
            self._last_version = best
        else:
            self._last_type = obj_type
            self._last_id = obj_id
            self._last_version = version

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

    Assumes ``input_path`` is ordered by ``(type, id)`` as produced by ``osmium merge``.
    Returns the number of dropped duplicate objects. When no duplicates exist, moves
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
    header = osmium.io.Header()
    try:
        with osmium.io.Reader(str(input_path)) as reader:
            replication_ts = str(reader.header().get("osmosis_replication_timestamp") or "").strip()
            if replication_ts:
                header.set("osmosis_replication_timestamp", replication_ts)
    except Exception:  # noqa: BLE001 - header preservation is best-effort for XML test inputs
        pass
    writer = osmium.SimpleWriter(str(tmp_output), header=header)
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


def _download_extract(source: str, target_path: Path) -> None:
    if target_path.is_file() and target_path.stat().st_size > 0:
        print(f"Reusing existing extract: {target_path}")
        return
    url = source_url(source)
    jitter = random.uniform(0.0, 2.0)
    if jitter > 0:
        time.sleep(jitter)
    print(f"Downloading {url} -> {target_path}")
    base_cmd = [
        "curl",
        "-fL",
        "--connect-timeout",
        "30",
        "--speed-limit",
        "20480",
        "--speed-time",
        "60",
        "--retry",
        "8",
        "--retry-delay",
        "15",
        "--retry-all-errors",
        "-A",
        "CrinaleMapBuilder/1.0",
        "-o",
        str(target_path),
        url,
    ]
    try:
        _run(base_cmd)
    except subprocess.CalledProcessError:
        target_path.unlink(missing_ok=True)
        print(f"Retrying {url} with --ipv4")
        _run(["curl", "--ipv4", *base_cmd[1:]])


def clip_source_for_regions(
    source: str,
    region_ids: list[str],
    regions_file: Path,
    work_dir: Path,
    out_dir: Path,
    pad_deg: float = DEFAULT_PAD_DEG,
    keep_downloads: bool = False,
) -> list[Path]:
    """Downloads ``source`` once and clips out bounding boxes for all matching ``region_ids``."""
    selected = set(region_ids)
    matching_regions = [
        region
        for region in load_regions(regions_file)
        if region["id"] in selected and source in region["pbfSources"]
    ]
    if not matching_regions:
        return []

    work_dir.mkdir(parents=True, exist_ok=True)
    slug = source_slug(source)
    raw_pbf = work_dir / f"raw-{slug}.osm.pbf"
    _download_extract(source, raw_pbf)

    outputs: list[Path] = []
    try:
        for region in matching_regions:
            region_id = region["id"]
            min_lon, min_lat, max_lon, max_lat = pad_bounds(region["bounds"], pad_deg=pad_deg)
            bbox_arg = f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}"
            region_clip_dir = out_dir / region_id
            region_clip_dir.mkdir(parents=True, exist_ok=True)
            clip_path = region_clip_dir / f"{slug}.osm.pbf"

            print(f"Clipping {raw_pbf.name} for {region_id} ({bbox_arg})")
            _run(
                [
                    "osmium",
                    "extract",
                    f"--bbox={bbox_arg}",
                    "--strategy=smart",
                    "--overwrite",
                    str(raw_pbf),
                    "-o",
                    str(clip_path),
                ]
            )
            outputs.append(clip_path)
    finally:
        if not keep_downloads:
            raw_pbf.unlink(missing_ok=True)

    return outputs


def assemble_region_pbf(
    region_id: str,
    regions_file: Path,
    clips_dir: Path,
    output_path: Path,
) -> Path:
    """Merges and deduplicates pre-clipped source PBFs in ``clips_dir`` for ``region_id``."""
    region = get_region(regions_file, region_id)
    clips = [clips_dir / f"{source_slug(source)}.osm.pbf" for source in region["pbfSources"]]
    for clip in clips:
        if not clip.is_file():
            raise FileNotFoundError(f"Missing clip for {region_id}: {clip}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if len(clips) == 1:
        output_path.unlink(missing_ok=True)
        shutil.move(str(clips[0]), str(output_path))
        print(f"Prepared single-source PBF: {output_path}")
        return output_path

    merged_raw = output_path.parent / f"{region_id}-merged-raw.osm.pbf"
    print(f"Merging {len(clips)} clipped extracts into {merged_raw.name}")
    _run(
        [
            "osmium",
            "merge",
            "--overwrite",
            *[str(path) for path in clips],
            "-o",
            str(merged_raw),
        ]
    )
    dropped = deduplicate_pbf(merged_raw, output_path)
    merged_raw.unlink(missing_ok=True)
    print(f"Prepared merged PBF {output_path} (dropped {dropped} duplicate object(s))")
    return output_path


def prepare_region_pbf(
    region_id: str,
    regions_file: Path,
    work_dir: Path,
    output_path: Path,
    pad_deg: float = DEFAULT_PAD_DEG,
    keep_downloads: bool = False,
) -> Path:
    """Convenience single-region wrapper: clips all required sources then assembles ``output_path``."""
    region = get_region(regions_file, region_id)
    clips_root = work_dir / "clips"
    for source in region["pbfSources"]:
        clip_source_for_regions(
            source=source,
            region_ids=[region_id],
            regions_file=regions_file,
            work_dir=work_dir,
            out_dir=clips_root,
            pad_deg=pad_deg,
            keep_downloads=keep_downloads,
        )
    return assemble_region_pbf(
        region_id=region_id,
        regions_file=regions_file,
        clips_dir=clips_root / region_id,
        output_path=output_path,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare clipped/merged OSM PBF extracts")
    subparsers = parser.add_subparsers(dest="command", required=True)

    clip_parser = subparsers.add_parser("clip-source", help="Download one OSM extract and clip all matching regions")
    clip_parser.add_argument("--source", required=True, help="Provider-prefixed source key (e.g. osmfr:italy/veneto)")
    clip_parser.add_argument("--regions-json", required=True, help="JSON array of target region IDs")
    clip_parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    clip_parser.add_argument("--work-dir", type=Path, required=True)
    clip_parser.add_argument("--out-dir", type=Path, required=True)
    clip_parser.add_argument("--pad-deg", type=float, default=DEFAULT_PAD_DEG)
    clip_parser.add_argument("--keep-downloads", action="store_true")

    assemble_parser = subparsers.add_parser("assemble-region", help="Merge and deduplicate clips for one region")
    assemble_parser.add_argument("--region", required=True, help="Region ID from regions.json")
    assemble_parser.add_argument("--regions-file", type=Path, default=DEFAULT_REGIONS_FILE)
    assemble_parser.add_argument("--clips-dir", type=Path, required=True)
    assemble_parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "clip-source":
        region_ids = json.loads(args.regions_json)
        if not isinstance(region_ids, list) or not all(isinstance(r, str) for r in region_ids):
            raise ValueError("--regions-json must be a JSON array of region ID strings")
        clip_source_for_regions(
            source=args.source,
            region_ids=region_ids,
            regions_file=args.regions_file,
            work_dir=args.work_dir,
            out_dir=args.out_dir,
            pad_deg=args.pad_deg,
            keep_downloads=args.keep_downloads,
        )
    elif args.command == "assemble-region":
        assemble_region_pbf(
            region_id=args.region,
            regions_file=args.regions_file,
            clips_dir=args.clips_dir,
            output_path=args.output,
        )


if __name__ == "__main__":
    main()
