#!/usr/bin/env python3
"""Verify BGTOLL endpoint chainage against АПИ points and optional RIA links."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Iterable
import xml.etree.ElementTree as ET

try:
    from .bgtoll_inventory import parse_inventory
except ImportError:
    from bgtoll_inventory import parse_inventory


ROAD_LABELS = {
    'АМ "Тракия"': "A-1",
    'АМ "Хемус"': "A-2",
    'АМ "Струма"': "A-3",
    'АМ "Марица"': "A-4",
    'АМ "Черно море"': "A-5",
    'АМ "Европа" (Северна скоростна тангента)': "A-6",
}
_NUMBERED_ROAD_RE = re.compile(r"^(I|II|III)-(\d+)$")
_CHAINAGE_RE = re.compile(r"км\s*\d+\s*\+\s*\d{1,3}", re.IGNORECASE)
_REPAIR_RE = re.compile(r"/Пътен участък в ремонт/", re.IGNORECASE)
EARTH_RADIUS_M = 6_371_008.8
MAX_CHAINAGE_GAP_M = 2_000  # Permit at most two missing 1-km intervals before refusing interpolation.
RIA_ALIGNMENT_TOLERANCE_M = 250  # Provisional endpoint-to-centreline review threshold from the task contract.
DIRECTION_SWITCH_MIN_RUN_M = 150.0
DIRECTION_LATERAL_MEDIAN_LIMIT_M = 0.2
DIRECTION_LATERAL_MAX_LIMIT_M = 2.5
DIRECTION_LENGTH_REFERENCE_MIN_M = 1_000.0
DIRECTION_LENGTH_TOLERANCE = 0.05
DIRECTION_MAX_TURN_DEGREES = 150.0
DIRECTION_HEADING_TOLERANCE_DEGREES = 45.0
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_UTC_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")


def map_road_code(label: str) -> str | None:
    """Map an exact official road label to АПИ RoadID; unknown labels fail closed."""
    if label in ROAD_LABELS:
        return ROAD_LABELS[label]
    match = _NUMBERED_ROAD_RE.fullmatch(label.strip())
    if match is None:
        return None
    prefix, number = match.groups()
    expected_digits = {"I": 1, "II": 2, "III": 4}[prefix]
    if len(number) != expected_digits:
        return None
    return number


def _finite_number(value: Any, field: str) -> float:
    """Convert a JSON numeric field to a finite float, rejecting booleans and NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    return result


def _haversine_m(a: dict[str, float], b: dict[str, float]) -> float:
    """Return the great-circle distance in metres between two latitude/longitude pairs."""
    lat1, lon1 = math.radians(a["lat"]), math.radians(a["lon"])
    lat2, lon2 = math.radians(b["lat"]), math.radians(b["lon"])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(value)))


class ChainageIndex:
    """Validate АПИ km-point records and interpolate only across plausible brackets."""

    def __init__(self, records: Iterable[list[Any]], max_gap_m: int = MAX_CHAINAGE_GAP_M) -> None:
        """Load [RoadID, km_m, lat, lon] rows and retain conflicting duplicate markers."""
        if isinstance(max_gap_m, bool) or not isinstance(max_gap_m, int) or max_gap_m <= 0:
            raise ValueError("max_gap_m must be a positive integer")
        self.max_gap_m = max_gap_m
        gathered: dict[str, dict[int, set[tuple[float, float]]]] = defaultdict(lambda: defaultdict(set))
        for ordinal, record in enumerate(records):
            if not isinstance(record, (list, tuple)) or len(record) != 4:
                raise ValueError(f"chainage record {ordinal} must have four fields")
            road_value, km_value, lat_value, lon_value = record
            if not isinstance(road_value, (str, int)) or isinstance(road_value, bool):
                raise ValueError(f"chainage record {ordinal} has an invalid RoadID")
            road_id = str(road_value).strip()
            if not road_id:
                raise ValueError(f"chainage record {ordinal} has an empty RoadID")
            if isinstance(km_value, bool) or not isinstance(km_value, int) or km_value < 0:
                raise ValueError(f"chainage record {ordinal} has invalid km_m")
            lat = _finite_number(lat_value, f"record {ordinal} latitude")
            lon = _finite_number(lon_value, f"record {ordinal} longitude")
            if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                raise ValueError(f"chainage record {ordinal} has coordinates outside WGS84 ranges")
            gathered[road_id][km_value].add((lat, lon))
        if not gathered:
            raise ValueError("chainage point input is empty")
        self.points = {
            road: {km: tuple(sorted(coords)) for km, coords in sorted(markers.items())}
            for road, markers in gathered.items()
        }

    @classmethod
    def from_file(cls, path: Path, max_gap_m: int = MAX_CHAINAGE_GAP_M) -> "ChainageIndex":
        """Read and validate a UTF-8 JSON array of official chainage point records."""
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError(f"cannot read chainage points: {error}") from error
        if not isinstance(payload, list):
            raise ValueError("chainage point document must be a JSON array")
        return cls(payload, max_gap_m=max_gap_m)

    def interpolate(self, road_id: str, km_m: int) -> dict[str, Any]:
        """Return exact/interpolated WGS84 coordinates or an explicit fail-closed status."""
        if isinstance(km_m, bool) or not isinstance(km_m, int):
            raise ValueError("requested km_m must be an integer")
        markers = self.points.get(str(road_id))
        if not markers:
            return {"status": "CHAINAGE_UNVERIFIED", "reason": "ROAD_ID_NOT_IN_CHAINAGE"}
        kms = list(markers)
        if km_m < kms[0] or km_m > kms[-1]:
            return {
                "status": "CHAINAGE_UNVERIFIED",
                "reason": "OUTSIDE_CHAINAGE_COVERAGE",
                "coverage_km_m": [kms[0], kms[-1]],
            }
        if km_m in markers:
            coords = markers[km_m]
            if len(coords) != 1:
                return self._ambiguous(km_m, km_m, coords)
            lat, lon = coords[0]
            return {
                "status": "CHAINAGE_OK",
                "coordinates": {"lat": lat, "lon": lon},
                "bracketing_km_m": [km_m, km_m],
                "fraction": 0.0,
                "residual_m": 0,
            }
        upper_index = next(index for index, value in enumerate(kms) if value > km_m)
        lower_km, upper_km = kms[upper_index - 1], kms[upper_index]
        lower_coords, upper_coords = markers[lower_km], markers[upper_km]
        if len(lower_coords) != 1 or len(upper_coords) != 1:
            return self._ambiguous(lower_km, upper_km, lower_coords, upper_coords)
        gap = upper_km - lower_km
        if gap > self.max_gap_m:
            return {
                "status": "CHAINAGE_GAP",
                "reason": "IMPLAUSIBLE_CHAINAGE_GAP",
                "bracketing_km_m": [lower_km, upper_km],
                "gap_m": gap,
            }
        fraction = (km_m - lower_km) / gap
        (lat0, lon0), (lat1, lon1) = lower_coords[0], upper_coords[0]
        return {
            "status": "CHAINAGE_OK",
            "coordinates": {
                "lat": lat0 + (lat1 - lat0) * fraction,
                "lon": lon0 + (lon1 - lon0) * fraction,
            },
            "bracketing_km_m": [lower_km, upper_km],
            "fraction": fraction,
            "residual_m": min(km_m - lower_km, upper_km - km_m),
        }

    @staticmethod
    def _ambiguous(
        lower_km: int,
        upper_km: int,
        lower_coords: tuple[tuple[float, float], ...],
        upper_coords: tuple[tuple[float, float], ...] | None = None,
    ) -> dict[str, Any]:
        """Build an auditable ambiguity result for one or both conflicting markers."""
        coordinates_by_km = [(lower_km, lower_coords)]
        if upper_km != lower_km and upper_coords is not None:
            coordinates_by_km.append((upper_km, upper_coords))
        return {
            "status": "CHAINAGE_AMBIGUOUS",
            "reason": "CONFLICTING_COORDINATES_AT_BRACKET",
            "bracketing_km_m": [lower_km, upper_km],
            "conflicting_coordinates": [
                {"km_m": km, "coordinates": [{"lat": lat, "lon": lon} for lat, lon in coords]}
                for km, coords in coordinates_by_km
                if len(coords) != 1
            ],
        }


def _local_name(tag: str) -> str:
    """Return an XML element's local name without its namespace URI."""
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def load_ria_road_links(path: Path) -> dict[str, list[tuple[tuple[float, float], ...]]]:
    """Parse RoadLink local IDs and EPSG:4258 centreline vertices using stdlib XML."""
    result: dict[str, list[tuple[tuple[float, float], ...]]] = defaultdict(list)
    try:
        context = ET.iterparse(Path(path), events=("end",))
        for _, element in context:
            if _local_name(element.tag) != "RoadLink":
                continue
            local_id = None
            for child in element.iter():
                if _local_name(child.tag) == "localId" and child.text:
                    local_id = child.text.strip()
                    break
            if not local_id:
                element.clear()
                continue
            positions: list[tuple[float, float]] = []
            for pos_list in element.iter():
                if _local_name(pos_list.tag) != "posList" or not pos_list.text:
                    continue
                values = [float(value) for value in pos_list.text.replace(",", ".").split()]
                dimension_raw = pos_list.attrib.get("srsDimension")
                if dimension_raw is None:
                    dimension_raw = next((ancestor.attrib.get("srsDimension") for ancestor in element.iter()
                                          if _local_name(ancestor.tag) == "LineString" and ancestor.attrib.get("srsDimension")), "2")
                dimension = int(dimension_raw)
                if dimension < 2 or len(values) % dimension:
                    raise ValueError(f"invalid posList dimension for RIA road {local_id}")
                srs_name = pos_list.attrib.get("srsName")
                if not srs_name:
                    srs_name = next((ancestor.attrib.get("srsName") for ancestor in element.iter()
                                     if _local_name(ancestor.tag) in {"LineString", "MultiCurve"} and ancestor.attrib.get("srsName")), "")
                if srs_name and not any(crs in srs_name.upper() for crs in ("EPSG/0/4258", "EPSG/0/4326", "EPSG::4258", "EPSG::4326")):
                    continue
                positions.extend((values[i], values[i + 1]) for i in range(0, len(values), dimension))
            if len(positions) >= 2:
                if not all(-90 <= lat <= 90 and -180 <= lon <= 180 for lat, lon in positions):
                    raise ValueError(f"RIA RoadLink {local_id} is not geographic latitude/longitude")
                result[local_id].append(tuple(positions))
            element.clear()
    except (OSError, ET.ParseError, ValueError) as error:
        raise ValueError(f"cannot parse RIA RoadLink GML: {error}") from error
    return dict(result)


def _ria_road_id_matches(local_id: str, road_code: str) -> bool:
    """Match an INSPIRE local ID prefix while excluding similarly numbered roads."""
    if road_code.startswith("A-"):
        prefix = road_code
    else:
        road_class = {1: "I", 2: "II", 4: "III"}.get(len(road_code))
        if road_class is None or not road_code.isdigit():
            return False
        prefix = f"{road_class}-{road_code}"
    return re.match(rf"^{re.escape(prefix)}(?:$|[ _])", local_id, re.IGNORECASE) is not None


def _distance_to_segment_m(point: dict[str, float], start: tuple[float, float], end: tuple[float, float]) -> float:
    """Approximate point-to-segment distance in a local tangent plane near the query."""
    lat0, lon0 = math.radians(point["lat"]), math.radians(point["lon"])
    scale_x = EARTH_RADIUS_M * math.cos(lat0) * math.pi / 180
    scale_y = EARTH_RADIUS_M * math.pi / 180
    sx, sy = (start[1] - point["lon"]) * scale_x, (start[0] - point["lat"]) * scale_y
    ex, ey = (end[1] - point["lon"]) * scale_x, (end[0] - point["lat"]) * scale_y
    dx, dy = ex - sx, ey - sy
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, -(sx * dx + sy * dy) / length_squared))
    return math.hypot(sx + fraction * dx, sy + fraction * dy)


def _distance_to_road(point: dict[str, float], geometries: list[tuple[tuple[float, float], ...]]) -> float:
    """Find the nearest line-segment distance from an endpoint to matched RIA links."""
    nearest = math.inf
    for geometry in geometries:
        for start, end in zip(geometry, geometry[1:]):
            nearest = min(nearest, _distance_to_segment_m(point, start, end))
    return nearest


def _pair_distance_m(first: tuple[float, float], second: tuple[float, float]) -> float:
    """Return the great-circle distance in metres between two (lat, lon) tuples."""
    return _haversine_m({"lat": first[0], "lon": first[1]}, {"lat": second[0], "lon": second[1]})


def _segment_bearing_degrees(start: tuple[float, float], end: tuple[float, float]) -> float:
    """Return the initial bearing in degrees from one (lat, lon) point to another."""
    lat1, lon1 = math.radians(start[0]), math.radians(start[1])
    lat2, lon2 = math.radians(end[0]), math.radians(end[1])
    delta_lon = lon2 - lon1
    y = math.sin(delta_lon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(delta_lon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _undirected_heading_delta(first: float, second: float) -> float:
    """Return the smallest angle in [0, 90] between two undirected bearings."""
    difference = abs((first - second + 180.0) % 360.0 - 180.0)
    return min(difference, 180.0 - difference)


def _parse_direction_polyline(value: Any, field: str = "travel_ordered_polyline") -> list[tuple[float, float]]:
    """Validate a WGS84 [lat, lon] polyline with at least two finite vertices."""
    if not isinstance(value, list) or len(value) < 2:
        raise ValueError(f"{field} must contain at least two [latitude, longitude] points")
    points: list[tuple[float, float]] = []
    for index, raw_point in enumerate(value):
        if not isinstance(raw_point, (list, tuple)) or len(raw_point) != 2:
            raise ValueError(f"{field}[{index}] must be [latitude, longitude]")
        lat = _finite_number(raw_point[0], f"{field}[{index}][0]")
        lon = _finite_number(raw_point[1], f"{field}[{index}][1]")
        if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
            raise ValueError(f"{field}[{index}] coordinates are outside WGS84 bounds")
        points.append((lat, lon))
    return points


def _validate_direction_provenance(evidence: Any) -> list[str]:
    """Return provenance violation codes for a direction geometry evidence document."""
    if not isinstance(evidence, dict) or evidence.get("schema_version") != 1 or isinstance(evidence.get("schema_version"), bool):
        return ["EVIDENCE_PROVENANCE_INVALID"]
    source = evidence.get("source")
    if not isinstance(source, dict):
        return ["EVIDENCE_PROVENANCE_INVALID"]
    url = source.get("url")
    digest = source.get("snapshot_sha256")
    retrieved_at = source.get("retrieved_at")
    if not isinstance(url, str) or not url.strip():
        return ["EVIDENCE_PROVENANCE_INVALID"]
    if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
        return ["EVIDENCE_PROVENANCE_INVALID"]
    if not isinstance(retrieved_at, str) or _UTC_TIMESTAMP_RE.fullmatch(retrieved_at) is None:
        return ["EVIDENCE_PROVENANCE_INVALID"]
    try:
        datetime.fromisoformat(retrieved_at[:-1] + "+00:00" if retrieved_at.endswith("Z") else retrieved_at)
    except ValueError:
        return ["EVIDENCE_PROVENANCE_INVALID"]
    return []


def parse_direction_geometry_evidence(evidence: Any) -> dict[str, Any]:
    """Strictly validate direction geometry evidence structure, provenance, and WGS84 lines."""
    provenance_violations = _validate_direction_provenance(evidence)
    if provenance_violations:
        raise ValueError("direction geometry evidence has invalid or missing provenance")
    directions = evidence.get("directions")
    if not isinstance(directions, dict) or not directions:
        raise ValueError("direction geometry evidence must contain a non-empty directions object")
    normalized: dict[str, dict[str, Any]] = {}
    for direction_key, entry in directions.items():
        if not isinstance(direction_key, str) or not direction_key:
            raise ValueError("direction geometry evidence keys must be non-empty direction keys")
        if not isinstance(entry, dict):
            raise ValueError(f"direction geometry evidence for {direction_key} must be an object")
        status = entry.get("status")
        if status not in {"VERIFIED", "UNVERIFIED"}:
            raise ValueError(f"direction geometry evidence for {direction_key} has an invalid status")
        record: dict[str, Any] = {"status": status}
        if status == "VERIFIED":
            line = _parse_direction_polyline(
                entry.get("travel_ordered_polyline"),
                f"directions[{direction_key}].travel_ordered_polyline",
            )
            link_ids = entry.get("source_road_link_ids")
            carriageway = entry.get("source_carriageway")
            if not isinstance(link_ids, list) or not link_ids or not all(
                isinstance(item, str) and item.strip() for item in link_ids
            ):
                raise ValueError(f"direction geometry evidence for {direction_key} requires source_road_link_ids")
            if not isinstance(carriageway, str) or not carriageway.strip():
                raise ValueError(f"direction geometry evidence for {direction_key} requires source_carriageway")
            record.update({
                "travel_ordered_polyline": [[lat, lon] for lat, lon in line],
                "source_road_link_ids": list(link_ids),
                "source_carriageway": carriageway,
            })
        elif "travel_ordered_polyline" in entry and entry.get("travel_ordered_polyline") is not None:
            record["travel_ordered_polyline"] = [
                [lat, lon] for lat, lon in _parse_direction_polyline(
                    entry.get("travel_ordered_polyline"),
                    f"directions[{direction_key}].travel_ordered_polyline",
                )
            ]
        normalized[direction_key] = record
    return {
        "schema_version": 1,
        "source": {
            "url": evidence["source"]["url"],
            "snapshot_sha256": evidence["source"]["snapshot_sha256"],
            "retrieved_at": evidence["source"]["retrieved_at"],
        },
        "directions": normalized,
    }


def _polyline_length_m(points: list[tuple[float, float]]) -> float:
    """Compute geodesic length over every ordered (lat, lon) polyline segment."""
    return sum(_pair_distance_m(first, second) for first, second in zip(points, points[1:]))


def _max_turn_degrees(points: list[tuple[float, float]]) -> float:
    """Return the largest interior turn angle in degrees after removing duplicate vertices."""
    cleaned: list[tuple[float, float]] = []
    for point in points:
        if not cleaned or _pair_distance_m(cleaned[-1], point) > 0.01:
            cleaned.append(point)
    largest = 0.0
    for index in range(1, len(cleaned) - 1):
        incoming = _segment_bearing_degrees(cleaned[index - 1], cleaned[index])
        outgoing = _segment_bearing_degrees(cleaned[index], cleaned[index + 1])
        delta = abs((outgoing - incoming + 180.0) % 360.0 - 180.0)
        largest = max(largest, delta)
    return largest


def _has_repeated_edge(points: list[tuple[float, float]]) -> bool:
    """Return true when an undirected polyline edge is traversed more than once."""
    cleaned: list[tuple[float, float]] = []
    for point in points:
        if not cleaned or _pair_distance_m(cleaned[-1], point) > 0.01:
            cleaned.append(point)
    seen: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    for first, second in zip(cleaned, cleaned[1:]):
        left = (round(first[0], 6), round(first[1], 6))
        right = (round(second[0], 6), round(second[1], 6))
        key = (left, right) if left <= right else (right, left)
        if key in seen:
            return True
        seen.add(key)
    return False


def _links_for_exact_token(
    ria_links: dict[str, list[tuple[tuple[float, float], ...]]], token: str
) -> list[tuple[tuple[float, float], ...]]:
    """Return all RIA link geometries whose localId has the exact carriageway token prefix."""
    pattern = re.compile(rf"^{re.escape(token)}(?:$|[ _(])", re.IGNORECASE)
    matched: list[tuple[tuple[float, float], ...]] = []
    for local_id, geometries in ria_links.items():
        if pattern.match(local_id):
            matched.extend(geometries)
    return matched


def _resolve_ria_carriageways(
    road_code: str | None,
    ria_links: dict[str, list[tuple[tuple[float, float], ...]]],
) -> tuple[bool, dict[str, list[tuple[tuple[float, float], ...]]], str | None, str | None]:
    """Resolve base and paired 'L' carriageway RIA link sets for a road code."""
    if not isinstance(road_code, str) or not road_code:
        return False, {}, None, None
    if road_code.startswith("A-"):
        base_token = "ССТ" if road_code == "A-6" else road_code
        reverse_token = base_token + "L"
        base_links = _links_for_exact_token(ria_links, base_token)
        reverse_links = _links_for_exact_token(ria_links, reverse_token)
        if base_links and reverse_links:
            return True, {"base": base_links, "L": reverse_links}, base_token, reverse_token
        single_links = base_links or reverse_links
        return False, {"single": single_links} if single_links else {}, base_token, reverse_token
    single_links: list[tuple[tuple[float, float], ...]] = []
    for local_id, geometries in ria_links.items():
        if _ria_road_id_matches(local_id, road_code):
            single_links.extend(geometries)
    return False, {"single": single_links} if single_links else {}, None, None


def _point_line_heading(point_index: int, points: list[tuple[float, float]]) -> float:
    """Return the local travel bearing at one polyline vertex in degrees."""
    if point_index + 1 < len(points):
        return _segment_bearing_degrees(points[point_index], points[point_index + 1])
    if point_index > 0:
        return _segment_bearing_degrees(points[point_index - 1], points[point_index])
    return 0.0


def _carriageway_run_violations(
    points: list[tuple[float, float]],
    expected_category: str,
    categories: dict[str, list[tuple[tuple[float, float], ...]]],
) -> tuple[list[str], str | None, float]:
    """Classify the full line against heading-matched RIA carriageways and flag switches."""
    cumulative = [0.0]
    for first, second in zip(points, points[1:]):
        cumulative.append(cumulative[-1] + _pair_distance_m(first, second))
    prepared: dict[str, list[tuple[tuple[float, float], tuple[float, float], float, float, float, float, float]]] = {}
    for category, geometries in categories.items():
        segments = []
        for geometry in geometries:
            for start, end in zip(geometry, geometry[1:]):
                if _pair_distance_m(start, end) <= 0.01:
                    continue
                segments.append((
                    start,
                    end,
                    _segment_bearing_degrees(start, end),
                    min(start[0], end[0]) - 0.003,
                    max(start[0], end[0]) + 0.003,
                    min(start[1], end[1]) - 0.004,
                    max(start[1], end[1]) + 0.004,
                ))
        prepared[category] = segments
    matched: list[tuple[int, str]] = []
    for index, point in enumerate(points):
        heading = _point_line_heading(index, points)
        best_category: str | None = None
        best_distance: float | None = None
        for category, segments in prepared.items():
            for start, end, segment_heading, min_lat, max_lat, min_lon, max_lon in segments:
                if not (min_lat <= point[0] <= max_lat and min_lon <= point[1] <= max_lon):
                    continue
                if _undirected_heading_delta(heading, segment_heading) > DIRECTION_HEADING_TOLERANCE_DEGREES:
                    continue
                distance = _distance_to_segment_m({"lat": point[0], "lon": point[1]}, start, end)
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    best_category = category
        if best_category is not None:
            matched.append((index, best_category))
    if not matched:
        return ["HEADING_MISMATCH"], None, 0.0
    runs: list[tuple[str, float]] = []
    run_start_index = matched[0][0]
    run_category = matched[0][1]
    run_last_index = matched[0][0]
    for index, category in matched[1:]:
        if category != run_category:
            runs.append((run_category, cumulative[run_last_index] - cumulative[run_start_index]))
            run_start_index = index
            run_category = category
        run_last_index = index
    runs.append((run_category, cumulative[run_last_index] - cumulative[run_start_index]))
    category_lengths: dict[str, float] = defaultdict(float)
    for category, length in runs:
        category_lengths[category] += length
    total_matched_length = sum(category_lengths.values())
    dominant = max(category_lengths, key=category_lengths.get)
    violations: list[str] = []
    if dominant != expected_category:
        violations.append("WRONG_CARRIAGEWAY")
    elif any(
        category != expected_category and length >= DIRECTION_SWITCH_MIN_RUN_M
        for category, length in runs
    ):
        violations.append("CARRIAGEWAY_SWITCH")
    dominant_fraction = (
        category_lengths[dominant] / total_matched_length if total_matched_length > 0 else 0.0
    )
    return violations, dominant, dominant_fraction


def _nearest_point_on_polyline(
    point: tuple[float, float], geometry: tuple[tuple[float, float], ...]
) -> tuple[float, float]:
    """Project a point onto a polyline in a local tangent plane and return the nearest point."""
    lat0, lon0 = math.radians(point[0]), math.radians(point[1])
    scale_x = EARTH_RADIUS_M * math.cos(lat0) * math.pi / 180.0
    scale_y = EARTH_RADIUS_M * math.pi / 180.0
    best: tuple[float, float] | None = None
    best_distance = math.inf
    for start, end in zip(geometry, geometry[1:]):
        ax, ay = (start[1] - point[1]) * scale_x, (start[0] - point[0]) * scale_y
        bx, by = (end[1] - point[1]) * scale_x, (end[0] - point[0]) * scale_y
        dx, dy = bx - ax, by - ay
        length_squared = dx * dx + dy * dy
        fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length_squared))
        candidate = (
            point[0] + (start[0] + fraction * (end[0] - start[0]) - point[0]),
            point[1] + (start[1] + fraction * (end[1] - start[1]) - point[1]),
        )
        distance = _pair_distance_m(point, candidate)
        if distance < best_distance:
            best_distance = distance
            best = candidate
    return best if best is not None else geometry[0]


def _side_dot_m(
    forward: list[tuple[float, float]],
    reverse: list[tuple[float, float]],
) -> float:
    """Return right-hand side dot in metres: right-hand traffic expects the other carriageway left (<0)."""
    middle = len(forward) // 2
    first = forward[middle]
    next_index = min(middle + 5, len(forward) - 1)
    if next_index == middle:
        next_index = max(0, middle - 1)
    second = forward[next_index]
    if second == first:
        return 0.0
    scale_x = 111_320.0 * math.cos(math.radians(first[0]))
    scale_y = 110_540.0
    vx = (second[1] - first[1]) * scale_x
    vy = (second[0] - first[0]) * scale_y
    norm = math.hypot(vx, vy) or 1.0
    vx, vy = vx / norm, vy / norm
    right_x, right_y = vy, -vx
    reverse_geometry = tuple(reverse)
    nearest = _nearest_point_on_polyline(first, reverse_geometry)
    lx = (nearest[1] - first[1]) * scale_x
    ly = (nearest[0] - first[0]) * scale_y
    return lx * right_x + ly * right_y


def evaluate_direction_geometry(
    report: dict[str, Any],
    evidence: dict[str, Any] | None,
    ria_links: dict[str, list[tuple[tuple[float, float], ...]]] | None = None,
) -> dict[str, Any]:
    """Evaluate optional per-direction RIA geometry evidence and return violations and metrics."""
    sections = report.get("sections") if isinstance(report, dict) else None
    if not isinstance(sections, list):
        sections = []
    summary = {
        "sections": len(sections),
        "directions": 0,
        "paired_sections": 0,
        "single_sections": 0,
        "violations": 0,
        "side_violations": 0,
    }
    if evidence is None:
        return {
            "applicable": False,
            "valid": True,
            "summary": summary,
            "sections": {},
            "violations": [],
        }
    violations: list[dict[str, Any]] = []
    outputs: dict[str, Any] = {}

    def add_violation(code: str, section_key: str | None, direction: str | None, detail: str = "") -> None:
        """Append one structured direction geometry violation record."""
        violations.append({
            "code": code,
            "section_key": section_key,
            "direction": direction,
            "detail": detail,
        })

    provenance_codes = _validate_direction_provenance(evidence)
    for code in provenance_codes:
        add_violation(code, None, None, "evidence provenance or schema invalid")
    if provenance_codes:
        summary["violations"] = len(violations)
        return {
            "applicable": True,
            "valid": False,
            "summary": summary,
            "sections": outputs,
            "violations": violations,
        }
    evidence_directions = evidence.get("directions")
    if not isinstance(evidence_directions, dict):
        add_violation("MALFORMED_DIRECTION_EVIDENCE", None, None, "directions must be an object")
        summary["violations"] = len(violations)
        return {"applicable": True, "valid": False, "summary": summary, "sections": outputs, "violations": violations}
    if not isinstance(ria_links, dict) or not ria_links:
        add_violation("RIA_EVIDENCE_MISSING", None, None, "RIA road-link evidence is required")
    rows_by_key: dict[str, dict[str, Any]] = {}
    for row in report.get("rows", []) if isinstance(report, dict) else []:
        if isinstance(row, dict) and isinstance(row.get("direction_key"), str):
            rows_by_key[row["direction_key"]] = row

    for section in sections:
        if not isinstance(section, dict):
            add_violation("MALFORMED_SECTION", None, None, "section must be an object")
            continue
        section_key = section.get("section_key")
        road_code = section.get("road_code")
        section_directions = section.get("directions")
        if not isinstance(section_directions, list) or len(section_directions) != 2:
            add_violation("INCOMPLETE_DIRECTION_PAIR", section_key, None, "section requires two direction records")
            continue
        ordered: list[tuple[str, dict[str, Any]]] = []
        forward_record = next(
            (item for item in section_directions
             if isinstance(item, dict) and isinstance(item.get("start_chainage_m"), int)
             and isinstance(item.get("end_chainage_m"), int)
             and item["start_chainage_m"] < item["end_chainage_m"]),
            None,
        )
        reverse_record = next(
            (item for item in section_directions if isinstance(item, dict) and item is not forward_record),
            None,
        )
        if forward_record is None or reverse_record is None:
            add_violation("INCOMPLETE_DIRECTION_PAIR", section_key, None, "cannot order forward/reverse directions")
            forward_record, reverse_record = (
                (section_directions[0], section_directions[1])
                if isinstance(section_directions[0], dict) and isinstance(section_directions[1], dict)
                else (None, None)
            )
            if forward_record is None or reverse_record is None:
                continue
        ordered = [("forward", forward_record), ("reverse", reverse_record)]
        for name, record in ordered:
            if not isinstance(record.get("direction_key"), str) or not record["direction_key"]:
                add_violation("INCOMPLETE_DIRECTION_PAIR", section_key, name, "direction_key missing")
        section_rows = [
            rows_by_key[record["direction_key"]]
            for _, record in ordered
            if record.get("direction_key") in rows_by_key
        ]
        quarantine_reason = section.get("quarantine_reason")
        if quarantine_reason is None:
            quarantine_reason = _section_conflict(section_rows)
        section_output: dict[str, Any] = {
            "road_code": road_code,
            "paired": False,
            "side_dot_m": None,
            "directions": {},
            "status": "QUARANTINE" if quarantine_reason else "PASS",
            "declared_span_m": section.get("declared_span_m") if quarantine_reason else None,
            "quarantine_reason": quarantine_reason,
            "skip_declared_length_gate": bool(quarantine_reason),
        }
        if quarantine_reason:
            section_output["length_conflict"] = quarantine_reason
        outputs[section_key] = section_output
        parsed_lines: dict[str, list[tuple[float, float]]] = {}
        entry_status: dict[str, str] = {}
        for name, record in ordered:
            direction_key = record.get("direction_key")
            entry = evidence_directions.get(direction_key) if isinstance(direction_key, str) else None
            direction_output: dict[str, Any] = {"direction_key": direction_key}
            section_output["directions"][name] = direction_output
            if entry is None:
                add_violation("MISSING_DIRECTION_GEOMETRY_EVIDENCE", section_key, name, "direction evidence missing")
                continue
            if not isinstance(entry, dict):
                add_violation("MALFORMED_DIRECTION_EVIDENCE", section_key, name, "entry must be an object")
                continue
            status = entry.get("status")
            entry_status[name] = status if isinstance(status, str) else ""
            if status != "VERIFIED":
                if status == "UNVERIFIED":
                    add_violation("UNVERIFIED_DIRECTION_GEOMETRY", section_key, name, "evidence status is UNVERIFIED")
                else:
                    add_violation("MALFORMED_DIRECTION_EVIDENCE", section_key, name, "invalid evidence status")
                continue
            try:
                line = _parse_direction_polyline(
                    entry.get("travel_ordered_polyline"),
                    f"directions[{direction_key}].travel_ordered_polyline",
                )
            except ValueError as error:
                add_violation("MALFORMED_DIRECTION_COORDINATES", section_key, name, str(error))
                continue
            link_ids = entry.get("source_road_link_ids")
            carriageway = entry.get("source_carriageway")
            if not isinstance(link_ids, list) or not link_ids or not all(
                isinstance(item, str) and item.strip() for item in link_ids
            ) or not isinstance(carriageway, str) or not carriageway.strip():
                add_violation("MALFORMED_DIRECTION_EVIDENCE", section_key, name, "missing source link provenance")
                continue
            parsed_lines[name] = line
            direction_output.update({
                "geometry_len_m": _polyline_length_m(line),
                "source_carriageway": carriageway,
                "source_road_link_ids": list(link_ids),
            })
            if quarantine_reason:
                direction_output["declared_length_conflict"] = quarantine_reason
        # Both halves of a pair must be present and verified.
        missing_or_bad = [name for name, _ in ordered if name not in parsed_lines]
        if missing_or_bad and len(missing_or_bad) == 1 and any(
            name not in parsed_lines and evidence_directions.get(record.get("direction_key")) is not None
            for name, record in ordered
        ):
            add_violation("INCOMPLETE_DIRECTION_PAIR", section_key, missing_or_bad[0], "one direction of pair is unverified")
        elif missing_or_bad and len(missing_or_bad) == 1:
            add_violation("INCOMPLETE_DIRECTION_PAIR", section_key, missing_or_bad[0], "one direction of pair is missing")

        paired, categories, base_token, reverse_token = (
            _resolve_ria_carriageways(road_code, ria_links) if isinstance(ria_links, dict) else (False, {}, None, None)
        )
        section_output["paired"] = paired
        if paired:
            summary["paired_sections"] += 1
        else:
            summary["single_sections"] += 1
        declared_span = section.get("declared_span_m")
        if not isinstance(declared_span, (int, float)) or isinstance(declared_span, bool):
            if not parsed_lines:
                declared_span = None
            else:
                forward_keys = ordered[0][1].get("direction_key")
                row = rows_by_key.get(forward_keys) if isinstance(forward_keys, str) else None
                declared_span = row.get("declared_span_m") if isinstance(row, dict) else None

        for name, record in ordered:
            line = parsed_lines.get(name)
            direction_output = section_output["directions"].get(name, {"direction_key": record.get("direction_key")})
            if line is None:
                continue
            summary["directions"] += 1
            line_length = direction_output["geometry_len_m"]
            max_turn = _max_turn_degrees(line)
            repeated = _has_repeated_edge(line)
            direction_output["max_turn_degrees"] = max_turn
            direction_output["repeated_edge"] = repeated
            if repeated:
                add_violation("REPEATED_EDGE", section_key, name, "polyline traverses an edge more than once")
            if max_turn > DIRECTION_MAX_TURN_DEGREES:
                add_violation("TURN_EXCEEDS_150", section_key, name, f"turn {max_turn:.1f} deg")
            if not section_output.get("skip_declared_length_gate") and isinstance(declared_span, (int, float)) and not isinstance(declared_span, bool) and declared_span > DIRECTION_LENGTH_REFERENCE_MIN_M:
                relative = abs(line_length / declared_span - 1.0)
                if relative > DIRECTION_LENGTH_TOLERANCE:
                    add_violation(
                        "DIRECTION_LENGTH_OUT_OF_TOLERANCE",
                        section_key,
                        name,
                        f"line {line_length:.1f} m vs declared {declared_span} m",
                    )
            # Travel order relative to official mapped endpoints.
            row = rows_by_key.get(record.get("direction_key"))
            if isinstance(row, dict):
                mapped = row.get("mapped_coordinates")
                if isinstance(mapped, dict) and isinstance(mapped.get("start"), dict) and isinstance(mapped.get("end"), dict):
                    try:
                        start_point = (
                            _finite_number(mapped["start"].get("lat"), "mapped.start.lat"),
                            _finite_number(mapped["start"].get("lon"), "mapped.start.lon"),
                        )
                        end_point = (
                            _finite_number(mapped["end"].get("lat"), "mapped.end.lat"),
                            _finite_number(mapped["end"].get("lon"), "mapped.end.lon"),
                        )
                        direct = _pair_distance_m(line[0], start_point) + _pair_distance_m(line[-1], end_point)
                        swapped = _pair_distance_m(line[0], end_point) + _pair_distance_m(line[-1], start_point)
                        if swapped + 1.0 < direct:
                            add_violation(
                                "DIRECTION_TRAVEL_ORDER",
                                section_key,
                                name,
                                "polyline start/end are reversed relative to the official row",
                            )
                    except ValueError:
                        add_violation("MALFORMED_DIRECTION_EVIDENCE", section_key, name, "invalid mapped coordinates")
            # Lateral and carriageway gates.
            if not isinstance(ria_links, dict) or not ria_links:
                continue
            expected_category = ("base" if name == "forward" else "L") if paired else "single"
            expected_geometries = categories.get(expected_category, [])
            if not expected_geometries:
                add_violation("RIA_ROAD_NOT_FOUND", section_key, name, f"no RIA link for {road_code}")
                continue
            distances = [
                _distance_to_road({"lat": point[0], "lon": point[1]}, expected_geometries)
                for point in line
            ]
            ordered_distances = sorted(distances)
            median = (
                ordered_distances[len(ordered_distances) // 2]
                if len(ordered_distances) % 2
                else (
                    ordered_distances[len(ordered_distances) // 2 - 1]
                    + ordered_distances[len(ordered_distances) // 2]
                ) / 2.0
            )
            maximum = max(distances)
            direction_output["median_lateral_m"] = median
            direction_output["max_lateral_m"] = maximum
            if median > DIRECTION_LATERAL_MEDIAN_LIMIT_M:
                add_violation(
                    "LATERAL_MEDIAN_EXCEEDED",
                    section_key,
                    name,
                    f"median lateral {median:.3f} m",
                )
            if maximum > DIRECTION_LATERAL_MAX_LIMIT_M:
                add_violation(
                    "LATERAL_MAX_EXCEEDED",
                    section_key,
                    name,
                    f"max lateral {maximum:.3f} m",
                )
            if paired:
                run_violations, dominant, fraction = _carriageway_run_violations(line, expected_category, categories)
                direction_output["carriageway"] = dominant
                direction_output["expected_carriageway"] = base_token if expected_category == "base" else reverse_token
                for code in run_violations:
                    if code == "WRONG_CARRIAGEWAY":
                        add_violation(code, section_key, name, f"dominant carriageway {dominant}")
                    else:
                        add_violation(code, section_key, name, f"carriageway classification {fraction:.2f}")
        if paired and "forward" in parsed_lines and "reverse" in parsed_lines:
            side_dot = _side_dot_m(parsed_lines["forward"], parsed_lines["reverse"])
            section_output["side_dot_m"] = side_dot
            if side_dot >= 0.0:
                summary["side_violations"] += 1
                add_violation(
                    "SIDE_VIOLATION",
                    section_key,
                    None,
                    f"side dot {side_dot:.1f} m (expected < 0)",
                )
    summary["violations"] = len(violations)
    return {
        "applicable": True,
        "valid": not violations,
        "summary": summary,
        "sections": outputs,
        "violations": violations,
    }


def validate_direction_geometry_evidence(
    report: dict[str, Any],
    evidence: dict[str, Any] | None,
    ria_links: dict[str, list[tuple[tuple[float, float], ...]]] | None = None,
) -> dict[str, Any]:
    """Validate direction geometry evidence or raise ValueError listing every failing gate."""
    result = evaluate_direction_geometry(report, evidence, ria_links)
    if not result["valid"]:
        codes = sorted({item["code"] for item in result["violations"]})
        raise ValueError("direction geometry validation failed: " + ", ".join(codes))
    return result


def _endpoint_label(label: str) -> str:
    """Normalize endpoint labels for reciprocal pairing without changing source text."""
    without_repair = _REPAIR_RE.sub("", label)
    without_chainage = _CHAINAGE_RE.sub("", without_repair)
    without_chainage = re.sub(r"[()]", "", without_chainage)
    return " ".join(without_chainage.casefold().split())


def _section_conflict(row_records: list[dict[str, Any]]) -> str | None:
    """Return the explicit known C1/C2 quarantine reason for a matching section."""
    if not row_records:
        return None
    road = row_records[0].get("road_code")
    if road is None:
        return None
    endpoints = {
        _endpoint_label(row.get("raw_labels", {}).get(endpoint, ""))
        for row in row_records for endpoint in ("start", "end")
    }
    if road == "1" and any("жеглица" in value for value in endpoints) and any("срацимирово" in value for value in endpoints):
        return "KNOWN_CONFLICT_C1"
    if road == "A-2" and any("девня" in value for value in endpoints) and any("игнатиево" in value for value in endpoints):
        return "KNOWN_CONFLICT_C2"
    return None


def verify_inventory(
    inventory: dict[str, Any],
    chainage: ChainageIndex,
    ria_links: dict[str, list[tuple[tuple[float, float], ...]]] | None = None,
    ria_error: str | None = None,
) -> dict[str, Any]:
    """Verify every parsed directional row and section while preserving source values."""
    verified_rows: list[dict[str, Any]] = []
    row_by_direction: dict[str, dict[str, Any]] = {}
    for source_row in inventory["rows"]:
        road_code = map_road_code(source_row["road_label"])
        row_reasons: list[str] = []
        endpoint_audit: dict[str, dict[str, Any] | None] = {"start": None, "end": None}
        mapped_coordinates: dict[str, dict[str, float] | None] = {"start": None, "end": None}
        if road_code is None:
            row_reasons.append("ROAD_CODE_UNKNOWN")
            row_status = "ROAD_CODE_UNKNOWN"
        else:
            endpoint_statuses: list[str] = []
            for endpoint, field in (("start", "start_chainage_m"), ("end", "end_chainage_m")):
                km_m = source_row[field]
                audit: dict[str, Any]
                if km_m is None:
                    audit = {"status": "CHAINAGE_UNVERIFIED", "reason": "OFFICIAL_CHAINAGE_MISSING"}
                else:
                    audit = chainage.interpolate(road_code, km_m)
                endpoint_audit[endpoint] = audit
                endpoint_statuses.append(audit["status"])
                if audit["status"] == "CHAINAGE_OK":
                    mapped_coordinates[endpoint] = audit["coordinates"]
            errors = [status for status in endpoint_statuses if status != "CHAINAGE_OK"]
            if errors:
                precedence = ("CHAINAGE_AMBIGUOUS", "CHAINAGE_GAP", "CHAINAGE_UNVERIFIED")
                row_status = next(status for status in precedence if status in errors)
                row_reasons.extend(dict.fromkeys(errors))
            else:
                row_status = "CHAINAGE_OK"
        start_m, end_m = source_row["start_chainage_m"], source_row["end_chainage_m"]
        declared_span = abs(end_m - start_m) if start_m is not None and end_m is not None else None
        coordinate_distance = None
        if mapped_coordinates["start"] is not None and mapped_coordinates["end"] is not None:
            coordinate_distance = _haversine_m(mapped_coordinates["start"], mapped_coordinates["end"])
        row = {
            "direction_key": source_row["direction_key"],
            "section_key": source_row["section_key"],
            "official_status": source_row["status"],
            "raw_labels": {
                "road": source_row["road_raw"],
                "start": source_row["start_raw"],
                "end": source_row["end_raw"],
            },
            "road_code": road_code,
            "chainage_m": {"start": start_m, "end": end_m},
            "declared_span_m": declared_span,
            "mapped_coordinates": mapped_coordinates,
            "endpoint_audit": endpoint_audit,
            "coordinate_distance_m": coordinate_distance,
            "status": row_status,
            "reasons": row_reasons,
        }
        verified_rows.append(row)
        row_by_direction[row["direction_key"]] = row

    verified_sections: list[dict[str, Any]] = []
    for source_section in inventory["sections"]:
        rows = [row_by_direction[key] for key in source_section["direction_keys"] if key in row_by_direction]
        reasons: list[str] = []
        requires: list[str] = ["RIA_ALIGNMENT"]
        direction_records = [{
            "direction_key": row["direction_key"],
            "official_status": row["official_status"],
            "start_label": row["raw_labels"]["start"],
            "end_label": row["raw_labels"]["end"],
            "start_chainage_m": row["chainage_m"]["start"],
            "end_chainage_m": row["chainage_m"]["end"],
            "declared_span_m": row["declared_span_m"],
            "mapped_span_m": row["coordinate_distance_m"],
            "status": row["status"],
            "reasons": row["reasons"],
        } for row in rows]
        if len(rows) != 2:
            reasons.append("SECTION_DIRECTION_COUNT")
        if len(rows) == 2:
            endpoints = [
                sorted((_endpoint_label(row["raw_labels"]["start"]), _endpoint_label(row["raw_labels"]["end"])))
                for row in rows
            ]
            if endpoints[0] != endpoints[1]:
                reasons.append("DIRECTION_MISMATCH")
            spans = [row["declared_span_m"] for row in rows]
            if None in spans or abs(spans[0] - spans[1]) > 2:
                reasons.append("DIRECTION_MISMATCH")
        if any(row["status"] != "CHAINAGE_OK" for row in rows):
            reasons.extend(reason for row in rows for reason in row["reasons"])
        chainage_ok = len(rows) == 2 and all(row["status"] == "CHAINAGE_OK" for row in rows)
        conflict = _section_conflict(rows)
        if conflict:
            reasons.append(conflict)
        road_codes = {row["road_code"] for row in rows}
        road_code = next(iter(road_codes)) if len(road_codes) == 1 else None
        declared_spans = [row["declared_span_m"] for row in rows if row["declared_span_m"] is not None]
        mapped_spans = [row["coordinate_distance_m"] for row in rows if row["coordinate_distance_m"] is not None]
        endpoints_raw = []
        if rows:
            endpoints_raw = [rows[0]["raw_labels"]["start"], rows[0]["raw_labels"]["end"]]

        ria_alignment = "UNVERIFIED"
        ria_median_distance = None
        ria_road_link_ids: list[str] = []
        if ria_links is not None and road_code is not None:
            ria_road_link_ids = sorted(local_id for local_id in ria_links if _ria_road_id_matches(local_id, road_code))
            matched = [geometry for local_id in ria_road_link_ids for geometry in ria_links[local_id]]
            if not matched:
                ria_alignment = "ROAD_NOT_FOUND"
                reasons.append("RIA_ROAD_NOT_FOUND")
            else:
                distances = [
                    _distance_to_road(point, matched)
                    for row in rows for point in row["mapped_coordinates"].values() if point is not None
                ]
                if not distances:
                    ria_alignment = "UNVERIFIED"
                    if ria_error:
                        reasons.append("RIA_ALIGNMENT_UNVERIFIED")
                else:
                    ria_median_distance = sorted(distances)[len(distances) // 2] if len(distances) % 2 else sum(sorted(distances)[len(distances) // 2 - 1:len(distances) // 2 + 1]) / 2
                    ria_alignment = "OK" if ria_median_distance <= RIA_ALIGNMENT_TOLERANCE_M else "MISMATCH"
                    if ria_alignment == "MISMATCH":
                        reasons.append("RIA_MISMATCH")
        elif ria_links is not None:
            ria_alignment = "ROAD_NOT_FOUND"
            reasons.append("RIA_ROAD_NOT_FOUND")
        elif ria_error:
            reasons.append("RIA_ALIGNMENT_UNVERIFIED")

        structural_review = any(reason in reasons for reason in ("SECTION_DIRECTION_COUNT", "DIRECTION_MISMATCH"))
        if ria_alignment != "UNVERIFIED":
            requires = []
        if conflict:
            status = "QUARANTINE"
        elif structural_review or not chainage_ok:
            status = "REVIEW"
        elif ria_alignment == "OK":
            status = "PASS"
            requires = []
        else:
            status = "REVIEW"
            if ria_alignment == "UNVERIFIED":
                reasons.append("RIA_ALIGNMENT_UNVERIFIED")
        verified_sections.append({
            "section_key": source_section["section_key"],
            "road_label": source_section["road_label"],
            "road_code": road_code,
            "endpoints": endpoints_raw,
            "declared_span_m": max(declared_spans) if declared_spans else None,
            "mapped_span_m": sum(mapped_spans) / len(mapped_spans) if mapped_spans else None,
            "chainage_status": "CHAINAGE_OK" if chainage_ok else "REVIEW",
            "directions": direction_records,
            "ria_alignment": ria_alignment,
            "ria_road_link_ids": ria_road_link_ids,
            "ria_median_distance_m": ria_median_distance,
            "status": status,
            "reasons": sorted(set(reasons)),
            "requires": requires if status != "QUARANTINE" else [],
        })

    chainage_ok_sections = sum(section["chainage_status"] == "CHAINAGE_OK" for section in verified_sections)
    summary = {
        "rows": len(verified_rows),
        "sections": len(verified_sections),
        "mapped_rows": sum(row["status"] == "CHAINAGE_OK" for row in verified_rows),
        "unresolved_rows": sum(row["status"] != "CHAINAGE_OK" for row in verified_rows),
        "chainage_ok_sections": chainage_ok_sections,
        "chainage_unverified_sections": sum(section["chainage_status"] != "CHAINAGE_OK" for section in verified_sections),
        "review_sections": sum(section["status"] == "REVIEW" for section in verified_sections),
        "quarantine_sections": sum(section["status"] == "QUARANTINE" for section in verified_sections),
        "pass_sections": sum(section["status"] == "PASS" for section in verified_sections),
    }
    return {"summary": summary, "rows": verified_rows, "sections": verified_sections}


def build_report(source_path: Path, km_points_path: Path, ria_path: Path | None = None) -> dict[str, Any]:
    """Build a provenance-rich report from archived BGTOLL, АПИ, and optional RIA inputs."""
    source_bytes = Path(source_path).read_bytes()
    km_bytes = Path(km_points_path).read_bytes()
    inventory = parse_inventory(source_bytes)
    chainage = ChainageIndex.from_file(km_points_path)
    ria_links = None
    ria_error = None
    if ria_path is not None:
        try:
            ria_links = load_ria_road_links(ria_path)
        except ValueError as error:
            ria_error = str(error)
    result = verify_inventory(inventory, chainage, ria_links=ria_links, ria_error=ria_error)
    return {
        "source_path": str(source_path),
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "km_points_path": str(km_points_path),
        "km_points_sha256": hashlib.sha256(km_bytes).hexdigest(),
        "ria_road_links_path": str(ria_path) if ria_path is not None else None,
        "ria_error": ria_error,
        **result,
    }


def main(argv: list[str] | None = None) -> int:
    """Run the verifier CLI and write its complete JSON report to the requested path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="archived official BGTOLL HTML")
    parser.add_argument("--km-points", required=True, type=Path, help="official АПИ km_points JSON")
    parser.add_argument("--output", required=True, type=Path, help="destination JSON verification report")
    parser.add_argument("--ria-road-links", type=Path, help="optional RIA INSPIRE RoadLink GML")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.source, args.km_points, args.ria_road_links)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        args.output.write_text(encoded, encoding="utf-8")
        print(json.dumps(report["summary"], ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
        print(f"zone verification failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
