from __future__ import annotations

import heapq
import json
import sqlite3
import sys
from array import array
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_trail_graph as btg  # noqa: E402

OSM_XML = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" lat="46.000" lon="13.000"/>
  <node id="2" lat="46.000" lon="13.002"/>
  <node id="3" lat="46.000" lon="13.004"/>
  <node id="4" lat="46.000" lon="13.006"/>
  <node id="5" lat="46.000" lon="13.008"/>
  <node id="6" lat="46.003" lon="13.004"/>
  <node id="7" lat="46.006" lon="13.004"/>
  <node id="8" lat="46.006" lon="13.010"/>
  <node id="9" lat="46.050" lon="13.000"/>
  <node id="10" lat="46.0005" lon="13.000"/>
  <node id="11" lat="46.050" lon="13.0005"/>
  <node id="12" lat="45.990" lon="13.000"/>
  <node id="13" lat="45.990" lon="13.008"/>
  <way id="100">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="5"/>
    <tag k="highway" v="path"/><tag k="ref" v="404"/><tag k="sac_scale" v="mountain_hiking"/><tag k="name" v="Sentiero Test"/>
  </way>
  <way id="101">
    <nd ref="3"/><nd ref="6"/><nd ref="7"/>
    <tag k="highway" v="track"/>
  </way>
  <way id="102">
    <nd ref="7"/><nd ref="8"/>
    <tag k="highway" v="residential"/>
  </way>
  <way id="103">
    <nd ref="9"/><nd ref="11"/>
    <tag k="highway" v="path"/>
  </way>
  <way id="104">
    <nd ref="12"/><nd ref="13"/>
    <tag k="highway" v="path"/><tag k="foot" v="no"/>
  </way>
  <way id="105">
    <nd ref="1"/><nd ref="10"/>
    <tag k="highway" v="motorway"/>
  </way>
</osm>
"""

BOUNDS = (12.9, 45.9, 13.1, 46.1)


def slope_elevation(lat: float, lon: float) -> float:
    return (lon - 13.0) * 10000.0


@pytest.fixture()
def graph(tmp_path: Path) -> sqlite3.Connection:
    pbf = tmp_path / "test.osm"
    pbf.write_text(OSM_XML, encoding="utf-8")
    places = tmp_path / "places.json"
    places.write_text(
        json.dumps(
            [
                {"n": "Rifugio Vicino", "c": "alpine_hut", "lat": 46.0004, "lon": 13.0082, "e": 1900},
                {"n": "Cima Lontana", "c": "peak", "lat": 46.08, "lon": 13.08},
            ]
        ),
        encoding="utf-8",
    )
    out = tmp_path / "graph.sqlite"
    btg.build_graph(pbf, BOUNDS, places, out, slope_elevation, "test-region")
    conn = sqlite3.connect(out)
    yield conn
    conn.close()


def test_varint_geometry_roundtrip() -> None:
    vertices = [(46_000_000, 13_000_000, 100), (45_999_500, 13_002_000, -20), (46_000_100, 12_999_000, 2500)]
    assert btg.decode_geometry(btg.encode_geometry(vertices)) == vertices


def test_ascent_descent_uses_hysteresis() -> None:
    assert btg.ascent_descent([0, 1, 0, 1, 0]) == (0.0, 0.0)
    assert btg.ascent_descent([0, 10, 4, 9]) == (15.0, 6.0)


def test_graph_topology_and_exclusions(graph: sqlite3.Connection) -> None:
    meta = dict(graph.execute("SELECT key, value FROM meta"))
    assert meta["schema_version"] == "1"
    assert meta["region_id"] == "test-region"
    assert meta["edge_count"] == "4"
    # path split at junction (node 3) + track + residential; tiny island, foot=no, motorway dropped
    assert graph.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 4
    assert graph.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 5
    surfaces = sorted(row[0] for row in graph.execute("SELECT surface FROM edges"))
    assert surfaces == ["path", "path", "road", "track"]


def test_edge_attributes_and_elevation(graph: sqlite3.Connection) -> None:
    row = graph.execute(
        "SELECT grade, ref, name, ascent_m, descent_m, length_m, geometry FROM edges "
        "WHERE ref = '404' ORDER BY id LIMIT 1"
    ).fetchone()
    grade, ref, name, ascent, descent, length, geometry = row
    assert (grade, ref, name) == ("E", "404", "Sentiero Test")
    assert descent == 0
    assert ascent > 0
    assert 280 < length < 320
    vertices = btg.decode_geometry(geometry)
    assert vertices[0][:2] == (46_000_000, 13_000_000)
    assert vertices[-1][1] == 13_004_000
    assert vertices[-1][2] == 40


def test_edges_are_indexed_by_grid_cells(graph: sqlite3.Connection) -> None:
    cell = btg.cell_key(*btg.cell_index(46.000, 13.000))
    assert graph.execute("SELECT COUNT(*) FROM edge_cells WHERE cell = ?", (cell,)).fetchone()[0] >= 1


def test_pois_snap_to_nodes_within_radius(graph: sqlite3.Connection) -> None:
    rows = {r[0]: r for r in graph.execute("SELECT name, kind, ele, node_id FROM pois")}
    assert rows["Rifugio Vicino"][3] is not None
    assert rows["Rifugio Vicino"][2] == 1900
    assert rows["Cima Lontana"][3] is None


def test_hgt_bilinear_interpolation(tmp_path: Path) -> None:
    side = 1201
    samples = array("h", [col for _row in range(side) for col in range(side)])
    samples.byteswap()  # tests run on little-endian CI; HGT is big-endian
    (tmp_path / "N46E013.hgt").write_bytes(samples.tobytes())
    dem = btg.HgtDem(tmp_path)
    assert dem.elevation(46.5, 13.5) == pytest.approx(600.0, abs=0.01)
    assert dem.tile_name(46, 13) == "N46E013"


def test_simplify_polyline_drops_collinear_points_and_keeps_corners() -> None:
    straight = [(46.0, 13.0 + i * 0.0001) for i in range(10)]
    assert btg.simplify_polyline(straight) == [straight[0], straight[-1]]
    corner = [(46.0, 13.0), (46.0, 13.001), (46.001, 13.001)]
    assert btg.simplify_polyline(corner) == corner


def test_prune_far_roads_keeps_roads_near_trails_only() -> None:
    trail = {"grade": "E", "surface": "path"}
    track = {"grade": "", "surface": "track"}
    road = {"grade": "", "surface": "road"}
    edges = [
        (trail, 1, 2, [], 100.0),
        (road, 2, 3, [], 800.0),
        (road, 3, 4, [], 500.0),
        (road, 4, 5, [], 500.0),
        (track, 2, 10, [], 1200.0),
        (track, 10, 11, [], 600.0),
        (track, 11, 12, [], 600.0),
        (road, 10, 20, [], 300.0),
        (track, 12, 13, [], 600.0),
    ]
    kept = btg.prune_far_roads(edges)
    assert btg.MAX_ROAD_DISTANCE_FROM_TRAIL_M == 1000.0
    assert btg.MAX_TRACK_DISTANCE_FROM_TRAIL_M == 2000.0
    # Roads: node 2 (0 m) and node 3 (800 m <= 1000 m) keep 2->3 and 3->4; node 4 (> 1000 m) drops 4->5.
    assert edges[0] in kept and edges[1] in kept and edges[2] in kept
    assert edges[3] not in kept
    # Tracks: node 10 (1200 m <= 2000 m) and node 11 (1800 m <= 2000 m) keep 2->10, 10->11, and 11->12;
    # node 12 (> 2000 m) drops 12->13, and road 10->20 branching off a track at 1200 m (> 1000 m) is dropped.
    assert edges[4] in kept and edges[5] in kept and edges[6] in kept
    assert edges[7] not in kept
    assert edges[8] not in kept


def test_non_hiking_footways_excluded_unless_tagged_or_in_relation() -> None:
    assert not btg.is_walkable({"highway": "footway", "footway": "sidewalk"})
    assert not btg.is_walkable({"highway": "footway", "footway": "crossing"})
    assert not btg.is_walkable({"highway": "footway", "footway": "access_aisle"})
    assert not btg.is_walkable({"highway": "path", "indoor": "yes"})
    assert not btg.is_walkable({"highway": "footway", "indoor": "yes"})
    assert btg.is_walkable({"highway": "footway"})
    assert btg.is_walkable({"highway": "footway", "footway": "crossing"}, in_hiking_relation=True)
    assert btg.is_walkable({"highway": "footway", "footway": "crossing", "sac_scale": "hiking"})
    assert btg.is_walkable({"highway": "footway", "footway": "sidewalk", "cai_scale": "T"})


def test_paved_urban_paths_do_not_seed_far_roads(tmp_path: Path) -> None:
    xml = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <!-- Real trail near (46.000, 13.000) with a nearby paved path and nearby lit path -->
  <node id="1" lat="46.000" lon="13.000"/>
  <node id="2" lat="46.000" lon="13.004"/>
  <node id="3" lat="46.003" lon="13.004"/>
  <node id="4" lat="46.003" lon="13.008"/>
  <node id="5" lat="46.000" lon="12.996"/>
  <!-- Isolated urban paved path + residential road > 1 km away -->
  <node id="11" lat="46.040" lon="13.000"/>
  <node id="12" lat="46.040" lon="13.004"/>
  <node id="13" lat="46.043" lon="13.004"/>
  <!-- Paved path in a hiking relation > 1 km away stays a seed -->
  <node id="21" lat="46.070" lon="13.000"/>
  <node id="22" lat="46.070" lon="13.004"/>
  <node id="23" lat="46.073" lon="13.004"/>
  <!-- Mixed surface (asphalt;gravel) path > 1 km away stays a seed -->
  <node id="31" lat="46.090" lon="13.000"/>
  <node id="32" lat="46.090" lon="13.004"/>
  <node id="33" lat="46.093" lon="13.004"/>
  <!-- Isolated lit path + street > 1 km away -->
  <node id="41" lat="46.110" lon="13.000"/>
  <node id="42" lat="46.110" lon="13.004"/>
  <node id="43" lat="46.113" lon="13.004"/>
  <!-- Isolated bicycle=designated path (without foot=designated) + street > 1 km away -->
  <node id="51" lat="46.130" lon="13.000"/>
  <node id="52" lat="46.130" lon="13.004"/>
  <node id="53" lat="46.133" lon="13.004"/>
  <!-- Shared bicycle=designated + foot=designated path > 1 km away stays a seed -->
  <node id="61" lat="46.150" lon="13.000"/>
  <node id="62" lat="46.150" lon="13.004"/>
  <node id="63" lat="46.153" lon="13.004"/>
  <way id="1">
    <nd ref="1"/><nd ref="2"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="name" v="Real Trail"/>
  </way>
  <way id="2">
    <nd ref="2"/><nd ref="3"/><nd ref="4"/>
    <tag k="highway" v="path"/><tag k="surface" v="asphalt"/><tag k="name" v="Near Paved Path"/>
  </way>
  <way id="3">
    <nd ref="1"/><nd ref="5"/>
    <tag k="highway" v="path"/><tag k="lit" v="yes"/><tag k="name" v="Near Lit Path"/>
  </way>
  <way id="11">
    <nd ref="11"/><nd ref="12"/>
    <tag k="highway" v="path"/><tag k="surface" v="asphalt"/><tag k="name" v="Urban Park Path"/>
  </way>
  <way id="12">
    <nd ref="12"/><nd ref="13"/>
    <tag k="highway" v="residential"/><tag k="name" v="Urban Street"/>
  </way>
  <way id="21">
    <nd ref="21"/><nd ref="22"/>
    <tag k="highway" v="path"/><tag k="surface" v="asphalt"/><tag k="name" v="Relation Paved Path"/>
  </way>
  <way id="22">
    <nd ref="22"/><nd ref="23"/>
    <tag k="highway" v="residential"/><tag k="name" v="Relation Connector"/>
  </way>
  <way id="31">
    <nd ref="31"/><nd ref="32"/>
    <tag k="highway" v="path"/><tag k="surface" v="asphalt;gravel"/><tag k="name" v="Mixed Surface Path"/>
  </way>
  <way id="32">
    <nd ref="32"/><nd ref="33"/>
    <tag k="highway" v="residential"/><tag k="name" v="Mixed Connector"/>
  </way>
  <way id="41">
    <nd ref="41"/><nd ref="42"/>
    <tag k="highway" v="path"/><tag k="lit" v="yes"/><tag k="name" v="Far Lit Path"/>
  </way>
  <way id="42">
    <nd ref="42"/><nd ref="43"/>
    <tag k="highway" v="residential"/><tag k="name" v="Far Lit Street"/>
  </way>
  <way id="51">
    <nd ref="51"/><nd ref="52"/>
    <tag k="highway" v="path"/><tag k="bicycle" v="designated"/><tag k="name" v="Far Bike Path"/>
  </way>
  <way id="52">
    <nd ref="52"/><nd ref="53"/>
    <tag k="highway" v="residential"/><tag k="name" v="Far Bike Street"/>
  </way>
  <way id="61">
    <nd ref="61"/><nd ref="62"/>
    <tag k="highway" v="path"/><tag k="bicycle" v="designated"/><tag k="foot" v="designated"/><tag k="name" v="Shared Multiuse Path"/>
  </way>
  <way id="62">
    <nd ref="62"/><nd ref="63"/>
    <tag k="highway" v="residential"/><tag k="name" v="Shared Connector"/>
  </way>
  <relation id="900">
    <member type="way" ref="21" role=""/>
    <tag k="type" v="route"/><tag k="route" v="hiking"/><tag k="ref" v="H1"/>
  </relation>
</osm>
"""
    pbf = tmp_path / "urban.osm"
    pbf.write_text(xml, encoding="utf-8")
    out = tmp_path / "urban.sqlite"
    counts = btg.build_graph(pbf, (12.9, 45.95, 13.1, 46.20), None, out, slope_elevation, "urban-test")
    assert counts["path_edges"] + counts["track_edges"] + counts["road_edges"] == counts["edges"]
    with sqlite3.connect(out) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM edges")}
    assert "Real Trail" in names
    assert "Near Paved Path" in names
    assert "Near Lit Path" in names
    assert "Urban Park Path" not in names
    assert "Urban Street" not in names
    assert "Far Lit Path" not in names
    assert "Far Lit Street" not in names
    assert "Far Bike Path" not in names
    assert "Far Bike Street" not in names
    assert "Relation Paved Path" in names
    assert "Relation Connector" in names
    assert "Mixed Surface Path" in names
    assert "Mixed Connector" in names
    assert "Shared Multiuse Path" in names
    assert "Shared Connector" in names


# ---------------------------------------------------------------------------
# P2-02: Versioned cross-region shared OSM junctions (contract fixtures)
# ---------------------------------------------------------------------------


def _flat_elevation(_lat: float, _lon: float) -> float:
    return 0.0


def _build_pair(
    tmp_path: Path,
    xml_a: str,
    xml_b: str,
    bounds_a: btg.Bounds,
    bounds_b: btg.Bounds,
    *,
    extra_regions: list[tuple[str, btg.Bounds]] | None = None,
    source_snapshot_a: str = "osm:2026-12-24t00:00:00z",
    source_snapshot_b: str = "osm:2026-12-24t00:00:00z",
) -> tuple[Path, Path, dict[str, set[int]], list[int]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pbf_a = tmp_path / "region-a.osm"
    pbf_b = tmp_path / "region-b.osm"
    pbf_a.write_text(xml_a, encoding="utf-8")
    pbf_b.write_text(xml_b, encoding="utf-8")
    out_a = tmp_path / "region-a-graph.sqlite"
    out_b = tmp_path / "region-b-graph.sqlite"
    all_regions = [("region-a", bounds_a), ("region-b", bounds_b), *(extra_regions or [])]
    buffer_e6 = round(btg.JUNCTION_OVERLAP_BUFFER_DEG * btg.COORD_SCALE)

    btg.build_graph(
        pbf_a,
        bounds_a,
        None,
        out_a,
        _flat_elevation,
        "region-a",
        emit_junctions=True,
        region_bounds=all_regions,
        source_snapshot=source_snapshot_a,
    )
    btg.build_graph(
        pbf_b,
        bounds_b,
        None,
        out_b,
        _flat_elevation,
        "region-b",
        emit_junctions=True,
        region_bounds=all_regions,
        source_snapshot=source_snapshot_b,
    )

    junctions: dict[str, set[int]] = {}
    for region_id, path, bounds in (("region-a", out_a, bounds_a), ("region-b", out_b, bounds_b)):
        with sqlite3.connect(path) as conn:
            btg.validate_junction_extension(conn, region_id, btg.quantize_bounds_e6(bounds), buffer_e6)
            junctions[region_id] = {
                row[0] for row in conn.execute("SELECT osm_node_id FROM shared_junctions").fetchall()
            }
    shared = sorted(junctions["region-a"] & junctions["region-b"])
    return out_a, out_b, junctions, shared


def _shortest_path_distance_exact(
    path_a: Path,
    path_b: Path,
    start: tuple[str, tuple[float, float]],
    goal: tuple[str, tuple[float, float]],
) -> float | None:
    """Joins two indexed graphs strictly by exact ``shared_junctions.osm_node_id`` (<= 5 m)."""
    adj: dict[tuple[str, int], list[tuple[tuple[str, int], float]]] = {}
    osm_to_nodes: dict[int, list[tuple[str, int, int, int]]] = {}
    endpoints: dict[tuple[str, int], tuple[int, int]] = {}

    for region_id, db_path in (("region-a", path_a), ("region-b", path_b)):
        with sqlite3.connect(db_path) as conn:
            for node_id, lat_e6, lon_e6 in conn.execute("SELECT id, lat_e6, lon_e6 FROM nodes"):
                endpoints[(region_id, node_id)] = (lat_e6, lon_e6)
            for u, v, length_m in conn.execute("SELECT from_node, to_node, length_m FROM edges"):
                adj.setdefault((region_id, u), []).append(((region_id, v), length_m))
                adj.setdefault((region_id, v), []).append(((region_id, u), length_m))
            for osm_id, node_id, lat_e6, lon_e6 in conn.execute(
                "SELECT osm_node_id, node_id, lat_e6, lon_e6 FROM shared_junctions"
            ):
                osm_to_nodes.setdefault(osm_id, []).append((region_id, node_id, lat_e6, lon_e6))

    for matches in osm_to_nodes.values():
        for i in range(len(matches)):
            reg_a, node_a, lat_a, lon_a = matches[i]
            for j in range(i + 1, len(matches)):
                reg_b, node_b, lat_b, lon_b = matches[j]
                if reg_a == reg_b:
                    continue
                dist = btg.haversine_m(lat_a / 1e6, lon_a / 1e6, lat_b / 1e6, lon_b / 1e6)
                if dist <= 5.0:
                    adj.setdefault((reg_a, node_a), []).append(((reg_b, node_b), dist))
                    adj.setdefault((reg_b, node_b), []).append(((reg_a, node_a), dist))

    def resolve_node(target: tuple[str, tuple[float, float]]) -> tuple[str, int]:
        region_id, (lat, lon) = target
        target_e6 = (round(lat * 1e6), round(lon * 1e6))
        for key, coord in endpoints.items():
            if key[0] == region_id and coord == target_e6:
                return key
        raise AssertionError(f"Endpoint not found in {region_id}: {target_e6}")

    start_key = resolve_node(start)
    goal_key = resolve_node(goal)
    dist_map = {start_key: 0.0}
    heap = [(0.0, start_key)]
    while heap:
        d, node = heapq.heappop(heap)
        if node == goal_key:
            return d
        if d > dist_map.get(node, float("inf")):
            continue
        for nxt, weight in adj.get(node, ()):
            nd = d + weight
            if nd < dist_map.get(nxt, float("inf")):
                dist_map[nxt] = nd
                heapq.heappush(heap, (nd, nxt))
    return None


def test_contract_fixture_1_shared_junction(tmp_path: Path) -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.007000"/>
  <node id="12000000003" lat="46.010000" lon="13.010000"/>
  <node id="12000000004" lat="46.010000" lon="13.013000"/>
  <node id="12000000005" lat="46.010000" lon="13.018000"/>
  <node id="12000000006" lat="46.013000" lon="13.010000"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/><nd ref="12000000004"/><nd ref="12000000005"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="101"/>
  </way>
  <way id="102">
    <nd ref="12000000003"/><nd ref="12000000006"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="102"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0120, 46.0200)
    bounds_b = (13.0080, 46.0000, 13.0200, 46.0200)
    out_a, out_b, junctions, shared = _build_pair(tmp_path, xml, xml, bounds_a, bounds_b)

    expected = {12000000002, 12000000003, 12000000004, 12000000006}
    assert junctions["region-a"] == expected
    assert junctions["region-b"] == expected
    assert set(shared) == expected

    n1 = ("region-a", (46.010000, 13.002000))
    n5 = ("region-b", (46.010000, 13.018000))
    n6 = ("region-b", (46.013000, 13.010000))
    assert _shortest_path_distance_exact(out_a, out_b, n1, n5) == pytest.approx(1235.66, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, n5, n1) == pytest.approx(1235.66, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, n1, n6) == pytest.approx(951.41, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, n6, n1) == pytest.approx(951.41, abs=0.5)


def test_contract_fixture_2_different_clipping(tmp_path: Path) -> None:
    xml_a = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000101" lat="46.010000" lon="13.002000"/>
  <node id="12000000102" lat="46.010000" lon="13.006500"/>
  <node id="12000000103" lat="46.010000" lon="13.010000"/>
  <node id="12000000104" lat="46.010000" lon="13.014000"/>
  <way id="201">
    <nd ref="12000000101"/><nd ref="12000000102"/><nd ref="12000000103"/><nd ref="12000000104"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="201"/>
  </way>
</osm>
"""
    xml_b = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000103" lat="46.010000" lon="13.010000"/>
  <node id="12000000104" lat="46.010000" lon="13.014000"/>
  <node id="12000000105" lat="46.010000" lon="13.017500"/>
  <node id="12000000106" lat="46.010000" lon="13.022000"/>
  <way id="201">
    <nd ref="12000000103"/><nd ref="12000000104"/><nd ref="12000000105"/><nd ref="12000000106"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="201"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0160, 46.0200)
    bounds_b = (13.0080, 46.0000, 13.0240, 46.0200)
    out_a, out_b, junctions, shared = _build_pair(tmp_path, xml_a, xml_b, bounds_a, bounds_b)

    assert junctions["region-a"] == {12000000102, 12000000103, 12000000104}
    assert junctions["region-b"] == {12000000103, 12000000104, 12000000105}
    assert shared == [12000000103, 12000000104]

    n101 = ("region-a", (46.010000, 13.002000))
    n106 = ("region-b", (46.010000, 13.022000))
    assert _shortest_path_distance_exact(out_a, out_b, n101, n106) == pytest.approx(1544.57, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, n106, n101) == pytest.approx(1544.57, abs=0.5)


def test_contract_fixture_3_overpass(tmp_path: Path) -> None:
    xml_a = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000201" lat="46.010000" lon="13.004000"/>
  <node id="12000000202" lat="46.010000" lon="13.009960"/>
  <node id="12000000203" lat="46.010000" lon="13.010040"/>
  <way id="301">
    <nd ref="12000000201"/><nd ref="12000000202"/><nd ref="12000000203"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="1"/><tag k="bridge" v="yes"/><tag k="ref" v="301"/>
  </way>
</osm>
"""
    xml_b = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000202" lat="46.010000" lon="13.009960"/>
  <node id="12000000203" lat="46.010000" lon="13.010040"/>
  <node id="12000000204" lat="46.010000" lon="13.016000"/>
  <node id="12000000211" lat="46.007000" lon="13.010040"/>
  <node id="12000000212" lat="46.010000" lon="13.010040"/>
  <node id="12000000213" lat="46.013000" lon="13.010040"/>
  <node id="12000000214" lat="46.010000" lon="13.014000"/>
  <way id="301">
    <nd ref="12000000202"/><nd ref="12000000203"/><nd ref="12000000204"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="1"/><tag k="bridge" v="yes"/><tag k="ref" v="301"/>
  </way>
  <way id="302">
    <nd ref="12000000211"/><nd ref="12000000212"/><nd ref="12000000213"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="0"/><tag k="ref" v="302"/>
  </way>
  <way id="303">
    <nd ref="12000000212"/><nd ref="12000000214"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="layer" v="0"/><tag k="ref" v="303"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0100, 46.0200)
    bounds_b = (13.0100, 46.0000, 13.0200, 46.0200)
    out_a, out_b, junctions, shared = _build_pair(tmp_path, xml_a, xml_b, bounds_a, bounds_b)

    assert junctions["region-a"] == {12000000202, 12000000203}
    assert junctions["region-b"] == {
        12000000202,
        12000000203,
        12000000211,
        12000000212,
        12000000213,
        12000000214,
    }
    assert shared == [12000000202, 12000000203]

    w301_a = ("region-a", (46.010000, 13.004000))
    w301_b = ("region-b", (46.010000, 13.016000))
    assert _shortest_path_distance_exact(out_a, out_b, w301_a, w301_b) == pytest.approx(926.74, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, w301_b, w301_a) == pytest.approx(926.74, abs=0.5)
    for underpass in (
        ("region-b", (46.007000, 13.010040)),
        ("region-b", (46.013000, 13.010040)),
        ("region-b", (46.010000, 13.014000)),
    ):
        assert _shortest_path_distance_exact(out_a, out_b, w301_a, underpass) is None
        assert _shortest_path_distance_exact(out_a, out_b, underpass, w301_a) is None


def test_contract_fixture_4_close_parallel_trails(tmp_path: Path) -> None:
    xml_a = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000301" lat="46.010000" lon="13.004000"/>
  <node id="12000000302" lat="46.010000" lon="13.009950"/>
  <node id="12000000303" lat="46.010000" lon="13.010050"/>
  <node id="12000000321" lat="46.009920" lon="13.004000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <way id="401">
    <nd ref="12000000301"/><nd ref="12000000302"/><nd ref="12000000303"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="401"/>
  </way>
  <way id="405">
    <nd ref="12000000321"/><nd ref="12000000322"/><nd ref="12000000323"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
"""
    xml_b = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000302" lat="46.010000" lon="13.009950"/>
  <node id="12000000303" lat="46.010000" lon="13.010050"/>
  <node id="12000000304" lat="46.010000" lon="13.016000"/>
  <node id="12000000311" lat="46.010080" lon="13.010050"/>
  <node id="12000000312" lat="46.010080" lon="13.016000"/>
  <node id="12000000322" lat="46.009920" lon="13.009950"/>
  <node id="12000000323" lat="46.009920" lon="13.010050"/>
  <node id="12000000324" lat="46.009920" lon="13.016000"/>
  <way id="401">
    <nd ref="12000000302"/><nd ref="12000000303"/><nd ref="12000000304"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="401"/>
  </way>
  <way id="402">
    <nd ref="12000000311"/><nd ref="12000000312"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="demanding_mountain_hiking"/><tag k="ref" v="402"/>
  </way>
  <way id="405">
    <nd ref="12000000322"/><nd ref="12000000323"/><nd ref="12000000324"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="mountain_hiking"/><tag k="ref" v="405"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0100, 46.0200)
    bounds_b = (13.0100, 46.0000, 13.0200, 46.0200)
    out_a, out_b, junctions, shared = _build_pair(tmp_path, xml_a, xml_b, bounds_a, bounds_b)

    assert junctions["region-a"] == {12000000302, 12000000303, 12000000322, 12000000323}
    assert junctions["region-b"] == {12000000302, 12000000303, 12000000311, 12000000322, 12000000323}
    assert shared == [12000000302, 12000000303, 12000000322, 12000000323]

    w401_a = ("region-a", (46.010000, 13.004000))
    w401_b = ("region-b", (46.010000, 13.016000))
    w405_a = ("region-a", (46.009920, 13.004000))
    w405_b = ("region-b", (46.009920, 13.016000))
    w402_b = ("region-b", (46.010080, 13.016000))

    assert _shortest_path_distance_exact(out_a, out_b, w401_a, w401_b) == pytest.approx(926.74, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, w401_b, w401_a) == pytest.approx(926.74, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, w405_a, w405_b) == pytest.approx(926.74, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, w405_b, w405_a) == pytest.approx(926.74, abs=0.5)

    for src, dst in ((w401_a, w402_b), (w401_a, w405_b), (w405_a, w402_b), (w405_a, w401_b)):
        assert _shortest_path_distance_exact(out_a, out_b, src, dst) is None
        assert _shortest_path_distance_exact(out_a, out_b, dst, src) is None


def test_contract_fixture_5_asymmetric_way_split(tmp_path: Path) -> None:
    xml_a = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000401" lat="46.010000" lon="13.003000"/>
  <node id="12000000402" lat="46.010000" lon="13.006500"/>
  <node id="12000000403" lat="46.010000" lon="13.009900"/>
  <node id="12000000404" lat="46.010000" lon="13.010100"/>
  <node id="12000000407" lat="46.013000" lon="13.006500"/>
  <way id="501">
    <nd ref="12000000401"/><nd ref="12000000402"/><nd ref="12000000403"/><nd ref="12000000404"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="501"/>
  </way>
  <way id="502">
    <nd ref="12000000402"/><nd ref="12000000407"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="502"/>
  </way>
</osm>
"""
    xml_b = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000403" lat="46.010000" lon="13.009900"/>
  <node id="12000000404" lat="46.010000" lon="13.010100"/>
  <node id="12000000405" lat="46.010000" lon="13.013500"/>
  <node id="12000000406" lat="46.010000" lon="13.017000"/>
  <node id="12000000408" lat="46.007000" lon="13.013500"/>
  <way id="501">
    <nd ref="12000000403"/><nd ref="12000000404"/><nd ref="12000000405"/><nd ref="12000000406"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="501"/>
  </way>
  <way id="503">
    <nd ref="12000000405"/><nd ref="12000000408"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/><tag k="ref" v="503"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0100, 46.0200)
    bounds_b = (13.0100, 46.0000, 13.0200, 46.0200)
    out_a, out_b, junctions, shared = _build_pair(tmp_path, xml_a, xml_b, bounds_a, bounds_b)

    assert junctions["region-a"] == {12000000402, 12000000403, 12000000404, 12000000407}
    assert junctions["region-b"] == {12000000403, 12000000404, 12000000405, 12000000408}
    assert shared == [12000000403, 12000000404]

    n407 = ("region-a", (46.013000, 13.006500))
    n408 = ("region-b", (46.007000, 13.013500))
    assert _shortest_path_distance_exact(out_a, out_b, n407, n408) == pytest.approx(1207.77, abs=0.5)
    assert _shortest_path_distance_exact(out_a, out_b, n408, n407) == pytest.approx(1207.77, abs=0.5)


def test_independent_single_region_rebuild_and_full_regions_config(tmp_path: Path) -> None:
    regions_file = Path(__file__).resolve().parents[1] / "regions.json"
    all_regions = btg.load_region_bounds(regions_file)
    by_id = dict(all_regions)

    # Overlap neighbor relation must be strictly symmetric across real regions.json.
    neighbor_map = {
        rid: {nb_id for nb_id, _ in btg.derive_overlap_neighbors(rid, bounds, all_regions)}
        for rid, bounds in all_regions
    }
    for rid, nbs in neighbor_map.items():
        for nb in nbs:
            assert rid in neighbor_map[nb], f"Asymmetric neighbor relation: {rid} -> {nb}"

    # Isolated regions emit zero neighbors and zero shared junctions while passing validation.
    for isolated_id in ("mount-rainier", "chamonix-mont-blanc"):
        assert neighbor_map[isolated_id] == set()
        bounds = by_id[isolated_id]
        mid_lat = (bounds[1] + bounds[3]) / 2.0
        mid_lon = (bounds[0] + bounds[2]) / 2.0
        iso_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000009001" lat="{mid_lat:.6f}" lon="{mid_lon:.6f}"/>
  <node id="12000009002" lat="{mid_lat:.6f}" lon="{mid_lon + 0.005:.6f}"/>
  <way id="900">
    <nd ref="12000009001"/><nd ref="12000009002"/>
    <tag k="highway" v="path"/><tag k="sac_scale" v="hiking"/>
  </way>
</osm>
"""
        pbf = tmp_path / f"{isolated_id}.osm"
        pbf.write_text(iso_xml, encoding="utf-8")
        out = tmp_path / f"{isolated_id}-graph.sqlite"
        counts = btg.build_graph(
            pbf,
            bounds,
            None,
            out,
            _flat_elevation,
            isolated_id,
            emit_junctions=True,
            regions_file=regions_file,
        )
        assert counts["junctions"] == 0
        assert counts["junction_neighbors"] == 0
        with sqlite3.connect(out) as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta"))
            assert meta["junction_count"] == "0"
            assert meta["junction_source_snapshot"].startswith("pbf-sha256:")
            assert conn.execute("SELECT COUNT(*) FROM junction_coverage").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM shared_junctions").fetchone()[0] == 0
            btg.validate_junction_extension(
                conn,
                isolated_id,
                btg.quantize_bounds_e6(bounds),
                round(btg.JUNCTION_OVERLAP_BUFFER_DEG * btg.COORD_SCALE),
            )

    # Rebuilding region-a independently with an extra distant region yields identical join keys and fingerprint.
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.007000"/>
  <node id="12000000003" lat="46.010000" lon="13.010000"/>
  <node id="12000000004" lat="46.010000" lon="13.013000"/>
  <node id="12000000005" lat="46.010000" lon="13.018000"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/><nd ref="12000000004"/><nd ref="12000000005"/>
    <tag k="highway" v="path"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0120, 46.0200)
    bounds_b = (13.0080, 46.0000, 13.0200, 46.0200)
    out_a1, _out_b1, j1, s1 = _build_pair(tmp_path / "run1", xml, xml, bounds_a, bounds_b)
    out_a2, _out_b2, j2, s2 = _build_pair(
        tmp_path / "run2",
        xml,
        xml,
        bounds_a,
        bounds_b,
        extra_regions=[("far-region", (1.0, 40.0, 2.0, 41.0))],
        source_snapshot_a="osm:2026-12-25t00:00:00z",
    )
    assert j1 == j2
    assert s1 == s2
    with sqlite3.connect(out_a1) as c1, sqlite3.connect(out_a2) as c2:
        fp1 = dict(c1.execute("SELECT key, value FROM meta"))["junction_coverage_fingerprint"]
        fp2 = dict(c2.execute("SELECT key, value FROM meta"))["junction_coverage_fingerprint"]
        assert fp1 == fp2


def test_extended_graph_preserves_local_trails_pois_and_legacy_v1_reader(tmp_path: Path) -> None:
    pbf = tmp_path / "test.osm"
    pbf.write_text(OSM_XML, encoding="utf-8")
    places = tmp_path / "places.json"
    places.write_text(
        json.dumps(
            [
                {"n": "Rifugio Vicino", "c": "alpine_hut", "lat": 46.0004, "lon": 13.0082, "e": 1900},
                {"n": "Cima Lontana", "c": "peak", "lat": 46.08, "lon": 13.08},
            ]
        ),
        encoding="utf-8",
    )
    plain_path = tmp_path / "plain.sqlite"
    ext_path = tmp_path / "extended.sqlite"
    # Distant neighbor does not intersect OSM_XML interior ways.
    region_bounds = [
        ("test-region", BOUNDS),
        ("east-neighbor", (13.1000, 45.9, 13.3000, 46.1)),
    ]

    btg.build_graph(pbf, BOUNDS, places, plain_path, slope_elevation, "test-region")
    btg.build_graph(
        pbf,
        BOUNDS,
        places,
        ext_path,
        slope_elevation,
        "test-region",
        emit_junctions=True,
        region_bounds=region_bounds,
        source_snapshot="osm:2026-12-24t00:00:00z",
    )

    with sqlite3.connect(plain_path) as plain, sqlite3.connect(ext_path) as ext:
        # Plain v1 emits no extension tables or metadata.
        plain_tables = {r[0] for r in plain.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "shared_junctions" not in plain_tables
        assert "junction_coverage" not in plain_tables
        plain_meta = dict(plain.execute("SELECT key, value FROM meta"))
        assert not any(k.startswith("junction_") for k in plain_meta)

        # Core edges, nodes, and POIs stay identical.
        assert plain.execute(
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface, ref, name, geometry FROM edges ORDER BY id"
        ).fetchall() == ext.execute(
            "SELECT id, from_node, to_node, length_m, ascent_m, descent_m, grade, surface, ref, name, geometry FROM edges ORDER BY id"
        ).fetchall()
        assert plain.execute("SELECT * FROM nodes ORDER BY id").fetchall() == ext.execute(
            "SELECT * FROM nodes ORDER BY id"
        ).fetchall()
        assert plain.execute("SELECT * FROM pois ORDER BY id").fetchall() == ext.execute(
            "SELECT * FROM pois ORDER BY id"
        ).fetchall()

        # Simulate GraphInventoryReader.kt whitelisted legacy meta query.
        whitelist = ("schema_version", "region_id", "bbox", "node_count", "edge_count", "poi_count", "cell_size_deg")
        placeholders = ",".join("?" for _ in whitelist)
        ext_meta = dict(
            ext.execute(f"SELECT key, value FROM meta WHERE key IN ({placeholders})", whitelist).fetchall()
        )
        assert ext_meta["schema_version"] == "1"
        assert ext_meta["region_id"] == "test-region"
        assert ext_meta["node_count"] == plain_meta["node_count"]
        assert ext_meta["edge_count"] == plain_meta["edge_count"]
        assert ext_meta["poi_count"] == plain_meta["poi_count"]

        # Verify query plans and absence of redundant SQLite autoindexes.
        idx_names = [
            r[0]
            for r in ext.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'shared_junctions'"
            ).fetchall()
        ]
        assert idx_names == ["idx_shared_junctions_node_id"]
        plan_by_node = ext.execute(
            "EXPLAIN QUERY PLAN SELECT osm_node_id FROM shared_junctions WHERE node_id IN (1, 2)"
        ).fetchall()
        assert any("COVERING INDEX idx_shared_junctions_node_id" in row[3] for row in plan_by_node)
        plan_by_osm = ext.execute(
            "EXPLAIN QUERY PLAN SELECT node_id, lat_e6, lon_e6 FROM shared_junctions WHERE osm_node_id IN (1, 2)"
        ).fetchall()
        assert any("INTEGER PRIMARY KEY" in row[3] for row in plan_by_osm)


def test_oversized_graph_rejected_and_removed(tmp_path: Path) -> None:
    pbf = tmp_path / "test.osm"
    pbf.write_text(OSM_XML, encoding="utf-8")
    out = tmp_path / "tiny-cap.sqlite"
    with pytest.raises(RuntimeError, match="byte limit"):
        btg.build_graph(
            pbf,
            BOUNDS,
            None,
            out,
            slope_elevation,
            "test-region",
            emit_junctions=True,
            region_bounds=[("test-region", BOUNDS)],
            max_graph_bytes=1024,
        )
    assert not out.exists()


def test_validate_junction_extension_rejects_corruption(tmp_path: Path) -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="crinale-fixture">
  <node id="12000000001" lat="46.010000" lon="13.002000"/>
  <node id="12000000002" lat="46.010000" lon="13.010000"/>
  <node id="12000000003" lat="46.010000" lon="13.018000"/>
  <way id="101">
    <nd ref="12000000001"/><nd ref="12000000002"/><nd ref="12000000003"/>
    <tag k="highway" v="path"/>
  </way>
</osm>
"""
    bounds_a = (13.0000, 46.0000, 13.0120, 46.0200)
    bounds_b = (13.0080, 46.0000, 13.0200, 46.0200)
    self_e6 = btg.quantize_bounds_e6(bounds_a)
    buffer_e6 = round(btg.JUNCTION_OVERLAP_BUFFER_DEG * btg.COORD_SCALE)
    out_a, _out_b, _junctions, _shared = _build_pair(tmp_path, xml, xml, bounds_a, bounds_b)

    cases = [
        ("UPDATE meta SET value = '0000' WHERE key = 'junction_coverage_fingerprint'", "fingerprint"),
        ("UPDATE meta SET value = '999' WHERE key = 'junction_count'", "junction_count"),
        ("UPDATE meta SET value = 'BAD SNAPSHOT!' WHERE key = 'junction_source_snapshot'", "source_snapshot"),
        ("UPDATE shared_junctions SET lat_e6 = lat_e6 + 1", "Coordinate mismatch"),
    ]
    for sql, expected_error in cases:
        tampered = tmp_path / f"tampered-{hash(sql) & 0xFFFF}.sqlite"
        tampered.write_bytes(out_a.read_bytes())
        with sqlite3.connect(tampered) as conn:
            conn.execute(sql)
            conn.commit()
            with pytest.raises(ValueError, match=expected_error):
                btg.validate_junction_extension(conn, "region-a", self_e6, buffer_e6)


def test_build_graph_is_byte_deterministic(tmp_path: Path) -> None:
    pbf = tmp_path / "det.osm"
    pbf.write_text(OSM_XML, encoding="utf-8")
    region_bounds = [
        ("test-region", BOUNDS),
        ("east-neighbor", (13.1000, 45.9, 13.3000, 46.1)),
    ]

    plain_a = tmp_path / "plain-a.sqlite"
    plain_b = tmp_path / "plain-b.sqlite"
    btg.build_graph(pbf, BOUNDS, None, plain_a, slope_elevation, "test-region")
    btg.build_graph(pbf, BOUNDS, None, plain_b, slope_elevation, "test-region")
    assert plain_a.read_bytes() == plain_b.read_bytes()
    with sqlite3.connect(plain_a) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        assert meta["generated_at"] == meta["osm_timestamp"]

    ext_a = tmp_path / "ext-a.sqlite"
    ext_b = tmp_path / "ext-b.sqlite"
    btg.build_graph(
        pbf,
        BOUNDS,
        None,
        ext_a,
        slope_elevation,
        "test-region",
        emit_junctions=True,
        region_bounds=region_bounds,
    )
    btg.build_graph(
        pbf,
        BOUNDS,
        None,
        ext_b,
        slope_elevation,
        "test-region",
        emit_junctions=True,
        region_bounds=region_bounds,
    )
    assert ext_a.read_bytes() == ext_b.read_bytes()

    override_ts = "2026-12-25T12:00:00+00:00"
    overridden = tmp_path / "override.sqlite"
    btg.build_graph(
        pbf,
        BOUNDS,
        None,
        overridden,
        slope_elevation,
        "test-region",
        generated_at=override_ts,
    )
    with sqlite3.connect(overridden) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        assert meta["generated_at"] == override_ts
