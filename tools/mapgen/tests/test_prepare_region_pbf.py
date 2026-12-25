"""Unit tests for region manifest validation, PBF preparation, and catalog generation."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import osmium

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import generate_catalog as gc  # noqa: E402
import prepare_region_pbf as prp  # noqa: E402


class _CountingCollector(osmium.SimpleHandler):
    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[tuple[int, int]] = []
        self.ways: list[tuple[int, int]] = []
        self.relations: list[tuple[int, int]] = []

    def node(self, n) -> None:
        self.nodes.append((n.id, n.version))

    def way(self, w) -> None:
        self.ways.append((w.id, w.version))

    def relation(self, r) -> None:
        self.relations.append((r.id, r.version))


def test_regions_manifest_is_valid() -> None:
    regions = prp.load_regions()
    assert len(regions) == 9

    id_re = re.compile(r"^[a-z0-9_-]+$")
    ids: list[str] = []
    for entry in regions:
        region_id = entry["id"]
        assert id_re.match(region_id)
        ids.append(region_id)
        assert isinstance(entry["displayName"], str) and entry["displayName"].strip()
        assert isinstance(entry["macroArea"], str) and entry["macroArea"].strip()
        assert isinstance(entry["area"], str) and entry["area"].strip()
        assert entry["format"] in {"PMTILES", "MBTILES"}
        min_lon, min_lat, max_lon, max_lat = entry["bounds"]
        assert -180.0 <= min_lon < max_lon <= 180.0
        assert -90.0 <= min_lat < max_lat <= 90.0
        assert min_lat <= entry["centerLat"] <= max_lat
        assert min_lon <= entry["centerLon"] <= max_lon
        assert isinstance(entry["pbfSources"], list) and len(entry["pbfSources"]) >= 1

    assert len(ids) == len(set(ids))


def test_pad_bounds_clamps_to_wgs84() -> None:
    assert prp.pad_bounds([12.0, 46.0, 13.0, 47.0], pad_deg=0.15) == (11.85, 45.85, 13.15, 47.15)
    assert prp.pad_bounds([-179.95, -89.95, 179.95, 89.95], pad_deg=0.2) == (-180.0, -90.0, 180.0, 90.0)


def test_source_url_supports_osmfr_and_geofabrik() -> None:
    assert (
        prp.source_url("osmfr:italy/veneto")
        == "https://download.openstreetmap.fr/extracts/europe/italy/veneto-latest.osm.pbf"
    )
    assert (
        prp.source_url("geofabrik:slovenia")
        == "https://download.geofabrik.de/europe/slovenia-latest.osm.pbf"
    )
    assert (
        prp.source_url("geofabrik:europe/france/rhone-alpes")
        == "https://download.geofabrik.de/europe/france/rhone-alpes-latest.osm.pbf"
    )
    assert (
        prp.source_url("geofabrik:north-america/us/washington")
        == "https://download.geofabrik.de/north-america/us/washington-latest.osm.pbf"
    )
    try:
        prp.source_url("italy/nord-est")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for missing provider prefix")


def test_source_slug_normalizes_and_validates() -> None:
    assert prp.source_slug("osmfr:italy/friuli_venezia_giulia") == "osmfr_italy_friuli_venezia_giulia"
    assert prp.source_slug("geofabrik:slovenia") == "geofabrik_slovenia"
    assert prp.source_slug("geofabrik:north-america/us/washington") == "geofabrik_north-america_us_washington"
    try:
        prp.source_slug("osmfr:../escape")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for path traversal source")


def test_new_mountain_regions_remain_partial_publication() -> None:
    regions = prp.load_regions()
    selected, full_build = prp.select_regions(regions, "new-mountain-regions")
    assert selected == ["mount-rainier", "chamonix-mont-blanc"]
    assert not full_build
    for region_id in selected:
        assert prp.select_regions(regions, region_id) == ([region_id], False)

    all_ids = [region["id"] for region in regions]
    assert prp.select_regions(regions, "all") == (all_ids, True)
    assert prp.select_regions(regions, "new-mountain-regions", scheduled=True) == (all_ids, True)


def test_northeast_group_is_partial_and_closed_overlap_cluster() -> None:
    import build_trail_graph as btg

    regions = prp.load_regions()
    selected, full_build = prp.select_regions(regions, "northeast")
    expected = [
        "alpi-giulie-carniche",
        "dolomiti",
        "alto-adige-nord",
        "ortles-brenta-garda",
        "prealpi-venete",
        "carso-pianura-friulana",
        "pianura-veneta-colli",
    ]
    assert selected == expected
    assert not full_build

    all_ids = [region["id"] for region in regions]
    assert prp.select_regions(regions, "northeast", scheduled=True) == (all_ids, True)

    all_bounds = btg.load_region_bounds(prp.DEFAULT_REGIONS_FILE)
    by_id = dict(all_bounds)
    selected_set = set(selected)
    for region_id in selected:
        neighbors = {nb_id for nb_id, _ in btg.derive_overlap_neighbors(region_id, by_id[region_id], all_bounds)}
        assert neighbors.issubset(selected_set), f"{region_id} overlaps outside northeast: {neighbors - selected_set}"


def test_new_mountain_regions_use_native_dem_and_cross_border_extracts() -> None:
    rainier = prp.get_region(prp.DEFAULT_REGIONS_FILE, "mount-rainier")
    chamonix = prp.get_region(prp.DEFAULT_REGIONS_FILE, "chamonix-mont-blanc")

    assert rainier["nativeTerrainSource"] == "usgs-3dep"
    assert rainier["pbfSources"] == ["geofabrik:north-america/us/washington"]

    assert chamonix["nativeTerrainSource"] == "ign-tinitaly"
    min_lon, min_lat, max_lon, max_lat = chamonix["bounds"]
    # Core Mont Blanc and Western Alps landmarks remain inside the tightened bounds.
    for lon, lat in (
        (6.865, 45.833),  # Mont Blanc
        (6.869, 45.924),  # Chamonix
        (6.970, 45.797),  # Courmayeur
        (7.317, 45.737),  # Aosta
        (7.073, 46.103),  # Martigny
    ):
        assert min_lon <= lon <= max_lon and min_lat <= lat <= max_lat
    # Urban lowland centers are excluded to keep the graph under the 60 MiB cap.
    for lon, lat in (
        (6.143, 46.204),  # Geneva
        (6.632, 46.520),  # Lausanne
    ):
        assert not (min_lon <= lon <= max_lon and min_lat <= lat <= max_lat)
    for source in (
        "osmfr:france/rhone_alpes/haute_savoie",
        "osmfr:france/rhone_alpes/savoie",
        "osmfr:switzerland/valais",
        "osmfr:switzerland/vaud",
        "osmfr:italy/valle_aosta",
        "osmfr:italy/piemonte",
    ):
        assert source in chamonix["pbfSources"]
    for removed in (
        "osmfr:france/rhone_alpes/ain",
        "osmfr:france/rhone_alpes/isere",
        "osmfr:switzerland/geneva",
        "osmfr:switzerland/fribourg",
        "osmfr:switzerland/bern",
    ):
        assert removed not in chamonix["pbfSources"]

    # Native TINITALY upgrade workflow selects only the existing Italian Alpine sectors.
    assert not rainier.get("nativeTerrainHd")
    assert not chamonix.get("nativeTerrainHd")


def test_deduplicate_pbf_keeps_highest_version(tmp_path: Path) -> None:
    osm_xml = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="2" timestamp="2026-01-01T00:00:00Z" lat="46.500" lon="13.500"/>
  <node id="1" version="5" timestamp="2026-01-02T00:00:00Z" lat="46.501" lon="13.501"/>
  <node id="2" version="1" timestamp="2026-01-01T00:00:00Z" lat="46.502" lon="13.502"/>
  <way id="10" version="1" timestamp="2026-01-01T00:00:00Z">
    <nd ref="1"/><nd ref="2"/>
    <tag k="highway" v="path"/>
  </way>
  <way id="10" version="3" timestamp="2026-01-02T00:00:00Z">
    <nd ref="1"/><nd ref="2"/>
    <tag k="highway" v="path"/><tag k="name" v="Updated"/>
  </way>
</osm>
"""
    raw_file = tmp_path / "merged.osm"
    out_file = tmp_path / "clean.osm.pbf"
    raw_file.write_text(osm_xml, encoding="utf-8")

    dropped = prp.deduplicate_pbf(raw_file, out_file)
    assert dropped == 2

    collector = _CountingCollector()
    collector.apply_file(str(out_file), locations=False)
    assert collector.nodes == [(1, 5), (2, 1)]
    assert collector.ways == [(10, 3)]


def test_deduplicate_pbf_fast_path_when_no_duplicates(tmp_path: Path) -> None:
    osm_xml = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="1" lat="46.500" lon="13.500"/>
  <node id="2" version="1" lat="46.502" lon="13.502"/>
  <way id="10" version="1"><nd ref="1"/><nd ref="2"/></way>
</osm>
"""
    raw_file = tmp_path / "unique.osm.pbf"
    out_file = tmp_path / "final.osm.pbf"
    source_xml = tmp_path / "source.osm"
    source_xml.write_text(osm_xml, encoding="utf-8")
    writer = osmium.SimpleWriter(str(raw_file))
    try:
        class _Copy(osmium.SimpleHandler):
            def node(self, n):
                writer.add_node(n)

            def way(self, w):
                writer.add_way(w)

        _Copy().apply_file(str(source_xml), locations=False)
    finally:
        writer.close()

    dropped = prp.deduplicate_pbf(raw_file, out_file)
    assert dropped == 0
    assert out_file.is_file()
    collector = _CountingCollector()
    collector.apply_file(str(out_file), locations=False)
    assert collector.nodes == [(1, 1), (2, 1)]
    assert collector.ways == [(10, 1)]


def test_deduplicate_pbf_handles_three_versions_and_same_version_dups(tmp_path: Path) -> None:
    osm_xml = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="2" lat="46.500" lon="13.500"/>
  <node id="1" version="5" lat="46.501" lon="13.501"/>
  <node id="1" version="3" lat="46.502" lon="13.502"/>
  <node id="2" version="4" lat="46.503" lon="13.503"/>
  <node id="2" version="4" lat="46.503" lon="13.503"/>
</osm>
"""
    raw_file = tmp_path / "dups.osm"
    out_file = tmp_path / "deduped.osm.pbf"
    raw_file.write_text(osm_xml, encoding="utf-8")

    dropped = prp.deduplicate_pbf(raw_file, out_file)
    assert dropped == 3

    collector = _CountingCollector()
    collector.apply_file(str(out_file), locations=False)
    assert collector.nodes == [(1, 5), (2, 4)]


def test_assemble_region_pbf_single_source_and_missing_clip(tmp_path: Path) -> None:
    custom_regions = tmp_path / "regions.json"
    custom_regions.write_text(
        json.dumps(
            [
                {
                    "id": "single-test",
                    "displayName": "Single Test",
                    "macroArea": "Test",
                    "area": "Test",
                    "format": "PMTILES",
                    "bounds": [11.0, 45.5, 12.0, 46.0],
                    "centerLat": 45.75,
                    "centerLon": 11.5,
                    "pbfSources": ["osmfr:italy/veneto"],
                },
                {
                    "id": "multi-test",
                    "displayName": "Multi Test",
                    "macroArea": "Test",
                    "area": "Test",
                    "format": "PMTILES",
                    "bounds": [11.0, 45.5, 12.0, 46.0],
                    "centerLat": 45.75,
                    "centerLon": 11.5,
                    "pbfSources": ["osmfr:italy/veneto", "geofabrik:slovenia"],
                },
            ]
        ),
        encoding="utf-8",
    )

    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    single_clip = clips_dir / "osmfr_italy_veneto.osm.pbf"
    single_clip.write_bytes(b"pbf-bytes")

    out_path = tmp_path / "out" / "single-test.osm.pbf"
    result = prp.assemble_region_pbf(
        region_id="single-test",
        regions_file=custom_regions,
        clips_dir=clips_dir,
        output_path=out_path,
    )
    assert result == out_path
    assert out_path.read_bytes() == b"pbf-bytes"

    try:
        prp.assemble_region_pbf(
            region_id="multi-test",
            regions_file=custom_regions,
            clips_dir=clips_dir,
            output_path=tmp_path / "multi-test.osm.pbf",
        )
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("Expected FileNotFoundError when clip is missing")


def test_generate_catalog_preserves_order_and_merges_existing(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "dolomiti.pmtiles").write_bytes(b"dolomiti-map")
    (dist_dir / "dolomiti-places.json").write_text("[]", encoding="utf-8")

    existing_catalog_path = tmp_path / "existing.json"
    existing_catalog_path.write_text(
        json.dumps(
            [
                {
                    "id": "friuli-venezia-giulia",
                    "displayName": "Old FVG",
                    "area": "Old",
                    "format": "PMTILES",
                    "downloadUrl": "https://example.com/maps/friuli-venezia-giulia.pmtiles",
                    "sha256Checksum": "0" * 64,
                    "estimatedSizeBytes": 123,
                    "centerLat": 46.25,
                    "centerLon": 13.10,
                },
                {
                    "id": "alpi-giulie-carniche",
                    "displayName": "Stale Title",
                    "area": "Stale Area",
                    "format": "PMTILES",
                    "downloadUrl": "https://example.com/maps/alpi-giulie-carniche.pmtiles",
                    "sha256Checksum": "1" * 64,
                    "estimatedSizeBytes": 999,
                    "centerLat": 46.0,
                    "centerLon": 13.0,
                },
            ]
        ),
        encoding="utf-8",
    )

    entries = gc.build_catalog(
        dist_dir=dist_dir,
        base_download_url="https://example.com/maps",
        existing_catalog=existing_catalog_path,
    )
    assert [e["id"] for e in entries] == ["alpi-giulie-carniche", "dolomiti"]

    giulie, dolomiti = entries
    assert giulie["displayName"] == "Alpi Giulie & Carniche"
    assert giulie["macroArea"] == "Alpi Orientali"
    assert giulie["bounds"] == [12.35, 46.05, 14.05, 46.72]
    assert giulie["sha256Checksum"] == "1" * 64

    assert dolomiti["macroArea"] == "Alpi Orientali"
    assert dolomiti["bounds"] == [11.25, 46.0, 12.5, 46.76]
    assert dolomiti["placesUrl"] == "https://example.com/maps/dolomiti-places.json"


def test_download_extract_falls_back_to_ipv4(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    target = tmp_path / "slovenia.osm.pbf"

    def fake_run(cmd: list[str]) -> None:
        calls.append(cmd)
        if len(calls) == 1:
            target.write_bytes(b"partial")
            raise subprocess.CalledProcessError(7, cmd)
        target.write_bytes(b"complete")

    monkeypatch.setattr(prp, "_run", fake_run)
    monkeypatch.setattr(prp.time, "sleep", lambda _secs: None)

    prp._download_extract("geofabrik:slovenia", target)
    assert len(calls) == 2
    assert "--ipv4" not in calls[0]
    assert "--ipv4" in calls[1]
    assert target.read_bytes() == b"complete"


def test_deduplicate_pbf_preserves_replication_timestamp(tmp_path: Path) -> None:
    timestamp = "2026-12-25T12:00:00Z"
    source_xml = tmp_path / "source.osm"
    source_xml.write_text(
        """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="1" lat="46.500" lon="13.500"/>
  <node id="1" version="2" lat="46.501" lon="13.501"/>
  <node id="2" version="1" lat="46.502" lon="13.502"/>
</osm>
""",
        encoding="utf-8",
    )
    raw_pbf = tmp_path / "raw-ts.osm.pbf"
    out_pbf = tmp_path / "clean-ts.osm.pbf"
    header = osmium.io.Header()
    header.set("osmosis_replication_timestamp", timestamp)
    writer = osmium.SimpleWriter(str(raw_pbf), header=header)
    try:
        class _Copy(osmium.SimpleHandler):
            def node(self, n):
                writer.add_node(n)

        _Copy().apply_file(str(source_xml), locations=False)
    finally:
        writer.close()

    dropped = prp.deduplicate_pbf(raw_pbf, out_pbf)
    assert dropped == 1
    with osmium.io.Reader(str(out_pbf)) as reader:
        assert reader.header().get("osmosis_replication_timestamp") == timestamp
