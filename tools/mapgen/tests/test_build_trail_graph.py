from __future__ import annotations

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
    near = {"grade": "", "surface": "road"}
    far = {"grade": "", "surface": "road"}
    edges = [
        (trail, 1, 2, [], 100.0),
        (near, 2, 3, [], 1000.0),
        (far, 3, 4, [], 3000.0),
        (far, 4, 5, [], 3000.0),
        (far, 5, 6, [], 3000.0),
    ]
    kept = btg.prune_far_roads(edges)
    assert edges[0] in kept and edges[1] in kept and edges[2] in kept  # 3 reached at 1000 m, 4 at 4000 m
    assert edges[4] not in kept
