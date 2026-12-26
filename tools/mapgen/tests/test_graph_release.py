"""Tests for P2-05 content-addressed graph catalog, release verification, dry runs, and rollback."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_trail_graph as btg  # noqa: E402
import generate_catalog as gc  # noqa: E402
import graph_release as gr  # noqa: E402

BASE_URL = "https://github.com/g7proj/crinale-maps/releases/download/maps-latest"

BOUNDS_A: btg.Bounds = (13.0000, 46.0000, 13.0120, 46.0200)
BOUNDS_B: btg.Bounds = (13.0080, 46.0000, 13.0200, 46.0200)
BOUNDS_ISO: btg.Bounds = (15.0000, 47.0000, 15.0200, 47.0200)

# Shared junction (12000000003) plus an overpass/underpass pair and close parallel trails inside overlap.
XML_SHARED_A = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.007000"/>
  <node id="12000000003" lat="46.010000" lon="13.010000"/>
  <node id="12000000004" lat="46.010000" lon="13.013000"/>
  <node id="12000000005" lat="46.010000" lon="13.018000"/>
  <node id="12000000006" lat="46.013000" lon="13.010000"/>
  <node id="12000000321" lat="46.009920" lon="13.004000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/><nd ref="12000000004"/><nd ref="12000000005"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="101"/>
  </way>
  <way id="102">
    <nd ref="12000000003"/><nd ref="12000000006"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="102"/>
  </way>
  <way id="405">
    <nd ref="12000000321"/><nd ref="12000000322"/><nd ref="12000000323"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
"""

XML_SHARED_B = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.007000"/>
  <node id="12000000003" lat="46.010000" lon="13.010000"/>
  <node id="12000000004" lat="46.010000" lon="13.013000"/>
  <node id="12000000005" lat="46.010000" lon="13.018000"/>
  <node id="12000000006" lat="46.013000" lon="13.010000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <node id="12000000324" lat="46.009920" lon="13.016000"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/><nd ref="12000000004"/><nd ref="12000000005"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="101"/>
  </way>
  <way id="102">
    <nd ref="12000000003"/><nd ref="12000000006"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="102"/>
  </way>
  <way id="405">
    <nd ref="12000000322"/><nd ref="12000000323"/><nd ref="12000000324"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
"""

XML_ISO = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000009001" lat="47.010000" lon="15.005000"/>
  <node id="12000009002" lat="47.010000" lon="15.015000"/>
  <way id="900">
    <nd ref="12000009001"/><nd ref="12000009002"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/>
  </way>
</osm>
"""


def _flat_elevation(_lat: float, _lon: float) -> float:
    return 0.0


def _terrain_bytes(max_zoom: int = 12) -> bytes:
    header = bytearray(127)
    header[:8] = b"PMTiles\x03"
    header[99:102] = bytes((2, 8, max_zoom))
    return bytes(header) + b"terrain"


def _write_regions_file(path: Path) -> Path:
    regions = [
        {
            "id": "region-a",
            "displayName": "Region A",
            "macroArea": "Test",
            "area": "West",
            "format": "PMTILES",
            "bounds": list(BOUNDS_A),
            "centerLat": 46.01,
            "centerLon": 13.006,
            "pbfSources": ["geofabrik:slovenia"],
        },
        {
            "id": "region-b",
            "displayName": "Region B",
            "macroArea": "Test",
            "area": "East",
            "format": "PMTILES",
            "bounds": list(BOUNDS_B),
            "centerLat": 46.01,
            "centerLon": 13.014,
            "pbfSources": ["geofabrik:slovenia"],
        },
        {
            "id": "region-iso",
            "displayName": "Region Iso",
            "macroArea": "Test",
            "area": "Isolated",
            "format": "PMTILES",
            "bounds": list(BOUNDS_ISO),
            "centerLat": 47.01,
            "centerLon": 15.01,
            "pbfSources": ["geofabrik:slovenia"],
        },
    ]
    path.write_text(json.dumps(regions, indent=2), encoding="utf-8")
    return path


def _build_full_dist(
    tmp_path: Path,
    regions_file: Path,
    *,
    emit_junctions: bool,
    snapshot: str = "ci-run:100",
    xml_a: str = XML_SHARED_A,
    xml_b: str = XML_SHARED_B,
) -> Path:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    specs = (
        ("region-a", BOUNDS_A, xml_a),
        ("region-b", BOUNDS_B, xml_b),
        ("region-iso", BOUNDS_ISO, XML_ISO),
    )
    for region_id, bounds, xml in specs:
        osm_file = tmp_path / f"{region_id}.osm"
        osm_file.write_text(xml, encoding="utf-8")
        (dist_dir / f"{region_id}.pmtiles").write_bytes(f"pmtiles-{region_id}-{snapshot}".encode("utf-8"))
        (dist_dir / f"{region_id}-terrain.pmtiles").write_bytes(_terrain_bytes())
        (dist_dir / f"{region_id}-places.json").write_text("[]", encoding="utf-8")
        btg.build_graph(
            osm_file,
            bounds,
            None,
            dist_dir / f"{region_id}-graph.sqlite",
            _flat_elevation,
            region_id,
            emit_junctions=emit_junctions,
            regions_file=regions_file,
            source_snapshot=snapshot if emit_junctions else None,
        )
    return dist_dir


def _build_expectations_file(path: Path) -> Path:
    data = {
        "region-a__region-b": {
            "minSharedJunctions": 6,
            "expectedReachable": [
                {
                    "name": "main-trail-cross-border",
                    "start": {"region": "region-a", "lat": 46.010000, "lon": 13.002000},
                    "goal": {"region": "region-b", "lat": 46.010000, "lon": 13.018000},
                    "expectedDistanceM": 1235.66,
                    "toleranceM": 1.0,
                },
                {
                    "name": "parallel-trail-405",
                    "start": {"region": "region-a", "lat": 46.009920, "lon": 13.004000},
                    "goal": {"region": "region-b", "lat": 46.009920, "lon": 13.016000},
                    "expectedDistanceM": 926.74,
                    "toleranceM": 1.0,
                },
            ],
            "expectedUnreachable": [
                {
                    "name": "close-parallel-trails-must-not-jump",
                    "start": {"region": "region-a", "lat": 46.010000, "lon": 13.002000},
                    "goal": {"region": "region-b", "lat": 46.009920, "lon": 13.016000},
                }
            ],
        }
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_content_addressed_catalog_and_graph_only_updates(tmp_path: Path) -> None:
    regions_file = _write_regions_file(tmp_path / "regions.json")
    dist_full = _build_full_dist(tmp_path / "v1", regions_file, emit_junctions=False)
    catalog_v1 = gc.build_catalog(dist_full, BASE_URL, regions_file=regions_file)
    assert len(catalog_v1) == 3

    for entry in catalog_v1:
        sha = entry["graphSha256"]
        assert entry["graphSchemaVersion"] == 1
        assert entry["graphUrl"] == f"{BASE_URL}/{entry['id']}-graph-{sha}.sqlite"
        assert entry["graphSizeBytes"] == (dist_full / f"{entry['id']}-graph.sqlite").stat().st_size

    existing_path = tmp_path / "existing.json"
    existing_path.write_text(json.dumps(catalog_v1), encoding="utf-8")

    # Standalone graph-only update preserves all non-graph fields and untouched entries verbatim.
    graph_only_dir = tmp_path / "graph-only"
    graph_only_dir.mkdir()
    osm_a = tmp_path / "a-new.osm"
    osm_a.write_text(XML_SHARED_A, encoding="utf-8")
    btg.build_graph(
        osm_a,
        BOUNDS_A,
        None,
        graph_only_dir / "region-a-graph.sqlite",
        _flat_elevation,
        "region-a",
        emit_junctions=True,
        regions_file=regions_file,
        source_snapshot="ci-run:200",
    )
    updated = gc.build_catalog(
        graph_only_dir,
        BASE_URL,
        regions_file=regions_file,
        existing_catalog=existing_path,
        preserve_untouched=True,
    )
    by_id_v1 = {e["id"]: e for e in catalog_v1}
    by_id_v2 = {e["id"]: e for e in updated}
    assert by_id_v2["region-b"] == by_id_v1["region-b"]
    assert by_id_v2["region-iso"] == by_id_v1["region-iso"]
    for key in ("downloadUrl", "sha256Checksum", "terrainUrl", "terrainSha256", "placesUrl"):
        assert by_id_v2["region-a"][key] == by_id_v1["region-a"][key]
    assert by_id_v2["region-a"]["graphSha256"] != by_id_v1["region-a"]["graphSha256"]
    assert by_id_v2["region-a"]["graphUrl"].endswith(
        f"region-a-graph-{by_id_v2['region-a']['graphSha256']}.sqlite"
    )

    # Error cases: missing existing entry, unknown region, duplicate graphs, digest mismatch, dropped region.
    with pytest.raises(ValueError, match="Graph-only update requires an existing catalog entry"):
        gc.build_catalog(graph_only_dir, BASE_URL, regions_file=regions_file)

    unknown_dir = tmp_path / "unknown"
    unknown_dir.mkdir()
    (unknown_dir / "ghost-graph.sqlite").write_bytes(b"sqlite")
    with pytest.raises(ValueError, match="Unknown graph-only region: ghost"):
        gc.build_catalog(unknown_dir, BASE_URL, regions_file=regions_file, existing_catalog=existing_path)

    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    src_graph = graph_only_dir / "region-a-graph.sqlite"
    src_sha = gc.compute_sha256(src_graph)
    (dup_dir / "region-a-graph.sqlite").write_bytes(src_graph.read_bytes())
    (dup_dir / f"region-a-graph-{src_sha}.sqlite").write_bytes(src_graph.read_bytes())
    with pytest.raises(ValueError, match="Multiple graph artifacts"):
        gc.find_graph_file(dup_dir, "region-a")

    bad_sha_dir = tmp_path / "bad-sha"
    bad_sha_dir.mkdir()
    (bad_sha_dir / f"region-a-graph-{'0' * 64}.sqlite").write_bytes(src_graph.read_bytes())
    with pytest.raises(ValueError, match="digest mismatch"):
        gc.find_graph_file(bad_sha_dir, "region-a")

    # preserve_untouched rejects removing an existing region.
    reduced_existing = tmp_path / "reduced-existing.json"
    reduced_existing.write_text(json.dumps([*catalog_v1, {"id": "removed-region"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="would remove existing regions"):
        gc.build_catalog(
            graph_only_dir,
            BASE_URL,
            regions_file=regions_file,
            existing_catalog=reduced_existing,
            preserve_untouched=True,
        )


def test_compute_obsolete_assets_retains_previous_graphs_and_terrains() -> None:
    prev_catalog = [
        {
            "id": "region-a",
            "downloadUrl": f"{BASE_URL}/region-a.pmtiles",
            "graphUrl": f"{BASE_URL}/region-a-graph.sqlite",
            "terrainUrl": f"{BASE_URL}/region-a-terrain-{'1' * 64}.pmtiles",
        }
    ]
    new_catalog = [
        {
            "id": "region-a",
            "downloadUrl": f"{BASE_URL}/region-a.pmtiles",
            "graphUrl": f"{BASE_URL}/region-a-graph-{'2' * 64}.sqlite",
            "terrainUrl": f"{BASE_URL}/region-a-terrain-{'3' * 64}.pmtiles",
        }
    ]
    release_assets = [
        "catalog.json",
        "catalog-previous.json",
        "region-a.pmtiles",
        "region-a-graph.sqlite",
        f"region-a-graph-{'0' * 64}.sqlite",
        f"region-a-graph-{'2' * 64}.sqlite",
        f"region-a-terrain-{'1' * 64}.pmtiles",
        f"region-a-terrain-{'3' * 64}.pmtiles",
        "old-region.pmtiles",
    ]
    obsolete = gc.compute_obsolete_assets(release_assets, new_catalog, prev_catalog)
    assert obsolete == ["old-region.pmtiles", f"region-a-graph-{'0' * 64}.sqlite"]


def test_full_and_partial_indexed_dry_runs_and_rollback(tmp_path: Path) -> None:
    regions_file = _write_regions_file(tmp_path / "regions.json")
    expectations_file = _build_expectations_file(tmp_path / "expectations.json")

    # 1. Plain-v1 baseline published into a local release store.
    dist_v1 = _build_full_dist(tmp_path / "build-v1", regions_file, emit_junctions=False)
    pub_v1 = tmp_path / "pub-v1"
    gr.stage_release_bundle(
        dist_dir=dist_v1,
        publication_dir=pub_v1,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a", "region-b", "region-iso"],
        is_full_build=True,
        expect_indexed=False,
    )
    release_v1_dir = tmp_path / "release-v1"
    store_v1 = gr.LocalReleaseStore(release_v1_dir)
    gr.publish_release_bundle(store_v1, pub_v1, base_url=BASE_URL, is_full_build=True)
    catalog_v1_path = release_v1_dir / "catalog.json"
    catalog_v1 = json.loads(catalog_v1_path.read_text(encoding="utf-8"))

    # 2. Full indexed v1 build staged + dry-run against plain-v1 baseline.
    dist_v2 = _build_full_dist(tmp_path / "build-v2", regions_file, emit_junctions=True, snapshot="ci-run:200")
    pub_v2 = tmp_path / "pub-v2"
    staged_v2 = gr.stage_release_bundle(
        dist_dir=dist_v2,
        publication_dir=pub_v2,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a", "region-b", "region-iso"],
        is_full_build=True,
        existing_catalog_path=catalog_v1_path,
        expect_indexed=True,
        expectations_path=expectations_file,
    )
    report_v2 = staged_v2["report"]
    assert report_v2["status"] == "pass"
    assert report_v2["summary"]["verifiedGraphs"] == 3
    assert report_v2["summary"]["verifiedPairs"] == 1
    assert report_v2["summary"]["totalSharedJunctions"] == 6
    assert report_v2["summary"]["totalRejectedProximityFalseMatches"] > 0
    assert report_v2["summary"]["totalReachableChecks"] == 2
    assert report_v2["summary"]["totalUnreachableChecks"] == 1
    iso_report = next(g for g in report_v2["graphs"] if g["regionId"] == "region-iso")
    assert iso_report["indexed"] is True
    assert iso_report["junctionCount"] == 0

    dry_full = gr.run_dry_run_simulation(
        pub_v2,
        base_url=BASE_URL,
        is_full_build=True,
        existing_catalog_path=catalog_v1_path,
        existing_assets_dir=release_v1_dir,
    )
    assert dry_full["failureBetweenUploadAndSwitch"] == "pass"
    assert dry_full["rollbackCheck"] == "pass"
    assert dry_full["previousGraphUrlsVerified"] == 3

    # Commit v2 into release_v2_dir so we can run a partial rebuild on top of it.
    release_v2_dir = tmp_path / "release-v2"
    store_v2 = gr.LocalReleaseStore(release_v2_dir)
    for asset in release_v1_dir.iterdir():
        if asset.is_file():
            store_v2.upload_asset(asset, name=asset.name, clobber=True)
    gr.publish_release_bundle(
        store_v2,
        pub_v2,
        base_url=BASE_URL,
        is_full_build=True,
        previous_catalog_path=catalog_v1_path,
    )
    catalog_v2_path = release_v2_dir / "catalog.json"
    catalog_v2 = json.loads(catalog_v2_path.read_text(encoding="utf-8"))
    # Plain-v1 graph assets remain resolvable after full-build cleanup.
    gr.verify_catalog_graph_urls_resolvable(store_v2, catalog_v1, BASE_URL)

    # 3. Single-region partial rebuild of region-a against pinned region-b.
    pinned_dir = tmp_path / "pinned"
    fetched = gr.fetch_pinned_neighbors(
        regions_file=regions_file,
        selected_regions=["region-a"],
        existing_catalog_path=catalog_v2_path,
        out_dir=pinned_dir,
        base_url=BASE_URL,
        source_dir=release_v2_dir,
    )
    assert len(fetched) == 1 and fetched[0].startswith("region-b-graph-")

    partial_dist = tmp_path / "partial-dist"
    partial_dist.mkdir()
    osm_a_v3 = tmp_path / "a-v3.osm"
    osm_a_v3.write_text(XML_SHARED_A, encoding="utf-8")
    btg.build_graph(
        osm_a_v3,
        BOUNDS_A,
        None,
        partial_dist / "region-a-graph.sqlite",
        _flat_elevation,
        "region-a",
        emit_junctions=True,
        regions_file=regions_file,
        source_snapshot="ci-run:300",
    )
    pub_v3 = tmp_path / "pub-v3"
    staged_v3 = gr.stage_release_bundle(
        dist_dir=partial_dist,
        publication_dir=pub_v3,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a"],
        is_full_build=False,
        existing_catalog_path=catalog_v2_path,
        pinned_dir=pinned_dir,
        expect_indexed=True,
        artifact_mode="graph-only",
        expectations_path=expectations_file,
    )
    by_id_v2 = {e["id"]: e for e in catalog_v2}
    by_id_v3 = {e["id"]: e for e in staged_v3["catalog"]}
    assert by_id_v3["region-b"] == by_id_v2["region-b"]
    assert by_id_v3["region-iso"] == by_id_v2["region-iso"]
    assert by_id_v3["region-a"]["graphUrl"] != by_id_v2["region-a"]["graphUrl"]
    assert staged_v3["report"]["pairs"][0]["sameSnapshot"] is False

    dry_partial = gr.run_dry_run_simulation(
        pub_v3,
        base_url=BASE_URL,
        is_full_build=False,
        existing_catalog_path=catalog_v2_path,
        existing_assets_dir=release_v2_dir,
    )
    assert dry_partial["failureBetweenUploadAndSwitch"] == "pass"
    assert dry_partial["rollbackCheck"] == "pass"
    assert dry_partial["previousGraphUrlsVerified"] == 3

    # CI partial dry-run omits existing_assets_dir: verify only staged graphs against
    # the temp store and confirm untouched regions keep identical graph metadata.
    dry_partial_ci = gr.run_dry_run_simulation(
        pub_v3,
        base_url=BASE_URL,
        is_full_build=False,
        existing_catalog_path=catalog_v2_path,
    )
    assert dry_partial_ci["status"] == "pass"
    assert dry_partial_ci["failureBetweenUploadAndSwitch"] == "pass"
    assert dry_partial_ci["previousAssetsSeeded"] is False
    assert dry_partial_ci["rollbackCheck"] == "skipped_missing_existing_assets"
    assert len(dry_partial_ci["verifiedNewGraphs"]) == 1
    assert dry_partial_ci["verifiedNewGraphs"][0].startswith("region-a-graph-")
    assert dry_partial_ci["untouchedGraphsPreserved"] == 2

    # 4. 3rd-generation full build retains v3 + v2 graphs and prunes v1 graphs.
    dist_v3_full = _build_full_dist(tmp_path / "build-v3-full", regions_file, emit_junctions=True, snapshot="ci-run:400")
    pub_v3_full = tmp_path / "pub-v3-full"
    gr.stage_release_bundle(
        dist_dir=dist_v3_full,
        publication_dir=pub_v3_full,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a", "region-b", "region-iso"],
        is_full_build=True,
        existing_catalog_path=catalog_v2_path,
        expect_indexed=True,
    )
    publish_res = gr.publish_release_bundle(
        store_v2,
        pub_v3_full,
        base_url=BASE_URL,
        is_full_build=True,
        previous_catalog_path=catalog_v2_path,
    )
    v1_graph_names = {gc.extract_asset_name(e["graphUrl"]) for e in catalog_v1}
    assert v1_graph_names.issubset(set(publish_res["pruned"]))
    gr.verify_catalog_graph_urls_resolvable(store_v2, catalog_v2, BASE_URL)


def test_validation_fails_closed_on_bad_evidence_drift_and_size(tmp_path: Path) -> None:
    regions_file = _write_regions_file(tmp_path / "regions.json")
    all_regions = btg.load_region_bounds(regions_file)
    dist = _build_full_dist(tmp_path / "dist", regions_file, emit_junctions=True, snapshot="ci-run:100")

    # Missing pinned neighbor fails partial staging.
    partial_dist = tmp_path / "partial"
    partial_dist.mkdir()
    (partial_dist / "region-a-graph.sqlite").write_bytes((dist / "region-a-graph.sqlite").read_bytes())
    catalog_v1 = gc.build_catalog(dist, BASE_URL, regions_file=regions_file)
    existing_path = tmp_path / "existing.json"
    existing_path.write_text(json.dumps(catalog_v1), encoding="utf-8")
    with pytest.raises(ValueError, match="requires pinned adjacent artifacts"):
        gr.stage_release_bundle(
            dist_dir=partial_dist,
            publication_dir=tmp_path / "pub-missing",
            base_url=BASE_URL,
            regions_file=regions_file,
            selected_regions=["region-a"],
            is_full_build=False,
            existing_catalog_path=existing_path,
            expect_indexed=True,
            artifact_mode="graph-only",
        )

    # Tampered pinned neighbor checksum fails.
    pinned_dir = tmp_path / "pinned-bad"
    pinned_dir.mkdir()
    entry_b = next(e for e in catalog_v1 if e["id"] == "region-b")
    bad_b = pinned_dir / gc.extract_asset_name(entry_b["graphUrl"])
    raw_b = bytearray((dist / "region-b-graph.sqlite").read_bytes())
    raw_b[-1] ^= 0xFF
    bad_b.write_bytes(bytes(raw_b))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        gr.stage_release_bundle(
            dist_dir=partial_dist,
            publication_dir=tmp_path / "pub-bad-pin",
            base_url=BASE_URL,
            regions_file=regions_file,
            selected_regions=["region-a"],
            is_full_build=False,
            existing_catalog_path=existing_path,
            pinned_dir=pinned_dir,
            expect_indexed=True,
            artifact_mode="graph-only",
        )

    # Same-snapshot drift > 0.5 m fails; cross-snapshot drift <= 5.0 m passes.
    drifted_b = tmp_path / "drifted-b.sqlite"
    drifted_b.write_bytes((dist / "region-b-graph.sqlite").read_bytes())
    with sqlite3.connect(drifted_b) as conn:
        conn.execute("UPDATE nodes SET lat_e6 = lat_e6 + 10 WHERE id IN (SELECT node_id FROM shared_junctions WHERE osm_node_id = 12000000003)")
        conn.execute("UPDATE shared_junctions SET lat_e6 = lat_e6 + 10 WHERE osm_node_id = 12000000003")
        conn.commit()
    rep_a = gr.inspect_graph_artifact(dist / "region-a-graph.sqlite", "region-a", all_regions, expect_indexed=True)
    rep_b_same = gr.inspect_graph_artifact(drifted_b, "region-b", all_regions, expect_indexed=True)
    with pytest.raises(ValueError, match="exceeding 0.5 m"):
        gr.verify_neighbor_pair(rep_a, dist / "region-a-graph.sqlite", rep_b_same, drifted_b, all_regions)

    rep_b_cross = dict(rep_b_same)
    rep_b_cross["junctionSourceSnapshot"] = "ci-run:999"
    pair_ok = gr.verify_neighbor_pair(rep_a, dist / "region-a-graph.sqlite", rep_b_cross, drifted_b, all_regions)
    assert pair_ok["status"] == "pass"
    assert pair_ok["sameSnapshot"] is False
    assert 0.5 < pair_ok["maxCoordDeltaM"] <= 5.0

    # Mixed legacy neighbor fails when required indexed, passes with explicit fallback opt-in.
    plain_b = tmp_path / "plain-b.sqlite"
    osm_b = tmp_path / "b.osm"
    osm_b.write_text(XML_SHARED_B, encoding="utf-8")
    btg.build_graph(osm_b, BOUNDS_B, None, plain_b, _flat_elevation, "region-b", emit_junctions=False)
    rep_b_plain = gr.inspect_graph_artifact(plain_b, "region-b", all_regions, expect_indexed=False)
    with pytest.raises(ValueError, match="Missing indexed neighbor evidence"):
        gr.verify_neighbor_pair(rep_a, dist / "region-a-graph.sqlite", rep_b_plain, plain_b, all_regions)
    mixed = gr.verify_neighbor_pair(
        rep_a,
        dist / "region-a-graph.sqlite",
        rep_b_plain,
        plain_b,
        all_regions,
        require_indexed_neighbors=False,
    )
    assert mixed["pairMode"] == "mixed_legacy_fallback"

    # Plain-v1 check rejects indexed graph.
    with pytest.raises(ValueError, match="must not contain junction extension"):
        gr.inspect_graph_artifact(dist / "region-a-graph.sqlite", "region-a", all_regions, expect_indexed=False)

    # Size cap rejection.
    with pytest.raises(ValueError, match="exceeding cap"):
        gr.inspect_graph_artifact(
            dist / "region-a-graph.sqlite",
            "region-a",
            all_regions,
            expect_indexed=True,
            max_graph_bytes=1024,
        )

    # Incompatible coverage bounds mismatch fails.
    bad_cov_b = tmp_path / "bad-cov-b.sqlite"
    bad_cov_b.write_bytes((dist / "region-b-graph.sqlite").read_bytes())
    with sqlite3.connect(bad_cov_b) as conn:
        conn.execute("UPDATE junction_coverage SET max_lon_e6 = max_lon_e6 + 1000 WHERE neighbor_region_id = 'region-a'")
        bad_nbs = [("region-a", (BOUNDS_A[0] * 1_000_000, BOUNDS_A[1] * 1_000_000, BOUNDS_A[2] * 1_000_000 + 1000, BOUNDS_A[3] * 1_000_000))]
        bad_fp = btg.compute_coverage_fingerprint(
            "region-b",
            btg.quantize_bounds_e6(BOUNDS_B),
            round(btg.JUNCTION_OVERLAP_BUFFER_DEG * btg.COORD_SCALE),
            [(rid, tuple(int(round(v)) for v in b)) for rid, b in bad_nbs],
        )
        conn.execute("UPDATE meta SET value = ? WHERE key = 'junction_coverage_fingerprint'", (bad_fp,))
        conn.commit()
    with pytest.raises(ValueError, match="junction_coverage does not match regions.json"):
        gr.inspect_graph_artifact(bad_cov_b, "region-b", all_regions, expect_indexed=True)

    # minSharedJunctions, expectedReachable, and expectedUnreachable negative checks.
    with pytest.raises(ValueError, match="below required minimum"):
        gr.verify_neighbor_pair(
            rep_a,
            dist / "region-a-graph.sqlite",
            rep_b_cross,
            drifted_b,
            all_regions,
            expectation={"minSharedJunctions": 999},
        )
    with pytest.raises(ValueError, match="Expected reachable crossing failed"):
        gr.verify_neighbor_pair(
            rep_a,
            dist / "region-a-graph.sqlite",
            rep_b_cross,
            drifted_b,
            all_regions,
            expectation={
                "expectedReachable": [
                    {
                        "name": "parallel-disconnected",
                        "start": {"region": "region-a", "lat": 46.010000, "lon": 13.002000},
                        "goal": {"region": "region-b", "lat": 46.009920, "lon": 13.016000},
                    }
                ]
            },
        )
    with pytest.raises(ValueError, match="Expected unreachable false-match pair connected"):
        gr.verify_neighbor_pair(
            rep_a,
            dist / "region-a-graph.sqlite",
            rep_b_cross,
            drifted_b,
            all_regions,
            expectation={
                "expectedUnreachable": [
                    {
                        "name": "actually-connected",
                        "start": {"region": "region-a", "lat": 46.010000, "lon": 13.002000},
                        "goal": {"region": "region-b", "lat": 46.010000, "lon": 13.018000},
                    }
                ]
            },
        )

    # Size regression ratio rejection.
    tiny_prev = _write_json(
        tmp_path / "tiny-prev.json",
        [{**e, "graphSizeBytes": 1000} if e["id"] == "region-a" else e for e in catalog_v1],
    )
    with pytest.raises(ValueError, match="regression ratio"):
        gr.stage_release_bundle(
            dist_dir=partial_dist,
            publication_dir=tmp_path / "pub-regress",
            base_url=BASE_URL,
            regions_file=regions_file,
            selected_regions=["region-a"],
            is_full_build=False,
            existing_catalog_path=tiny_prev,
            pinned_dir=_stage_valid_pin(tmp_path / "valid-pin", dist, entry_b),
            expect_indexed=True,
            artifact_mode="graph-only",
            max_size_regression_ratio=0.1,
        )


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _stage_valid_pin(pin_dir: Path, dist: Path, entry_b: dict) -> Path:
    pin_dir.mkdir(parents=True, exist_ok=True)
    dest = pin_dir / gc.extract_asset_name(entry_b["graphUrl"])
    dest.write_bytes((dist / "region-b-graph.sqlite").read_bytes())
    return pin_dir


def test_publish_aborts_on_corrupt_asset_drift_and_rolls_back_readback_failure(tmp_path: Path) -> None:
    regions_file = _write_regions_file(tmp_path / "regions.json")
    dist_v1 = _build_full_dist(tmp_path / "v1", regions_file, emit_junctions=False)
    pub_v1 = tmp_path / "pub-v1"
    gr.stage_release_bundle(
        dist_dir=dist_v1,
        publication_dir=pub_v1,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a", "region-b", "region-iso"],
        is_full_build=True,
        expect_indexed=False,
    )

    store_dir = tmp_path / "store"
    base_store = gr.LocalReleaseStore(store_dir)
    gr.publish_release_bundle(base_store, pub_v1, base_url=BASE_URL, is_full_build=True)
    prev_catalog_path = tmp_path / "prev-catalog.json"
    prev_bytes = (store_dir / "catalog.json").read_bytes()
    prev_catalog_path.write_bytes(prev_bytes)

    dist_v2 = _build_full_dist(tmp_path / "v2", regions_file, emit_junctions=True, snapshot="ci-run:200")
    pub_v2 = tmp_path / "pub-v2"
    staged_v2 = gr.stage_release_bundle(
        dist_dir=dist_v2,
        publication_dir=pub_v2,
        base_url=BASE_URL,
        regions_file=regions_file,
        selected_regions=["region-a", "region-b", "region-iso"],
        is_full_build=True,
        existing_catalog_path=prev_catalog_path,
        expect_indexed=True,
    )
    corrupt_target = staged_v2["report"]["graphs"][0]["assetName"]

    def _clone_base_store(name: str) -> Path:
        cloned = tmp_path / name
        cloned.mkdir(parents=True, exist_ok=True)
        for item in store_dir.iterdir():
            if item.is_file():
                (cloned / item.name).write_bytes(item.read_bytes())
        return cloned

    # 1. Corrupted uploaded asset fails pre-switch check BEFORE touching catalog.json.
    corrupt_dir = _clone_base_store("store-corrupt")
    corrupt_store = gr.LocalReleaseStore(corrupt_dir, corrupt_asset_on_upload=corrupt_target)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        gr.publish_release_bundle(
            corrupt_store,
            pub_v2,
            base_url=BASE_URL,
            is_full_build=True,
            previous_catalog_path=prev_catalog_path,
        )
    assert (corrupt_dir / "catalog.json").read_bytes() == prev_bytes

    # 2. Failed post-switch catalog readback triggers automatic rollback.
    readback_dir = _clone_base_store("store-readback")
    bad_readback_store = gr.LocalReleaseStore(readback_dir, fail_catalog_readback=True)
    with pytest.raises(RuntimeError, match="readback"):
        gr.publish_release_bundle(
            bad_readback_store,
            pub_v2,
            base_url=BASE_URL,
            is_full_build=True,
            previous_catalog_path=prev_catalog_path,
        )
    assert (readback_dir / "catalog.json").read_bytes() == prev_bytes

    # 3. Concurrent catalog snapshot drift aborts before upload/switch.
    drift_dir = _clone_base_store("store-drift")
    drift_store = gr.LocalReleaseStore(drift_dir)
    stale_prev = tmp_path / "stale-prev.json"
    stale_prev.write_bytes(b"[]\n")
    with pytest.raises(RuntimeError, match="changed since snapshot"):
        gr.publish_release_bundle(
            drift_store,
            pub_v2,
            base_url=BASE_URL,
            is_full_build=True,
            previous_catalog_path=stale_prev,
        )


def test_build_maps_workflow_enables_junctions_by_default_and_uses_graph_release() -> None:
    workflow = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "build-maps.yml").read_text(
        encoding="utf-8"
    )
    emit_block = workflow.split("emit_junctions:\n", 1)[1].split("dry_run:\n", 1)[0]
    dry_run_block = workflow.split("dry_run:\n", 1)[1].split("schedule:\n", 1)[0]
    assert "default: true" in emit_block
    assert "default: false" in dry_run_block
    assert 'emit_junctions = (raw_emit != "false") if is_dispatch else True' in workflow
    assert "--emit-junctions" in workflow
    assert "--source-snapshot" not in workflow
    assert "ci-run:" not in workflow
    assert "graph_release.py fetch-pinned-neighbors" in workflow
    assert "graph_release.py stage" in workflow
    assert "graph_release.py dry-run" in workflow
    assert "graph_release.py publish-github" in workflow
    assert "name: graph-release-report" in workflow
