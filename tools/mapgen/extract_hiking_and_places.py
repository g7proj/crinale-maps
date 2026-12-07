#!/usr/bin/env python3
"""Extracts CAI/SAC hiking trails (GeoJSON) and searchable places (JSON) from an OSM PBF."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Iterable

import osmium

HIKING_ROUTE_VALUES = {"hiking", "foot", "via_ferrata"}
GRADE_PRIORITY = {"UNKNOWN": 0, "T": 1, "E": 2, "EE": 3, "EEA": 4}
PLACE_PRIORITY = {
    "city": 0,
    "town": 1,
    "village": 2,
    "peak": 3,
    "alpine_hut": 4,
    "saddle": 5,
    "wilderness_hut": 6,
    "shelter": 7,
    "hamlet": 8,
    "viewpoint": 9,
    "drinking_water": 10,
    "camp_site": 11,
    "locality": 12,
}
ALLOWED_PLACES = {"city", "town", "village", "hamlet", "locality"}
ALLOWED_TOURISM = {"alpine_hut", "wilderness_hut", "viewpoint", "camp_site"}
ALLOWED_AMENITY = {"shelter", "drinking_water"}
ELEVATION_RE = re.compile(r"-?\d+(?:\.\d+)?")


def parse_bounds(raw_bounds: str) -> tuple[float, float, float, float]:
    parts = [float(x.strip()) for x in raw_bounds.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Expected 4 bounds values (min_lon,min_lat,max_lon,max_lat), got: {raw_bounds}")
    min_lon, min_lat, max_lon, max_lat = parts
    if min_lon >= max_lon or min_lat >= max_lat:
        raise ValueError(f"Invalid bounds: {raw_bounds}")
    return min_lon, min_lat, max_lon, max_lat


def in_bounds(lon: float, lat: float, bounds: tuple[float, float, float, float]) -> bool:
    min_lon, min_lat, max_lon, max_lat = bounds
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat


def parse_elevation(raw_ele: str | None) -> int | None:
    if not raw_ele:
        return None
    match = ELEVATION_RE.search(raw_ele.replace(",", "."))
    if not match:
        return None
    try:
        value = round(float(match.group(0)))
    except ValueError:
        return None
    return value if -500 <= value <= 9000 else None


def normalize_single_cai_token(token: str) -> str:
    cleaned = token.strip().upper()
    if not cleaned:
        return ""
    if cleaned.startswith("EEA"):
        return "EEA"
    if cleaned.startswith("EE"):
        return "EE"
    if cleaned.startswith("E"):
        return "E"
    if cleaned.startswith("T"):
        return "T"
    return ""


def normalize_cai_grade(
    cai_scale: str | None,
    sac_scale: str | None,
    highway: str | None,
    via_ferrata_scale: str | None,
    route_type: str | None,
) -> str:
    if highway == "via_ferrata" or bool(via_ferrata_scale) or route_type == "via_ferrata":
        return "EEA"

    if cai_scale:
        best = ""
        for token in cai_scale.split(";"):
            grade = normalize_single_cai_token(token)
            if grade and GRADE_PRIORITY[grade] > GRADE_PRIORITY.get(best, -1):
                best = grade
        if best:
            return best

    if sac_scale:
        best = ""
        for token in sac_scale.lower().split(";"):
            cleaned = token.strip()
            grade = ""
            if cleaned in {"alpine_hiking", "demanding_alpine_hiking", "difficult_alpine_hiking"}:
                grade = "EEA"
            elif cleaned == "demanding_mountain_hiking":
                grade = "EE"
            elif cleaned == "mountain_hiking":
                grade = "E"
            elif cleaned in {"hiking", "strolling"}:
                grade = "T"
            if grade and GRADE_PRIORITY[grade] > GRADE_PRIORITY.get(best, -1):
                best = grade
        if best:
            return best

    return ""


def pick_name(tags) -> str:
    name_it = tags.get("name:it", "").strip()
    if name_it:
        return name_it
    return tags.get("name", "").strip()


def classify_place(tags) -> str | None:
    place = tags.get("place", "").strip()
    if place in ALLOWED_PLACES:
        return place
    natural = tags.get("natural", "").strip()
    if natural == "peak":
        return "peak"
    if natural == "saddle":
        return "saddle"
    tourism = tags.get("tourism", "").strip()
    if tourism in ALLOWED_TOURISM:
        return tourism
    amenity = tags.get("amenity", "").strip()
    if amenity in ALLOWED_AMENITY:
        return amenity
    return None


class RelationCollector(osmium.SimpleHandler):
    """Pass 1: collects hiking/foot/via_ferrata route tags mapped by member way ID."""

    def __init__(self) -> None:
        super().__init__()
        self.rel_by_way: dict[int, dict[str, str]] = {}

    def relation(self, r) -> None:
        if r.tags.get("type") != "route":
            return
        raw_route = r.tags.get("route", "")
        route_tokens = {tok.strip().lower() for tok in raw_route.split(";") if tok.strip()}
        matching = route_tokens & HIKING_ROUTE_VALUES
        if not matching:
            return

        rel_route_type = "via_ferrata" if "via_ferrata" in matching else "hiking"
        ref = r.tags.get("ref", "").strip()
        cai_scale = r.tags.get("cai_scale", "").strip()
        sac_scale = r.tags.get("sac_scale", "").strip()
        name = pick_name(r.tags)
        grade = normalize_cai_grade(cai_scale, sac_scale, None, None, rel_route_type)

        for member in r.members:
            if member.type != "w":
                continue
            existing = self.rel_by_way.get(member.ref)
            if existing is None:
                self.rel_by_way[member.ref] = {
                    "ref": ref,
                    "cai_scale": cai_scale,
                    "sac_scale": sac_scale,
                    "name": name,
                    "route_type": rel_route_type,
                    "grade": grade,
                }
            else:
                old_grade = existing.get("grade", "")
                new_score = GRADE_PRIORITY.get(grade, -1)
                old_score = GRADE_PRIORITY.get(old_grade, -1)
                if new_score > old_score:
                    existing["grade"] = grade
                    if cai_scale:
                        existing["cai_scale"] = cai_scale
                    if sac_scale:
                        existing["sac_scale"] = sac_scale
                    if rel_route_type == "via_ferrata":
                        existing["route_type"] = "via_ferrata"
                if not existing["ref"] and ref:
                    existing["ref"] = ref
                if not existing["name"] and name:
                    existing["name"] = name


class FeatureExtractor(osmium.SimpleHandler):
    """Pass 2: streams hiking trails to GeoJSON and collects named places inside bbox."""

    def __init__(
        self,
        bounds: tuple[float, float, float, float],
        rel_by_way: dict[int, dict[str, str]],
        hiking_handle,
    ) -> None:
        super().__init__()
        self.bounds = bounds
        self.rel_by_way = rel_by_way
        self.hiking_handle = hiking_handle
        self.first_feature = True
        self.trail_count = 0
        self.places_by_key: dict[tuple[str, str, float, float], dict] = {}

    def _record_place(self, tags, lon: float, lat: float) -> None:
        if not in_bounds(lon, lat, self.bounds):
            return
        name = pick_name(tags)
        if not name:
            return
        category = classify_place(tags)
        if category is None:
            return
        ele = parse_elevation(tags.get("ele"))
        key = (name.lower(), category, round(lat, 3), round(lon, 3))
        existing = self.places_by_key.get(key)
        if existing is not None:
            if existing.get("e") is None and ele is not None:
                existing["e"] = ele
            return
        item: dict[str, object] = {
            "n": name,
            "c": category,
            "lat": round(lat, 5),
            "lon": round(lon, 5),
        }
        if ele is not None:
            item["e"] = ele
        self.places_by_key[key] = item

    def node(self, n) -> None:
        if not n.location.valid():
            return
        if not (
            "place" in n.tags
            or "natural" in n.tags
            or "tourism" in n.tags
            or "amenity" in n.tags
        ):
            return
        self._record_place(n.tags, n.location.lon, n.location.lat)

    def _extract_way_coords(self, nodes: Iterable) -> list[list[float]]:
        coords: list[list[float]] = []
        for node_ref in nodes:
            try:
                if node_ref.location.valid():
                    coords.append([round(node_ref.location.lon, 6), round(node_ref.location.lat, 6)])
            except osmium.InvalidLocationError:
                continue
        return coords

    def way(self, w) -> None:
        rel_info = self.rel_by_way.get(w.id)
        way_cai_scale = w.tags.get("cai_scale", "").strip()
        way_sac_scale = w.tags.get("sac_scale", "").strip()
        way_highway = w.tags.get("highway", "").strip()
        way_vf_scale = w.tags.get("via_ferrata_scale", "").strip()

        is_hiking_way = (
            rel_info is not None
            or bool(way_cai_scale)
            or bool(way_sac_scale)
            or bool(way_vf_scale)
            or way_highway == "via_ferrata"
        )
        check_place = (
            w.is_closed()
            and ("tourism" in w.tags or "amenity" in w.tags or "natural" in w.tags)
            and bool(pick_name(w.tags))
        )
        if not is_hiking_way and not check_place:
            return

        coords = self._extract_way_coords(w.nodes)
        if len(coords) < 2:
            return

        if check_place:
            avg_lon = sum(c[0] for c in coords) / len(coords)
            avg_lat = sum(c[1] for c in coords) / len(coords)
            self._record_place(w.tags, avg_lon, avg_lat)

        if not is_hiking_way:
            return

        if not any(in_bounds(c[0], c[1], self.bounds) for c in coords):
            return

        way_grade = normalize_cai_grade(
            cai_scale=way_cai_scale,
            sac_scale=way_sac_scale,
            highway=way_highway,
            via_ferrata_scale=way_vf_scale,
            route_type=None,
        )
        rel_grade = rel_info.get("grade", "") if rel_info else ""
        cai_grade = way_grade or rel_grade
        ref = w.tags.get("ref", "").strip() or (rel_info["ref"] if rel_info else "")
        if not cai_grade:
            if rel_info is not None and ref:
                cai_grade = "UNKNOWN"
            else:
                return

        sac_scale = way_sac_scale or (rel_info["sac_scale"] if rel_info else "")
        name = pick_name(w.tags) or (rel_info["name"] if rel_info else "")

        feature = {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": coords,
            },
            "properties": {
                "cai_grade": cai_grade,
                "sac_scale": sac_scale,
                "ref": ref,
                "name": name,
            },
        }
        prefix = "" if self.first_feature else ",\n"
        self.first_feature = False
        self.hiking_handle.write(prefix + json.dumps(feature, separators=(",", ":"), ensure_ascii=False))
        self.trail_count += 1


def extract(
    pbf_path: Path,
    bounds: tuple[float, float, float, float],
    hiking_out: Path,
    places_out: Path,
) -> None:
    hiking_out.parent.mkdir(parents=True, exist_ok=True)
    places_out.parent.mkdir(parents=True, exist_ok=True)

    rel_collector = RelationCollector()
    rel_collector.apply_file(str(pbf_path), locations=False)

    with hiking_out.open("w", encoding="utf-8") as hiking_handle:
        hiking_handle.write('{"type":"FeatureCollection","features":[\n')
        extractor = FeatureExtractor(bounds=bounds, rel_by_way=rel_collector.rel_by_way, hiking_handle=hiking_handle)
        extractor.apply_file(str(pbf_path), locations=True, idx="flex_mem")
        hiking_handle.write("\n]}\n")

    places = sorted(
        extractor.places_by_key.values(),
        key=lambda item: (PLACE_PRIORITY.get(item["c"], 99), item["n"].lower()),
    )
    places_out.write_text(json.dumps(places, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"Extracted {extractor.trail_count} hiking ways (from {len(rel_collector.rel_by_way)} route members) "
        f"and {len(places)} searchable places."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Extract CAI hiking trails and searchable places from OSM PBF")
    parser.add_argument("--pbf", type=Path, required=True)
    parser.add_argument("--bounds", type=str, required=True)
    parser.add_argument("--hiking-out", type=Path, required=True)
    parser.add_argument("--places-out", type=Path, required=True)
    args = parser.parse_args()

    extract(
        pbf_path=args.pbf,
        bounds=parse_bounds(args.bounds),
        hiking_out=args.hiking_out,
        places_out=args.places_out,
    )
