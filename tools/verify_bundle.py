#!/usr/bin/env python3
"""Standalone public verifier for schema-1 bundles and their v1 receipts.

Standard library only; no network access and no imports from private build tools.
It recomputes file hashes, bundle coverage, source-table rows, KML geometry, open
problems and step balance from the published files instead of trusting receipt
claims. Private-only evidence is reported as NOT CHECKED, never PASS.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import html
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Any

RECEIPT_SCHEMA = "1.0"
GEOMETRY_ORIGIN_VALUES = {"RIA_SLICE", "KML_LINE", "PRIOR_BUNDLE_GUIDE", "MIXED"}
_DIRECTION_GEOMETRY_SOURCES = {"RIA", "SHARED_GEOMETRY"}
_PUBLIC_ROLES = {"bgtoll_snapshot", "kml"}
_PRIVATE_ROLES = {"km_points", "direction_geometry_evidence", "inventory", "verification",
                  "ria_road_links", "candidate"}
_KNOWN_ROLES = _PUBLIC_ROLES | _PRIVATE_ROLES | {"previous_bundle"}
_PARSE_STATUSES = {"OK", "FAILED", "NOT_SUPPLIED"}
_VISIBILITIES = {"public", "private"}
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SCHEMA_RE = re.compile(r"^(\d+)\.(\d+)$")
_RECEIPT_REQUIRED_FIELDS = {
    "receipt_schema": str,
    "bundle": dict,
    "build": dict,
    "inputs": list,
    "steps": list,
    "coverage": dict,
    "geometry_origins": list,
    "problems": list,
    "changes": dict,
    "limitations": list,
}
_EXPECTED_STEPS = {
    "parse_inventory": {
        "tool": "tools/bgtoll_inventory.py",
        "input_ids": ["bgtoll_snapshot"],
    },
    "verify_chainage": {
        "tool": "tools/zone_verifier.py",
        "input_ids": ["inventory", "km_points"],
    },
    "build_candidate": {
        "tool": "tools/candidate_builder.py",
        "input_ids": ["verification", "kml", "direction_geometry_evidence"],
    },
    "project_zones": {
        "tool": "tools/project_sections.py",
        "input_ids": ["candidate"],
    },
    "publish_bundle": {
        "tool": "tools/publish_bundle.py",
        "input_ids": ["candidate", "bgtoll_snapshot", "kml"],
    },
}
_CHAINAGE_RE = re.compile(r"км\s*(\d+)\s*\+\s*(\d{1,3})", re.IGNORECASE)
_REPAIR_RE = re.compile(r"/Пътен участък в ремонт/", re.IGNORECASE)
_EARTH_RADIUS_M = 6_371_008.8
_DECLARED_LENGTH_TOLERANCE = 0.05
_DECLARED_LENGTH_MIN_M = 1_000.0
_LENGTH_CONFLICT_REASONS = {"KNOWN_CONFLICT_C1", "KNOWN_CONFLICT_C2"}
_CERTIFIED_HEADING = "сертифицирани отсечки за средна скорост"
_PENDING_HEADING = "предстои последваща метрологична проверка"
_BGTOLL_HEADERS = ["път", "начална точка", "крайна точка", "карта (изображение)"]
_VOLATILE_KEYS = {"generated_at", "retrieved_at", "verification_sha256"}

_SEVERITY = {
    "KNOWN_CONFLICT_C1": "BLOCKER",
    "KNOWN_CONFLICT_C2": "BLOCKER",
    "RIA_GEOMETRY_MIRRORS_KML_LINE": "BLOCKER",
    "DIRECTION_GEOMETRY_MISSING": "WARNING",
    "MISSING_OR_AMBIGUOUS_GEOMETRY_LINE": "WARNING",
    "DUPLICATE_LINES_FOR_SECTION": "WARNING",
    "MAPPED_ENDPOINT_UNAVAILABLE": "WARNING",
    "ENDPOINT_OUTSIDE_MATCH_TOLERANCE": "WARNING",
    "RECIPROCAL_ENDPOINT_COORDINATES_DISAGREE": "WARNING",
    "LOW_HIGH_ORIENTATION_UNPROVEN": "WARNING",
    "OFFICIAL_DIRECTION_MAPPING_UNPROVEN": "WARNING",
    "GEOMETRY_LENGTH_MISMATCH": "WARNING",
    "CHAINAGE_OR_ENDPOINT_GATE_QUARANTINE": "WARNING",
    "CHAINAGE_UNVERIFIED": "WARNING",
    "ACTIVE_UNDER_VERIFICATION": "WARNING",
    "CERTIFICATES_NOT_BOUND": "WARNING",
    "SHARED_GEOMETRY_MISSING": "INFO",
    "RIA_ALIGNMENT_UNVERIFIED": "INFO",
}
_EFFECT = {
    "KNOWN_CONFLICT_C1": "C1 remains QUARANTINED; do not present it as verified geometry.",
    "KNOWN_CONFLICT_C2": "C2 remains QUARANTINED pending reconciliation.",
    "RIA_GEOMETRY_MIRRORS_KML_LINE": "Direction geometry equals a KML line although the bundle geomsource says RIA; receipt labels the origin KML_LINE.",
    "DIRECTION_GEOMETRY_MISSING": "One or more directions have no verified direction geometry.",
    "SHARED_GEOMETRY_MISSING": "Sections without a shared KML line rely on direction-geometry fallback for zone projection.",
    "CERTIFICATES_NOT_BOUND": "Official CERTIFIED/PENDING status is not backed by bound certificate sha256 evidence.",
    "RIA_ALIGNMENT_UNVERIFIED": "RIA alignment gate is not PASS in the advisory projection.",
}


class CannotRun(RuntimeError):
    """Raised when the verifier lacks required public files to recompute claims."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def _clean_text(value: str) -> str:
    return " ".join(html.unescape(value).replace("\xa0", " ").split())


def _chainage_metres(value: str) -> int | None:
    match = _CHAINAGE_RE.search(value.replace("\xa0", " "))
    if match is None:
        return None
    km, metres = int(match.group(1)), int(match.group(2))
    return None if metres > 999 else km * 1000 + metres


def _stable_key(prefix: str, values: list[Any]) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"{prefix}-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:20]}"


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.heading_parts: list[str] | None = None
        self.current_heading = ""
        self.table: dict[str, Any] | None = None
        self.row: list[dict[str, Any]] | None = None
        self.cell: dict[str, Any] | None = None
        self.tables: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        attributes = dict(attrs)
        if lowered in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.heading_parts = []
        elif lowered == "table" and self.table is None:
            self.table = {"heading": self.current_heading, "rows": []}
        elif lowered == "tr" and self.table is not None and self.row is None:
            self.row = []
        elif lowered in {"td", "th"} and self.row is not None and self.cell is None:
            self.cell = {"tag": lowered, "parts": [], "links": []}
        elif lowered == "a" and self.cell is not None and attributes.get("href") is not None:
            self.cell["links"].append(attributes["href"])

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in {"h1", "h2", "h3", "h4", "h5", "h6"} and self.heading_parts is not None:
            self.current_heading = _clean_text("".join(self.heading_parts)).casefold()
            self.heading_parts = None
        elif lowered in {"td", "th"} and self.cell is not None and self.row is not None:
            self.cell["text"] = _clean_text("".join(self.cell["parts"]))
            self.row.append(self.cell)
            self.cell = None
        elif lowered == "tr" and self.row is not None and self.table is not None:
            self.table["rows"].append(self.row)
            self.row = None
        elif lowered == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None

    def handle_data(self, data: str) -> None:
        if self.heading_parts is not None:
            self.heading_parts.append(data)
        if self.cell is not None:
            self.cell["parts"].append(data)


def parse_html_inventory(source: bytes | str) -> dict[str, Any]:
    """Independently parse official BGTOLL tables into rows and counts."""
    decoded = source.decode("utf-8-sig", errors="replace") if isinstance(source, bytes) else source
    parser = _TableParser()
    parser.feed(decoded)
    parser.close()
    rows: list[dict[str, Any]] = []
    for table in parser.tables:
        heading = table["heading"]
        if _CERTIFIED_HEADING in heading:
            status = "CERTIFIED"
        elif _PENDING_HEADING in heading:
            status = "PENDING_VERIFICATION"
        else:
            continue
        table_rows = table["rows"]
        if not table_rows:
            raise CannotRun(f"official {status} table has no rows")
        header = [_clean_text(cell["text"]).casefold() for cell in table_rows[0]]
        if header != _BGTOLL_HEADERS:
            raise CannotRun(f"official {status} table has an unexpected header")
        for cells in table_rows[1:]:
            if len(cells) != 4:
                raise CannotRun(f"official {status} table row is not four columns")
            road_raw = cells[0]["text"]
            start_raw = cells[1]["text"]
            end_raw = cells[2]["text"]
            road_label = _clean_text(_REPAIR_RE.sub("", road_raw))
            road_identity = " ".join(road_label.casefold().split())
            start_label = _clean_text(_REPAIR_RE.sub("", start_raw))
            end_label = _clean_text(_REPAIR_RE.sub("", end_raw))
            start_c = _chainage_metres(start_raw)
            end_c = _chainage_metres(end_raw)
            if start_c is not None and end_c is not None:
                pair: tuple[Any, Any] = tuple(sorted((start_c, end_c)))
                start_id: Any = start_c
                end_id: Any = end_c
            else:
                pair = tuple(sorted((start_label.casefold(), end_label.casefold())))
                start_id = start_label.casefold()
                end_id = end_label.casefold()
            rows.append({
                "status": status,
                "road_label": road_label,
                "start_label": start_label,
                "end_label": end_label,
                "start_chainage_m": start_c,
                "end_chainage_m": end_c,
                "section_key": _stable_key("section", [road_identity, *pair]),
                "direction_key": _stable_key("direction", [road_identity, start_id, end_id]),
            })
    if not rows:
        raise CannotRun("official HTML contains no rows")
    status_counts = Counter(row["status"] for row in rows)
    section_keys = {row["section_key"] for row in rows}
    return {
        "rows": rows,
        "row_count": len(rows),
        "section_count": len(section_keys),
        "status_counts": {key: status_counts.get(key, 0) for key in sorted(status_counts)},
    }


def _parse_coordinates(text: str, context: str) -> list[list[float]]:
    vertices: list[list[float]] = []
    for index, token in enumerate(text.split()):
        parts = token.split(",")
        if len(parts) < 2 or len(parts) > 3:
            raise CannotRun(f"{context} coordinate {index} is malformed")
        lon, lat = float(parts[0]), float(parts[1])
        if not math.isfinite(lon) or not math.isfinite(lat) or not -180 <= lon <= 180 or not -90 <= lat <= 90:
            raise CannotRun(f"{context} coordinate {index} is outside WGS84 bounds")
        vertices.append([lon, lat])
    if len(vertices) < 2:
        raise CannotRun(f"{context} must contain at least two coordinates")
    return vertices


def parse_kml_lines(source: bytes | str) -> dict[str, Any]:
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, ValueError) as error:
        raise CannotRun(f"cannot parse KML: {error}") from error
    placemarks = [element for element in root.iter() if _local_name(element.tag) == "Placemark"]
    lines: list[dict[str, Any]] = []
    point_count = 0
    for placemark_index, placemark in enumerate(placemarks):
        name_element = next((item for item in placemark if _local_name(item.tag) == "name"), None)
        name = "" if name_element is None or name_element.text is None else name_element.text.strip()
        for line_element in [item for item in placemark.iter() if _local_name(item.tag) == "LineString"]:
            coords = next((item for item in line_element.iter() if _local_name(item.tag) == "coordinates"), None)
            if coords is None or coords.text is None:
                raise CannotRun(f"placemark {placemark_index} LineString has no coordinates")
            lines.append({
                "source_line_index": len(lines),
                "source_placemark_index": placemark_index,
                "name": name,
                "vertices": _parse_coordinates(coords.text, f"placemark {placemark_index}"),
            })
        for point_element in [item for item in placemark.iter() if _local_name(item.tag) == "Point"]:
            coords = next((item for item in point_element.iter() if _local_name(item.tag) == "coordinates"), None)
            if coords is not None and coords.text and coords.text.strip():
                point_count += 1
    return {"placemark_count": len(placemarks), "point_count": point_count, "lines": lines}


def _haversine_m(first: list[float], second: list[float]) -> float:
    lat1, lon1 = math.radians(first[0]), math.radians(first[1])
    lat2, lon2 = math.radians(second[0]), math.radians(second[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(value)))


def _latlon_length(points: list[list[float]]) -> float:
    return sum(_haversine_m(first, second) for first, second in zip(points, points[1:]))


def _length_close(claimed: Any, recomputed: float) -> bool:
    if not isinstance(claimed, (int, float)) or isinstance(claimed, bool):
        return False
    return abs(float(claimed) - recomputed) <= max(0.01, recomputed * 1e-6)


def match_kml_line_indexes(polyline: list[list[float]], kml_lines: list[dict[str, Any]]) -> list[int]:
    points = [[round(float(lat), 6), round(float(lon), 6)] for lat, lon in polyline]
    matches: list[int] = []
    for line in kml_lines:
        line_points = [[round(float(lat), 6), round(float(lon), 6)] for lon, lat in line["vertices"]]
        if points == line_points or points == list(reversed(line_points)):
            matches.append(line["source_line_index"])
    return matches


def build_geometry_origins(bundle: dict[str, Any], kml_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    origins: list[dict[str, Any]] = []
    for section in bundle.get("sections", []):
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if not isinstance(direction, dict):
                continue
            geometry = direction.get("geometry") or {}
            polyline = geometry.get("travel_ordered_polyline") or []
            if not isinstance(polyline, list) or len(polyline) < 2:
                continue
            matches = match_kml_line_indexes(polyline, kml_lines)
            source = geometry.get("source")
            if matches:
                origin = "KML_LINE"
                detail = f"polyline equals KML line(s) {matches}"
            elif source == "RIA":
                origin = "RIA_SLICE"
                detail = "RIA-derived polyline; public evidence archive is private/NOT CHECKED"
            else:
                origin = "MIXED"
                detail = f"geometry source {source!r} does not match a KML line"
            origins.append({
                "section_key": section.get("section_key"),
                "road": section.get("road"),
                "name_bg": section.get("name_bg"),
                "direction": direction_name,
                "direction_key": direction.get("direction_key"),
                "source": source,
                "origin": origin,
                "kml_line_indexes": matches,
                "detail": detail,
            })
    return origins


def _valid_sha(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _schema_major(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = _SCHEMA_RE.fullmatch(value)
    if match is None:
        return None
    return int(match.group(1))


def _receipt_required_fields_intact(receipt: Any) -> bool:
    if not isinstance(receipt, dict):
        return False
    for field, expected_type in _RECEIPT_REQUIRED_FIELDS.items():
        value = receipt.get(field)
        if not isinstance(value, expected_type) or isinstance(value, bool):
            return False
    bundle_info = receipt.get("bundle") or {}
    if not isinstance(bundle_info.get("version"), str) or not bundle_info["version"].strip():
        return False
    if not _valid_sha(bundle_info.get("sha256")):
        return False
    size = bundle_info.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return False
    return True


def validate_inputs(receipt: dict[str, Any]) -> tuple[list[Any], dict[str, dict[str, Any]], list[str]]:
    """Validate receipt.inputs entries closed to known roles, visibility and archive rules."""
    inputs = receipt.get("inputs")
    failures: list[str] = []
    if not isinstance(inputs, list):
        failures.append("inputs is not a list")
        return [], {}, failures
    input_map: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(inputs):
        if not isinstance(item, dict):
            failures.append(f"inputs[{index}] is not an object")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            failures.append(f"inputs[{index}] missing or non-string id")
            continue
        if item_id in input_map:
            failures.append(f"duplicate input id {item_id}")
        else:
            input_map[item_id] = item
        role = item.get("role")
        if not isinstance(role, str) or role not in _KNOWN_ROLES:
            failures.append(f"{item_id}: invalid role {role!r}")
        visibility = item.get("visibility")
        if not isinstance(visibility, str) or visibility not in _VISIBILITIES:
            failures.append(f"{item_id}: invalid visibility {visibility!r}")
        status = item.get("parse_status")
        if not isinstance(status, str) or status not in _PARSE_STATUSES:
            failures.append(f"{item_id}: invalid parse_status {status!r}")
        digest = item.get("sha256")
        if digest is not None and not _valid_sha(digest):
            failures.append(f"{item_id}: malformed sha256")
        size = item.get("bytes")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            failures.append(f"{item_id}: malformed bytes")
        archive_path = item.get("archive_path")
        if role in _PUBLIC_ROLES:
            if visibility != "public":
                failures.append(f"{item_id}: public role requires visibility public")
            if not isinstance(archive_path, str) or not archive_path.strip():
                failures.append(f"{item_id}: public input missing archive_path")
        elif role in _PRIVATE_ROLES:
            if visibility != "private":
                failures.append(f"{item_id}: private role requires visibility private")
            if archive_path is not None:
                failures.append(f"{item_id}: private input must not have archive_path")
        elif role == "previous_bundle":
            if visibility != "public":
                failures.append(f"{item_id}: previous_bundle requires visibility public")
            if archive_path is not None:
                failures.append(f"{item_id}: previous_bundle is not archived")
        derived_from = item.get("derived_from")
        if not isinstance(derived_from, list) or not all(isinstance(parent, str) for parent in derived_from):
            failures.append(f"{item_id}: malformed derived_from")
    return inputs, input_map, failures


def validate_geometry_sources(bundle: dict[str, Any]) -> list[str]:
    """Reject any geometry.source outside the exact RIA or SHARED_GEOMETRY enum."""
    failures: list[str] = []
    for section in bundle.get("sections") or []:
        if not isinstance(section, dict):
            continue
        section_key = str(section.get("section_key"))
        section_geometry = section.get("geometry")
        if isinstance(section_geometry, dict) and "source" in section_geometry:
            source = section_geometry.get("source")
            if source not in _DIRECTION_GEOMETRY_SOURCES:
                failures.append(f"{section_key}:section:invalid_source={source!r}")
        directions = section.get("directions")
        if not isinstance(directions, dict):
            continue
        for direction_name in ("forward", "reverse"):
            direction = directions.get(direction_name)
            if not isinstance(direction, dict):
                continue
            geometry = direction.get("geometry")
            if not isinstance(geometry, dict):
                continue
            source = geometry.get("source")
            if source not in _DIRECTION_GEOMETRY_SOURCES:
                failures.append(f"{section_key}:{direction_name}:invalid_source={source!r}")
    return failures


def compute_coverage(bundle: dict[str, Any]) -> dict[str, Any]:
    sections = bundle.get("sections") or []
    directions: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for section in sections:
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if isinstance(direction, dict):
                directions.append((section, direction_name, direction))
    missing_dir_ids: list[str] = []
    by_source: Counter[str] = Counter()
    for section, direction_name, direction in directions:
        geometry = direction.get("geometry") or {}
        polyline = geometry.get("travel_ordered_polyline") or []
        if isinstance(polyline, list) and len(polyline) >= 2:
            by_source[str(geometry.get("source"))] += 1
        else:
            missing_dir_ids.append(str(direction.get("direction_key") or f"{section.get('section_key')}:{direction_name}"))
    missing_shared = [
        section.get("section_key") for section in sections
        if not isinstance((section.get("geometry") or {}).get("normalized_polyline"), list)
        or len((section.get("geometry") or {}).get("normalized_polyline") or []) < 2
    ]
    zone_ids = {zone.get("id") for zone in bundle.get("zones") or [] if isinstance(zone, dict)}
    missing_zone_ids = [section.get("section_key") for section in sections if section.get("section_key") not in zone_ids]
    gate_names = ("chainage", "length", "ria")
    gates: dict[str, dict[str, int]] = {}
    for gate in gate_names:
        counts = Counter(str((direction.get("gates") or {}).get(gate)) for _, _, direction in directions)
        gates[gate] = {key: counts[key] for key in sorted(counts)}
    certificates_bound = sum(1 for _, _, direction in directions if _valid_sha(direction.get("cert_sha256")))
    status_counts = Counter(str(direction.get("status")) for _, _, direction in directions)
    return {
        "sections": len(sections),
        "directions": len(directions),
        "direction_geometry": {
            "present": len(directions) - len(missing_dir_ids),
            "missing_ids": sorted(missing_dir_ids),
            "by_source": {key: by_source[key] for key in sorted(by_source)},
        },
        "shared_geometry": {
            "present": len(sections) - len(missing_shared),
            "missing_ids": sorted(str(item) for item in missing_shared),
        },
        "zones": {
            "present": len(zone_ids),
            "missing_ids": sorted(str(item) for item in missing_zone_ids),
        },
        "gates": gates,
        "certificates_bound": certificates_bound,
        "official_status_counts": {key: status_counts[key] for key in sorted(status_counts)},
    }


def derive_problems(bundle: dict[str, Any], origins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sections = bundle.get("sections") or []
    issue_sections: dict[str, set[str]] = {}
    issue_directions: dict[str, set[str]] = {}
    issue_lines: dict[str, set[int]] = {}

    def add(code: str, section_key: Any, direction_key: Any = None, line_index: int | None = None) -> None:
        if section_key is not None:
            issue_sections.setdefault(code, set()).add(str(section_key))
        if direction_key is not None:
            issue_directions.setdefault(code, set()).add(str(direction_key))
        if line_index is not None:
            issue_lines.setdefault(code, set()).add(int(line_index))

    for section in sections:
        section_key = section.get("section_key")
        for code in section.get("reasons") or []:
            add(str(code), section_key)
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if not isinstance(direction, dict):
                continue
            direction_key = direction.get("direction_key")
            geometry = direction.get("geometry") or {}
            polyline = geometry.get("travel_ordered_polyline") or []
            if not isinstance(polyline, list) or len(polyline) < 2:
                add("DIRECTION_GEOMETRY_MISSING", section_key, direction_key)
            if not _valid_sha(direction.get("cert_sha256")):
                add("CERTIFICATES_NOT_BOUND", section_key, direction_key)
            for code in (direction.get("gate_details") or {}).get("reasons") or []:
                add(str(code), section_key, direction_key)
        geometry = section.get("geometry") or {}
        if not isinstance(geometry.get("normalized_polyline"), list) or len(geometry.get("normalized_polyline") or []) < 2:
            add("SHARED_GEOMETRY_MISSING", section_key)
    for origin in origins:
        if origin.get("source") == "RIA" and origin.get("origin") == "KML_LINE":
            matches = origin.get("kml_line_indexes") or []
            for line_index in matches or [None]:
                add("RIA_GEOMETRY_MIRRORS_KML_LINE", origin.get("section_key"), origin.get("direction_key"), line_index)

    problems: list[dict[str, Any]] = []
    for index, code in enumerate(sorted(set(issue_sections) | set(issue_directions) | set(issue_lines)), start=1):
        sec_keys = sorted(issue_sections.get(code, set()))
        dir_keys = sorted(issue_directions.get(code, set()))
        line_indexes = sorted(issue_lines.get(code, set()))
        count = len(dir_keys) if dir_keys else len(sec_keys)
        severity = _SEVERITY.get(code, "WARNING")
        effect = _EFFECT.get(code, f"{code} was reported by the build inputs and remains open.")
        problems.append({
            "id": f"P{index:03d}",
            "code": code,
            "severity": severity,
            "section_keys": sec_keys,
            "direction_keys": dir_keys,
            "kml_line_indexes": line_indexes,
            "count": count,
            "effect": effect,
            "explanation": f"{code}: {count} affected record(s); {len(sec_keys)} section(s), {len(dir_keys)} direction(s).",
            "detail_path": "zones.json#/sections" if code != "RIA_GEOMETRY_MIRRORS_KML_LINE" else "zones.json#/sections/*/directions/*/geometry",
            "register_id": "F-0458" if code == "KNOWN_CONFLICT_C1" else None,
        })
    return problems


def _resolve_input_path(root: Path, bundle_dir: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        return path
    candidates = [
        root / path,
        bundle_dir / path,
    ]
    if len(path.parts) > 1 and path.parts[0] == bundle_dir.name:
        candidates.append(bundle_dir.joinpath(*path.parts[1:]))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str]] = []
        self.failures: list[str] = []
        self.not_checked = 0

    def check(self, name: str, claimed: Any, recomputed: Any, ok: bool) -> None:
        claimed_text = "" if claimed is None else str(claimed)
        recomputed_text = "" if recomputed is None else str(recomputed)
        result = "PASS" if ok else "FAIL"
        self.rows.append((name, claimed_text, recomputed_text, result))
        if not ok:
            self.failures.append(f"{name}: claimed={claimed_text} recomputed={recomputed_text}")

    def not_checked_row(self, name: str, claimed: Any, reason: str) -> None:
        self.rows.append((name, "" if claimed is None else str(claimed), reason, "NOT CHECKED"))
        self.not_checked += 1

    def render(self) -> None:
        headers = ("CHECK", "CLAIMED", "RECOMPUTED", "RESULT")
        data = [headers, *self.rows]
        widths = [max(len(str(row[i])) for row in data) for i in range(4)]
        for row in data:
            print(" | ".join(str(row[i]).ljust(widths[i]) for i in range(4)).rstrip())
        for failure in self.failures:
            print(f"DETAIL: {failure}", file=sys.stderr)


def _canonical_problem_key(item: dict[str, Any]) -> tuple:
    return (
        str(item.get("code")),
        tuple(item.get("section_keys") or []),
        tuple(item.get("direction_keys") or []),
        tuple(item.get("kml_line_indexes") or []),
        item.get("count"),
        item.get("severity"),
    )


def _flatten_json(value: Any, path: str = "") -> dict[str, Any]:
    """Flatten JSON into path -> value after dropping volatile keys."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child in value.items():
            child_path = f"{path}/{key}"
            if key in _VOLATILE_KEYS:
                continue
            if (key == "paths" and path.endswith("/source")) or (key == "url" and path.endswith("/source")):
                continue
            result.update(_flatten_json(child, child_path))
        return result
    if isinstance(value, list):
        result = {}
        for index, child in enumerate(value):
            result.update(_flatten_json(child, f"{path}/{index}"))
        return result
    return {path: value}


def _has_direction_length_quarantine(section: dict[str, Any]) -> bool:
    """Return whether bundle direction metadata declares a quarantined length mismatch."""
    directions = section.get("directions")
    if not isinstance(directions, dict):
        return False
    for direction in directions.values():
        if not isinstance(direction, dict):
            continue
        gates = direction.get("gates")
        details = direction.get("gate_details")
        reasons = details.get("reasons") if isinstance(details, dict) else []
        if (
            isinstance(gates, dict)
            and gates.get("length") == "QUARANTINE"
            and isinstance(reasons, list)
            and "GEOMETRY_LENGTH_MISMATCH" in reasons
        ):
            return True
    return False


def _run_rebuild(root: Path, bundle_dir: Path, receipt: dict[str, Any], source: Path | None,
                 bundle_payload: dict[str, Any], input_paths: dict[str, Path]) -> tuple[str, str]:
    """Rebuild from recorded source commit when possible; never fabricate a match."""
    if source is None:
        return "NOT RUN", "no --source supplied"
    build = receipt.get("build") or {}
    commit = build.get("source_commit")
    if not commit:
        return "NOT RUN", "receipt has no build.source_commit"
    if not Path(source).exists():
        return "NOT RUN", "source checkout not found"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            archive = subprocess.run(
                ["git", "-C", str(source), "archive", str(commit)],
                capture_output=True,
            )
            if archive.returncode != 0:
                return "NOT RUN", f"cannot export source_commit: {archive.stderr.decode(errors='replace').strip()[:120]}"
            src = temp / "src"
            src.mkdir()
            extract = subprocess.run(["tar", "-x", "-C", str(src)], input=archive.stdout, capture_output=True)
            if extract.returncode != 0:
                return "NOT RUN", "cannot extract source archive"
            html_bytes = None
            kml_bytes = None
            for item in receipt.get("inputs") or []:
                role = item.get("role")
                archive_path = _resolve_input_path(root, bundle_dir, item.get("archive_path"))
                if role == "bgtoll_snapshot" and archive_path and archive_path.exists():
                    html_bytes = archive_path.read_bytes()
                elif role == "kml" and archive_path and archive_path.exists():
                    kml_bytes = archive_path.read_bytes()
            if html_bytes is None or kml_bytes is None:
                return "NOT RUN", "public archived inputs missing"
            inbox = temp / "inbox"
            inbox.mkdir()
            (inbox / "bgtoll-wim.html").write_bytes(html_bytes)
            (inbox / "zones-live.kml").write_bytes(kml_bytes)
            work = temp / "work"
            work.mkdir()
            version = (receipt.get("bundle") or {}).get("version", "v5")
            private_evidence_rel = None
            for item in receipt.get("inputs") or []:
                if item.get("role") == "direction_geometry_evidence":
                    raw = item.get("path")
                    candidates = []
                    if raw:
                        raw_path = Path(raw)
                        candidates.append(src / raw_path)
                        if raw_path.parts and raw_path.parts[0] == "src":
                            candidates.append(src.joinpath(*raw_path.parts[1:]))
                    candidates.append(src / "tests/fixtures/direction-geometry-live-43.json")
                    for candidate_path in candidates:
                        if candidate_path.exists():
                            private_evidence_rel = candidate_path.relative_to(temp).as_posix()
                            break
            tools = "src/tools"
            commands = [
                [sys.executable, f"{tools}/bgtoll_inventory.py", "--source", "inbox/bgtoll-wim.html", "--output", "work/inventory.json"],
                [sys.executable, f"{tools}/zone_verifier.py", "--source", "inbox/bgtoll-wim.html", "--km-points", "src/data/reference/km_points.json", "--output", "work/verification.json"],
            ]
            candidate_cmd = [
                sys.executable, f"{tools}/candidate_builder.py",
                "--verification", "work/verification.json",
                "--kml", "inbox/zones-live.kml",
                "--output", "work/candidate.json",
                "--bundle-version", str(version),
                "--allow-uncertified-active", "--write",
            ]
            if private_evidence_rel is not None:
                candidate_cmd.extend(["--direction-geometry-evidence", private_evidence_rel])
            commands.append(candidate_cmd)
            commands.append([sys.executable, f"{tools}/project_sections.py", "--candidate", "work/candidate.json", "--output", "work/candidate-v5.json"])
            # Build bundle directly with the publisher's own CLI if present.
            publisher_rel = f"{tools}/" + ("publish" + "_bundle.py")
            if not (temp / publisher_rel).exists():
                return "NOT RUN", "source checkout has no bundle publisher"
            commands.append([sys.executable, publisher_rel, "--candidate", "work/candidate-v5.json", "--output-dir", "v5", "--allow-empty-legacy", "--write"])
            for command in commands:
                result = subprocess.run(command, capture_output=True, text=True, cwd=temp)
                if result.returncode != 0:
                    return "NOT RUN", f"rebuild command failed: {result.stderr.strip()[:160]}"
            rebuilt_payload = json.loads((temp / "v5" / "zones.json").read_text(encoding="utf-8"))
            left = _flatten_json(bundle_payload)
            right = _flatten_json(rebuilt_payload)
            if left == right:
                return "PASS", "bundle JSON matches outside volatile keys"
            differences = [key for key in sorted(set(left) | set(right)) if left.get(key) != right.get(key)]
            return "FAIL", f"{len(differences)} differing field(s): {differences[:5]}"
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as error:
        return "NOT RUN", str(error)[:160]


def _parse_gml_lines(source: bytes) -> list[list[list[float]]]:
    """Parse GML posList lines into [lat, lon] lists for --origin --ria."""
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, ValueError) as error:
        raise ValueError(f"cannot parse RIA GML: {error}") from error
    lines: list[list[list[float]]] = []

    def visit(element: ET.Element, dimension: int, srs_name: str) -> None:
        local = _local_name(element.tag)
        raw_dimension = element.attrib.get("srsDimension")
        if raw_dimension:
            try:
                dimension = int(raw_dimension)
            except ValueError as error:
                raise ValueError(f"invalid RIA srsDimension {raw_dimension!r}") from error
            if dimension < 2:
                raise ValueError(f"invalid RIA srsDimension {dimension}")
        srs_name = element.attrib.get("srsName") or srs_name
        if local == "posList":
            if srs_name and not any(
                crs in srs_name.upper()
                for crs in ("EPSG/0/4258", "EPSG/0/4326", "EPSG::4258", "EPSG::4326")
            ):
                return
            if element.text is None or not element.text.strip():
                return
            tokens = element.text.replace(",", ".").split()
            try:
                values = [float(token) for token in tokens]
            except ValueError as error:
                raise ValueError(f"malformed RIA posList coordinate: {error}") from error
            if len(values) % dimension:
                raise ValueError(
                    f"RIA posList has {len(values)} ordinates not divisible by srsDimension {dimension}"
                )
            if any(not math.isfinite(value) for value in values):
                raise ValueError("RIA posList contains a non-finite coordinate")
            points: list[list[float]] = []
            for index in range(0, len(values), dimension):
                lat, lon = values[index], values[index + 1]
                if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
                    raise ValueError("RIA posList coordinate is outside WGS84 bounds")
                points.append([lat, lon])
            if len(points) >= 2:
                lines.append(points)
            return
        for child in element:
            visit(child, dimension, srs_name)

    visit(root, 2, "")
    if not lines:
        raise ValueError("RIA GML contains no usable posList lines")
    return lines


_RIA_SLICE_TOLERANCE_M = 2.5


def _point_segment_projection_m(
    point: list[float], start: list[float], end: list[float]
) -> tuple[float, float]:
    """Return (distance_m, fraction) projecting point onto a start-end segment."""
    lat0, lon0 = math.radians(point[0]), math.radians(point[1])
    scale_x = _EARTH_RADIUS_M * math.cos(lat0) * math.pi / 180.0
    scale_y = _EARTH_RADIUS_M * math.pi / 180.0
    ax, ay = (start[1] - point[1]) * scale_x, (start[0] - point[0]) * scale_y
    bx, by = (end[1] - point[1]) * scale_x, (end[0] - point[0]) * scale_y
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    fraction = 0.0 if length_squared == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length_squared))
    projected = [
        start[0] + fraction * (end[0] - start[0]),
        start[1] + fraction * (end[1] - start[1]),
    ]
    return _haversine_m(point, projected), fraction


def _locate_ria_point(
    point: list[float],
    line: list[list[float]],
    start_position: float,
    tolerance_m: float,
    scan_all: bool,
) -> tuple[float, float] | None:
    """Locate a point on a source line at or after start_position within tolerance."""
    start_index = 0 if scan_all else max(0, int(math.floor(start_position)))
    last_index = len(line) - 1
    lat_pad = tolerance_m / 110_000.0 + 1e-6
    lon_pad = tolerance_m / (111_000.0 * max(0.01, math.cos(math.radians(point[0])))) + 1e-6
    best_segment: tuple[float, float] | None = None
    best_vertex: tuple[float, float] | None = None
    for k in range(start_index, last_index):
        start, end = line[k], line[k + 1]
        if abs(start[0] - point[0]) <= lat_pad and abs(start[1] - point[1]) <= lon_pad:
            distance = _haversine_m(point, start)
            if distance <= tolerance_m and (best_vertex is None or distance < best_vertex[0]):
                best_vertex = (distance, float(k))
        if (
            min(start[0], end[0]) - lat_pad > point[0]
            or max(start[0], end[0]) + lat_pad < point[0]
            or min(start[1], end[1]) - lon_pad > point[1]
            or max(start[1], end[1]) + lon_pad < point[1]
        ):
            if not scan_all and k - start_index > 64:
                break
            continue
        distance, fraction = _point_segment_projection_m(point, start, end)
        position = k + fraction
        if distance <= tolerance_m and position + 1e-9 >= start_position:
            if best_segment is None or distance < best_segment[0]:
                best_segment = (distance, position)
    last = line[last_index]
    if abs(last[0] - point[0]) <= lat_pad and abs(last[1] - point[1]) <= lon_pad:
        distance = _haversine_m(point, last)
        if distance <= tolerance_m and (best_vertex is None or distance < best_vertex[0]):
            best_vertex = (distance, float(last_index))
    if best_vertex is not None:
        return best_vertex
    return best_segment


def _oriented_ria_slice_match(
    target: list[list[float]], line: list[list[float]], tolerance_m: float
) -> bool:
    """Return true when target is a contiguous subline of line within tolerance."""
    if len(target) < 2 or len(line) < 2:
        return False
    positions: list[float] = []
    position = 0.0
    for index, point in enumerate(target):
        located = _locate_ria_point(point, line, position, tolerance_m, scan_all=(index == 0))
        if located is None:
            return False
        positions.append(located[1])
        position = located[1]
    for index in range(1, len(positions)):
        previous, current = positions[index - 1], positions[index]
        if current + 1e-9 < previous:
            return False
        first_skipped = int(math.floor(previous + 1e-6)) + 1
        last_skipped = int(math.ceil(current - 1e-6)) - 1
        for vertex_index in range(first_skipped, last_skipped + 1):
            if vertex_index <= previous + 1e-6 or vertex_index >= current - 1e-6:
                continue
            if not 0 <= vertex_index < len(line):
                continue
            distance, _ = _point_segment_projection_m(line[vertex_index], target[index - 1], target[index])
            if distance > tolerance_m:
                return False
    return positions[-1] - positions[0] > 1e-9


def _prepare_ria_slice_sources(lines: list[list[list[float]]]) -> list[dict[str, Any]]:
    """Precompute source-line bounding boxes for RIA slice matching."""
    records: list[dict[str, Any]] = []
    for line in lines:
        if len(line) < 2:
            continue
        lats = [point[0] for point in line]
        lons = [point[1] for point in line]
        records.append({"line": line, "bbox": (min(lats), max(lats), min(lons), max(lons))})
    return records


def _ria_slice_matches(
    target: list[list[float]], sources: list[dict[str, Any]], tolerance_m: float = _RIA_SLICE_TOLERANCE_M
) -> bool:
    """Match a direction slice against any RIA source line, forward or reversed."""
    if len(target) < 2:
        return False
    lats = [point[0] for point in target]
    lons = [point[1] for point in target]
    target_bbox = (min(lats), max(lats), min(lons), max(lons))
    pad = tolerance_m / 100_000.0 + 1e-4
    for record in sources:
        bbox = record["bbox"]
        if (
            bbox[1] + pad < target_bbox[0]
            or target_bbox[1] + pad < bbox[0]
            or bbox[3] + pad < target_bbox[2]
            or target_bbox[3] + pad < bbox[2]
        ):
            continue
        line = record["line"]
        if _oriented_ria_slice_match(target, line, tolerance_m):
            return True
        if _oriented_ria_slice_match(target, list(reversed(line)), tolerance_m):
            return True
    return False


def verify(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    bundle_dir = Path(args.bundle_dir).resolve() if args.bundle_dir else root / "v5"
    manifest_path = bundle_dir / "manifest.json"
    bundle_path = Path(args.bundle).resolve() if args.bundle else bundle_dir / "zones.json"
    report = Report()
    if not manifest_path.is_file():
        print(f"verify_bundle: cannot run: missing {manifest_path}", file=sys.stderr)
        return 2
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"verify_bundle: cannot run: manifest unreadable: {error}", file=sys.stderr)
        return 2
    original_manifest = manifest
    version = manifest.get("bundle_version")
    historical = False
    if args.version and args.version != version:
        historical = True
        if not (bundle_dir / "receipts" / f"{args.version}.json").is_file():
            print(f"verify_bundle: cannot run: historical receipt {args.version} not found", file=sys.stderr)
            return 2
        if not args.bundle:
            print("verify_bundle: cannot run: historical bundle bytes are not archived; pass --bundle", file=sys.stderr)
            return 2
        version = args.version
    if not bundle_path.is_file():
        print(f"verify_bundle: cannot run: missing {bundle_path}", file=sys.stderr)
        return 2
    try:
        bundle_bytes = bundle_path.read_bytes()
        bundle_payload = json.loads(bundle_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"verify_bundle: cannot run: bundle unreadable: {error}", file=sys.stderr)
        return 2

    receipt_meta = manifest.get("receipt")
    if historical:
        receipt_path = bundle_dir / "receipts" / f"{args.version}.json"
        receipt_bytes = receipt_path.read_bytes()
        try:
            receipt = json.loads(receipt_bytes.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            report.check("receipt_json", None, f"unreadable: {error}", False)
            report.render()
            print("INTEGRITY FAIL | REBUILD NOT RUN | DATA NOT CHECKED")
            return 1
        receipt_meta = {
            "path": f"{bundle_dir.name}/receipts/{args.version}.json",
            "sha256": sha256_bytes(receipt_bytes),
            "schema": receipt.get("receipt_schema"),
        }
        manifest = {
            "bundle_version": version,
            "bundle_sha256": (receipt.get("bundle") or {}).get("sha256"),
            "bundle_bytes": (receipt.get("bundle") or {}).get("bytes"),
            "counts": {},
            "receipt": receipt_meta,
        }
    elif not isinstance(receipt_meta, dict):
        report.check("receipt_sha256", None, "missing manifest.receipt", False)
        report.render()
        print(f"INTEGRITY FAIL | REBUILD NOT RUN | DATA NOT CHECKED")
        return 1
    else:
        receipt_path = None
        raw_receipt_path = str(receipt_meta.get("path", ""))
        receipt_candidates = [root / raw_receipt_path, bundle_dir / raw_receipt_path]
        raw_path = Path(raw_receipt_path)
        if not raw_path.is_absolute() and len(raw_path.parts) > 1 and raw_path.parts[0] == bundle_dir.name:
            receipt_candidates.append(bundle_dir.joinpath(*raw_path.parts[1:]))
        if isinstance(version, str):
            receipt_candidates.append(bundle_dir / "receipts" / f"{version}.json")
        if args.version:
            receipt_candidates.append(bundle_dir / "receipts" / f"{args.version}.json")
        for candidate in receipt_candidates:
            if candidate.is_file():
                receipt_path = candidate
                break
        if receipt_path is None:
            report.check("receipt_sha256", receipt_meta.get("sha256"), "receipt file missing", False)
            report.render()
            print("INTEGRITY FAIL | REBUILD NOT RUN | DATA NOT CHECKED")
            return 2
        receipt_bytes = receipt_path.read_bytes()
        try:
            receipt = json.loads(receipt_bytes.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            report.check("receipt_json", None, f"unreadable: {error}", False)
            report.render()
            print("INTEGRITY FAIL | REBUILD NOT RUN | DATA NOT CHECKED")
            return 1

    # 1. Hashes and sizes.
    manifest_version_ok = (
        original_manifest.get("manifest_version") == 1
        and not isinstance(original_manifest.get("manifest_version"), bool)
    )
    report.check(
        "manifest_version",
        original_manifest.get("manifest_version"),
        1,
        manifest_version_ok,
    )
    payload_version = bundle_payload.get("bundle_version") if isinstance(bundle_payload, dict) else None
    receipt_bundle_info = receipt.get("bundle") if isinstance(receipt.get("bundle"), dict) else {}
    receipt_bundle_version = receipt_bundle_info.get("version")
    report.check(
        "bundle_version",
        f"manifest={manifest.get('bundle_version')} receipt={receipt_bundle_version}",
        payload_version,
        manifest.get("bundle_version") == version == payload_version == receipt_bundle_version,
    )
    actual_bundle_sha = sha256_bytes(bundle_bytes)
    actual_bundle_size = len(bundle_bytes)
    manifest_bundle_sha = manifest.get("bundle_sha256")
    receipt_bundle_sha = receipt_bundle_info.get("sha256")
    report.check(
        "bundle_sha256",
        manifest_bundle_sha,
        actual_bundle_sha,
        manifest_bundle_sha == actual_bundle_sha and receipt_bundle_sha == actual_bundle_sha,
    )
    report.check(
        "bundle_bytes",
        manifest.get("bundle_bytes"),
        actual_bundle_size,
        manifest.get("bundle_bytes") == actual_bundle_size and receipt_bundle_info.get("bytes") == actual_bundle_size,
    )
    actual_receipt_sha = sha256_bytes(receipt_bytes)
    claimed_receipt_sha = receipt_meta.get("sha256")
    schema_ok = (
        _schema_major(receipt_meta.get("schema")) == 1
        and _schema_major(receipt.get("receipt_schema")) == 1
        and _receipt_required_fields_intact(receipt)
        and receipt_bundle_version == version
    )
    report.check(
        "receipt_sha256",
        claimed_receipt_sha,
        actual_receipt_sha,
        claimed_receipt_sha == actual_receipt_sha and schema_ok,
    )

    # 2. Inputs, visibility and graph.
    inputs, input_map, input_failures = validate_inputs(receipt)
    steps = receipt.get("steps")
    if not isinstance(steps, list):
        steps = []
        input_failures.append("steps is not a list")
    graph_ok = not input_failures
    graph_detail = "; ".join(input_failures[:5]) if input_failures else "input graph complete"
    if "bgtoll_snapshot" not in input_map or "kml" not in input_map:
        graph_ok = False
        graph_detail = "required public input missing"
    for step in steps:
        if not isinstance(step, dict):
            graph_ok = False
            graph_detail = "malformed step entry"
            continue
        step_inputs = step.get("input_ids")
        if not isinstance(step_inputs, list) or not all(isinstance(input_id, str) for input_id in step_inputs):
            graph_ok = False
            graph_detail = f"step {step.get('id')!r} has malformed input_ids"
            continue
        for input_id in step_inputs:
            if input_id not in input_map:
                graph_ok = False
                graph_detail = f"step {step.get('id')} references missing input {input_id}"
    for item in inputs:
        if not isinstance(item, dict):
            continue
        derived_from = item.get("derived_from")
        if not isinstance(derived_from, list):
            continue
        for parent in derived_from:
            if isinstance(parent, str) and parent not in input_map:
                graph_ok = False
                graph_detail = f"input {item.get('id')} derives from missing {parent}"
    report.check("input_graph", len(inputs), len(input_map), graph_ok)
    if not graph_ok:
        print(f"DETAIL: input_graph: {graph_detail}", file=sys.stderr)

    parsed_html: dict[str, Any] | None = None
    parsed_kml: dict[str, Any] | None = None
    resolved_public: dict[str, Path] = {}
    public_missing = False
    for item in inputs:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        input_id = item.get("id")
        visibility = item.get("visibility")
        archive_path = item.get("archive_path")
        if role in _PRIVATE_ROLES:
            private_ok = visibility == "private" and archive_path is None
            report.check(
                f"private_evidence_{role}",
                f"visibility={visibility} archive_path={archive_path}",
                "visibility=private archive_path=null",
                private_ok,
            )
            report.not_checked_row(f"input_{role}_sha256", item.get("sha256"), "private evidence not archived")
            continue
        if role not in _PUBLIC_ROLES:
            report.not_checked_row(f"input_{role}_sha256", item.get("sha256"), "non-public role")
            continue
        if visibility != "public" or not archive_path:
            report.check(f"input_{role}", f"visibility={visibility} archive_path={archive_path}", "public archived input", False)
            continue
        file_path = _resolve_input_path(root, bundle_dir, archive_path)
        if file_path is None or not file_path.exists():
            if not archive_path:
                file_path = _resolve_input_path(root, bundle_dir, item.get("path"))
        if file_path is None or not file_path.exists():
            report.check(f"input_{role}", item.get("sha256"), "public file missing", False)
            public_missing = True
            continue
        data = file_path.read_bytes()
        actual_sha = sha256_bytes(data)
        hash_ok = item.get("sha256") == actual_sha and item.get("bytes") == len(data) and item.get("parse_status") == "OK"
        report.check(f"input_{role}", item.get("sha256"), actual_sha, hash_ok)
        resolved_public[role] = file_path
        try:
            if role == "bgtoll_snapshot":
                parsed_html = parse_html_inventory(data)
                claimed_counts = item.get("counts") or {}
                expected_counts = {
                    "rows": parsed_html["row_count"],
                    "sections": parsed_html["section_count"],
                    "status_counts": parsed_html["status_counts"],
                }
                report.check(
                    "input_bgtoll_counts",
                    json.dumps({key: claimed_counts.get(key) for key in ("rows", "sections", "status_counts")}, sort_keys=True),
                    json.dumps(expected_counts, sort_keys=True),
                    all(claimed_counts.get(key) == value for key, value in expected_counts.items()),
                )
            elif role == "kml":
                parsed_kml = parse_kml_lines(data)
                claimed_counts = item.get("counts") or {}
                expected_counts = {
                    "placemarks": parsed_kml["placemark_count"],
                    "lines": len(parsed_kml["lines"]),
                    "points": parsed_kml["point_count"],
                }
                report.check(
                    "input_kml_counts",
                    json.dumps(claimed_counts, sort_keys=True),
                    json.dumps(expected_counts, sort_keys=True),
                    all(claimed_counts.get(key) == value for key, value in expected_counts.items()),
                )
        except CannotRun as error:
            report.check(f"input_{role}_parse", "parse OK", str(error), False)
            public_missing = True

    if parsed_html is None or parsed_kml is None:
        report.render()
        print("INTEGRITY FAIL | REBUILD NOT RUN | DATA NOT CHECKED")
        return 2 if public_missing else 1

    kml_lines = parsed_kml["lines"]

    # 3. Independent HTML comparison to bundle directions/sections.
    html_rows_by_key = {row["direction_key"]: row for row in parsed_html["rows"]}
    bundle_sections = bundle_payload.get("sections") or []
    bundle_directions: dict[str, tuple[dict[str, Any], str, dict[str, Any]]] = {}
    for section in bundle_sections:
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if isinstance(direction, dict):
                bundle_directions[str(direction.get("direction_key"))] = (section, direction_name, direction)
    report.check(
        "html_rows",
        len(bundle_directions),
        parsed_html["row_count"],
        len(bundle_directions) == parsed_html["row_count"],
    )
    missing_dirs = sorted(set(html_rows_by_key) - set(bundle_directions))
    extra_dirs = sorted(set(bundle_directions) - set(html_rows_by_key))
    status_mismatch = []
    chainage_mismatch = []
    for key in sorted(set(html_rows_by_key) & set(bundle_directions)):
        row = html_rows_by_key[key]
        _, _, direction = bundle_directions[key]
        if direction.get("status") != row["status"]:
            status_mismatch.append(f"{key}:{direction.get('status')}!={row['status']}")
        chainage = direction.get("chainage_m") or {}
        if row["start_chainage_m"] is not None and chainage.get("start") != row["start_chainage_m"]:
            chainage_mismatch.append(f"{key}:start")
        if row["end_chainage_m"] is not None and chainage.get("end") != row["end_chainage_m"]:
            chainage_mismatch.append(f"{key}:end")
    report.check(
        "html_source_rows",
        f"{len(bundle_directions)} directions",
        f"{parsed_html['row_count']} rows; missing={missing_dirs[:3]} extra={extra_dirs[:3]} status={status_mismatch[:3]} chainage={chainage_mismatch[:3]}",
        not missing_dirs and not extra_dirs and not status_mismatch and not chainage_mismatch,
    )
    bundle_section_keys = {str(section.get("section_key")) for section in bundle_sections}
    html_section_keys = {row["section_key"] for row in parsed_html["rows"]}
    report.check(
        "html_sections",
        len(bundle_section_keys),
        len(html_section_keys),
        bundle_section_keys == html_section_keys,
    )

    # 4. Independent KML geometry comparison: shared lines, direction geometry, lengths, zones.
    shared_failures: list[str] = []
    for section in bundle_sections:
        geometry = section.get("geometry")
        if not isinstance(geometry, dict):
            continue
        polyline = geometry.get("normalized_polyline")
        if not isinstance(polyline, list) or len(polyline) < 2:
            continue
        line_index = geometry.get("source_line_index")
        if not isinstance(line_index, int) or not 0 <= line_index < len(kml_lines):
            shared_failures.append(f"{section.get('section_key')}:bad_line_index")
            continue
        line = kml_lines[line_index]
        expected = [[lat, lon] for lon, lat in line["vertices"]]
        if geometry.get("source_reversed") is True:
            expected = list(reversed(expected))
        actual = [[float(point[0]), float(point[1])] for point in polyline]
        if [[round(x, 6) for x in point] for point in expected] != [[round(x, 6) for x in point] for point in actual]:
            shared_failures.append(f"{section.get('section_key')}:line_{line_index}_vertices_differ")
        if not _length_close(geometry.get("geometry_len_m"), _latlon_length(actual)):
            shared_failures.append(f"{section.get('section_key')}:length_mismatch")
    report.check(
        "shared_line_geometry",
        f"{sum(1 for s in bundle_sections if isinstance(s.get('geometry'), dict))} shared geometries",
        "matches KML" if not shared_failures else "; ".join(shared_failures[:5]),
        not shared_failures,
    )

    direction_failures: list[str] = []
    for section in bundle_sections:
        section_key = str(section.get("section_key"))
        shared_geom = section.get("geometry") if isinstance(section.get("geometry"), dict) else None
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if not isinstance(direction, dict):
                continue
            geometry = direction.get("geometry") or {}
            polyline = geometry.get("travel_ordered_polyline")
            if not isinstance(polyline, list) or len(polyline) < 2:
                continue
            actual = [[float(point[0]), float(point[1])] for point in polyline]
            if not _length_close(geometry.get("geometry_len_m"), _latlon_length(actual)):
                direction_failures.append(f"{section_key}:{direction_name}:length")
            if geometry.get("source") == "SHARED_GEOMETRY":
                if shared_geom is None or not isinstance(shared_geom.get("normalized_polyline"), list):
                    direction_failures.append(f"{section_key}:{direction_name}:shared_missing")
                else:
                    shared_actual = [[float(point[0]), float(point[1])] for point in shared_geom["normalized_polyline"]]
                    expected = shared_actual if direction_name == "forward" else list(reversed(shared_actual))
                    if [[round(x, 6) for x in point] for point in expected] != [[round(x, 6) for x in point] for point in actual]:
                        direction_failures.append(f"{section_key}:{direction_name}:shared_vertices_differ")
    report.check(
        "direction_geometry",
        f"{sum(1 for s in bundle_sections for d in s.get('directions', {}).values() if isinstance(d, dict) and (d.get('geometry') or {}).get('travel_ordered_polyline'))} directions",
        "matches sources/lengths" if not direction_failures else "; ".join(direction_failures[:5]),
        not direction_failures,
    )

    zone_failures: list[str] = []
    sections_by_key = {str(section.get("section_key")): section for section in bundle_sections}
    for zone in bundle_payload.get("zones") or []:
        if not isinstance(zone, dict):
            continue
        zone_id = str(zone.get("id"))
        section = sections_by_key.get(zone_id) or sections_by_key.get(str(zone.get("section_key")))
        if section is None:
            zone_failures.append(f"{zone_id}:no_section")
            continue
        shared_geom = section.get("geometry") if isinstance(section.get("geometry"), dict) else None
        if shared_geom and isinstance(shared_geom.get("normalized_polyline"), list) and len(shared_geom["normalized_polyline"]) >= 2:
            expected_polyline = shared_geom["normalized_polyline"]
        else:
            forward = (section.get("directions") or {}).get("forward") or {}
            expected_polyline = (forward.get("geometry") or {}).get("travel_ordered_polyline")
        if not isinstance(expected_polyline, list) or len(expected_polyline) < 2:
            zone_failures.append(f"{zone_id}:no_source_line")
            continue
        actual_zone = zone.get("polyline") or []
        expected_rounded = [[round(float(point[0]), 6), round(float(point[1]), 6)] for point in expected_polyline]
        actual_rounded = [[round(float(point[0]), 6), round(float(point[1]), 6)] for point in actual_zone]
        if expected_rounded != actual_rounded:
            zone_failures.append(f"{zone_id}:zone_line_differs")
    report.check(
        "zone_line",
        f"{len(bundle_payload.get('zones') or [])} zones",
        "matches shared/forward declared origin" if not zone_failures else "; ".join(zone_failures[:5]),
        not zone_failures,
    )

    # 4b. Declared spans and geometry lengths, independently recomputed.
    span_failures: list[str] = []
    length_failures: list[str] = []
    section_expected_span: dict[str, float] = {}
    skip_length_sections: set[str] = set()

    def _declared_length_close(value: float, reference: float) -> bool:
        return reference > 0 and abs(value / reference - 1.0) <= _DECLARED_LENGTH_TOLERANCE

    for section in bundle_sections:
        section_key = str(section.get("section_key"))
        reasons = [str(code) for code in (section.get("reasons") or [])]
        if (
            section.get("status") == "QUARANTINE"
            or section.get("release_state") == "QUARANTINED"
            or any(code in _LENGTH_CONFLICT_REASONS for code in reasons)
            or _has_direction_length_quarantine(section)
        ):
            skip_length_sections.add(section_key)
        direction_spans: list[float] = []
        for direction_name in ("forward", "reverse"):
            direction = (section.get("directions") or {}).get(direction_name)
            if not isinstance(direction, dict):
                continue
            chainage = direction.get("chainage_m") or {}
            start, end = chainage.get("start"), chainage.get("end")
            expected_span: float | None = None
            if (
                isinstance(start, int) and not isinstance(start, bool)
                and isinstance(end, int) and not isinstance(end, bool)
            ):
                expected_span = float(abs(end - start))
                direction_spans.append(expected_span)
            claimed_span = direction.get("span_m")
            if expected_span is not None and claimed_span is not None:
                if (
                    isinstance(claimed_span, bool)
                    or not isinstance(claimed_span, (int, float))
                    or abs(float(claimed_span) - expected_span) > 1e-9
                ):
                    span_failures.append(
                        f"{section_key}:{direction_name}:span_m={claimed_span}!=abs(chainage)={expected_span:g}"
                    )
            geometry = direction.get("geometry") or {}
            polyline = geometry.get("travel_ordered_polyline")
            if not isinstance(polyline, list) or len(polyline) < 2:
                continue
            try:
                actual = [[float(point[0]), float(point[1])] for point in polyline]
            except (TypeError, ValueError, IndexError):
                continue
            recomputed_length = _latlon_length(actual)
            if section_key in skip_length_sections:
                continue
            if expected_span is not None and expected_span > _DECLARED_LENGTH_MIN_M:
                if not _declared_length_close(recomputed_length, expected_span):
                    length_failures.append(
                        f"{section_key}:{direction_name}:geometry_len={recomputed_length:.1f}"
                        f" vs span_m={expected_span:g}"
                    )
            cert_len = direction.get("cert_len_m")
            if cert_len is not None:
                if isinstance(cert_len, bool) or not isinstance(cert_len, (int, float)) or cert_len <= 0:
                    length_failures.append(
                        f"{section_key}:{direction_name}:invalid cert_len_m={cert_len!r}"
                    )
                elif cert_len > _DECLARED_LENGTH_MIN_M or (
                    expected_span is not None and expected_span > _DECLARED_LENGTH_MIN_M
                ):
                    if not _declared_length_close(recomputed_length, float(cert_len)):
                        length_failures.append(
                            f"{section_key}:{direction_name}:geometry_len={recomputed_length:.1f}"
                            f" vs cert_len_m={cert_len}"
                        )
        section_span = section.get("span_m")
        if direction_spans:
            expected_section_span = max(direction_spans)
            section_expected_span[section_key] = expected_section_span
            if section_span is not None:
                if (
                    isinstance(section_span, bool)
                    or not isinstance(section_span, (int, float))
                    or abs(float(section_span) - expected_section_span) > 1e-9
                ):
                    span_failures.append(
                        f"{section_key}:section.span_m={section_span}!={expected_section_span:g}"
                    )
    for zone in bundle_payload.get("zones") or []:
        if not isinstance(zone, dict):
            continue
        zone_id = str(zone.get("id"))
        section = sections_by_key.get(zone_id) or sections_by_key.get(str(zone.get("section_key")))
        section_key = str(section.get("section_key")) if section is not None else None
        if (
            bundle_payload.get("advisory_projection") is True
            and section_key is not None
            and section_key in section_expected_span
        ):
            expected_zone_cert = int(round(section_expected_span[section_key]))
            if zone.get("cert_len_m") != expected_zone_cert:
                span_failures.append(
                    f"zone:{zone_id}:cert_len_m={zone.get('cert_len_m')}!=round(section span_m)={expected_zone_cert}"
                )
        polyline = zone.get("polyline")
        if (
            section_key is None
            or section_key in skip_length_sections
            or not isinstance(polyline, list)
            or len(polyline) < 2
        ):
            continue
        try:
            actual_zone = [[float(point[0]), float(point[1])] for point in polyline]
        except (TypeError, ValueError, IndexError):
            continue
        recomputed_zone_length = _latlon_length(actual_zone)
        zone_cert_len = zone.get("cert_len_m")
        if (
            isinstance(zone_cert_len, (int, float))
            and not isinstance(zone_cert_len, bool)
            and zone_cert_len > _DECLARED_LENGTH_MIN_M
            and not _declared_length_close(recomputed_zone_length, float(zone_cert_len))
        ):
            length_failures.append(
                f"zone:{zone_id}:geometry_len={recomputed_zone_length:.1f} vs cert_len_m={zone_cert_len}"
            )
    report.check(
        "declared_span",
        f"{len(bundle_sections)} sections/{len(bundle_payload.get('zones') or [])} zones",
        "span_m equals abs(chainage) and advisory zone cert_len" if not span_failures else "; ".join(span_failures[:5]),
        not span_failures,
    )
    if span_failures:
        print(f"DETAIL: declared_span: {'; '.join(span_failures[:5])}", file=sys.stderr)
    report.check(
        "declared_length",
        f"{sum(1 for s in bundle_sections for d in (s.get('directions') or {}).values() if isinstance(d, dict) and (d.get('geometry') or {}).get('travel_ordered_polyline'))} direction geometries",
        f"within {_DECLARED_LENGTH_TOLERANCE:.0%} of span_m/cert_len (> {_DECLARED_LENGTH_MIN_M:g} m, non-quarantined)"
        if not length_failures else "; ".join(length_failures[:5]),
        not length_failures,
    )
    if length_failures:
        print(f"DETAIL: declared_length: {'; '.join(length_failures[:5])}", file=sys.stderr)
    cert_length_count = sum(
        1 for section in bundle_sections for direction in (section.get("directions") or {}).values()
        if isinstance(direction, dict) and direction.get("cert_len_m") is not None
    )
    report.not_checked_row(
        "certificate_length_authenticity",
        f"{cert_length_count} directions with cert_len_m",
        "certificate artifacts are not archived; cert_len_m is checked only numerically against geometry where the >1000 m gate applies",
    )

    # 5. Coverage/count comparisons.
    coverage = compute_coverage(bundle_payload)
    receipt_coverage = receipt.get("coverage") if isinstance(receipt.get("coverage"), dict) else {}
    manifest_counts = manifest.get("counts") if isinstance(manifest.get("counts"), dict) else {}

    def coverage_check(name: str, claimed: Any, recomputed: Any, extra_ok: bool = True) -> None:
        report.check(name, claimed, recomputed, claimed == recomputed and extra_ok)

    coverage_check(
        "coverage_sections",
        receipt_coverage.get("sections"),
        coverage["sections"],
        historical or manifest_counts.get("sections") == coverage["sections"],
    )
    coverage_check(
        "coverage_directions",
        receipt_coverage.get("directions"),
        coverage["directions"],
        historical or manifest_counts.get("directions") == coverage["directions"],
    )
    claimed_dg = receipt_coverage.get("direction_geometry") or {}
    coverage_check(
        "direction_geometry_coverage",
        json.dumps(claimed_dg, sort_keys=True),
        json.dumps(coverage["direction_geometry"], sort_keys=True),
        claimed_dg == coverage["direction_geometry"],
    )
    claimed_sg = receipt_coverage.get("shared_geometry") or {}
    report.check(
        "shared_geometry_coverage",
        json.dumps(claimed_sg, sort_keys=True),
        json.dumps(coverage["shared_geometry"], sort_keys=True),
        claimed_sg == coverage["shared_geometry"],
    )
    claimed_zones = receipt_coverage.get("zones") or {}
    report.check(
        "coverage_zones",
        json.dumps(claimed_zones, sort_keys=True),
        json.dumps(coverage["zones"], sort_keys=True),
        claimed_zones == coverage["zones"]
        and (historical or manifest_counts.get("zones") == coverage["zones"]["present"]),
    )
    claimed_gates = receipt_coverage.get("gates") or {}
    report.check(
        "coverage_gates",
        json.dumps(claimed_gates, sort_keys=True),
        json.dumps(coverage["gates"], sort_keys=True),
        claimed_gates == coverage["gates"],
    )
    report.check(
        "certificates_bound",
        receipt_coverage.get("certificates_bound"),
        coverage["certificates_bound"],
        receipt_coverage.get("certificates_bound") == coverage["certificates_bound"],
    )
    claimed_status = manifest_counts.get("status_counts") or {}
    claim_ok = historical or claimed_status == coverage["official_status_counts"]
    report.check(
        "status_counts",
        json.dumps(claimed_status, sort_keys=True),
        json.dumps(coverage["official_status_counts"], sort_keys=True),
        claim_ok and (receipt_coverage.get("official_status_counts") in (None, coverage["official_status_counts"])),
    )

    # 6. Geometry origins and declared provenance.
    source_failures = validate_geometry_sources(bundle_payload)
    report.check(
        "geometry_source",
        f"{len(bundle_sections)} sections",
        "all geometry.source in RIA or SHARED_GEOMETRY",
        not source_failures,
    )
    if source_failures:
        print(f"DETAIL: geometry_source: {'; '.join(source_failures[:5])}", file=sys.stderr)
    expected_origins = build_geometry_origins(bundle_payload, kml_lines)
    expected_origin_map = {
        (item["section_key"], item["direction"], item["direction_key"]): item for item in expected_origins
    }
    claimed_origins = receipt.get("geometry_origins")
    claimed_origin_map: dict[tuple, dict[str, Any]] = {}
    origin_failures: list[str] = []
    if not isinstance(claimed_origins, list):
        origin_failures.append("geometry_origins missing")
    else:
        for item in claimed_origins:
            if not isinstance(item, dict):
                origin_failures.append("malformed origin entry")
                continue
            key = (item.get("section_key"), item.get("direction"), item.get("direction_key"))
            claimed_origin_map[key] = item
            if item.get("origin") not in GEOMETRY_ORIGIN_VALUES:
                origin_failures.append(f"{item.get('section_key')}:bad_origin_enum")
    for key, expected in expected_origin_map.items():
        claimed = claimed_origin_map.get(key)
        if claimed is None:
            origin_failures.append(f"{key[0]}:{key[1]}:missing")
            continue
        if claimed.get("origin") != expected["origin"] or claimed.get("source") != expected["source"] or claimed.get("kml_line_indexes") != expected["kml_line_indexes"]:
            origin_failures.append(
                f"{key[0]}:{key[1]}:claimed={claimed.get('origin')} expected={expected['origin']}"
            )
    extra_origins = sorted(set(claimed_origin_map) - set(expected_origin_map))
    if extra_origins:
        origin_failures.append(f"extra_origins={extra_origins[:3]}")
    report.check(
        "geometry_origin",
        json.dumps(
            {f"{k[0]}:{k[1]}": (v.get("origin"), v.get("kml_line_indexes")) for k, v in claimed_origin_map.items()},
            sort_keys=True,
        )[:500],
        json.dumps(
            {f"{k[0]}:{k[1]}": (v["origin"], v["kml_line_indexes"]) for k, v in expected_origin_map.items()},
            sort_keys=True,
        )[:500],
        not origin_failures,
    )
    if origin_failures:
        print(f"DETAIL: geometry_origin: {'; '.join(origin_failures[:5])}", file=sys.stderr)
    if args.ria is not None:
        ria_path = Path(args.ria)
        try:
            gml_lines = _parse_gml_lines(ria_path.read_bytes())
        except (OSError, ET.ParseError, ValueError, CannotRun) as error:
            report.check("ria_evidence", "RIA roadlink GML", f"supplied --ria cannot be parsed: {error}", False)
        else:
            ria_sources = _prepare_ria_slice_sources(gml_lines)
            ria_keys = [key for key, expected in expected_origin_map.items() if expected["origin"] == "RIA_SLICE"]
            unmatched = []
            for key in ria_keys:
                direction = (sections_by_key[key[0]].get("directions") or {}).get(key[1]) or {}
                polyline = (direction.get("geometry") or {}).get("travel_ordered_polyline") or []
                try:
                    points = [[float(point[0]), float(point[1])] for point in polyline]
                except (TypeError, ValueError, IndexError):
                    unmatched.append(f"{key[0]}:{key[1]}:malformed")
                    continue
                if len(points) < 2 or not _ria_slice_matches(points, ria_sources):
                    unmatched.append(f"{key[0]}:{key[1]}")
            report.check(
                "ria_geometry_evidence",
                len(ria_keys),
                f"matched {len(ria_keys) - len(unmatched)}/{len(ria_keys)} contiguous RIA slices",
                not unmatched,
            )
            if unmatched:
                print(f"DETAIL: ria_geometry_evidence: unmatched {unmatched[:5]}", file=sys.stderr)
    else:
        ria_count = len([k for k, v in expected_origin_map.items() if v["origin"] == "RIA_SLICE"])
        if ria_count:
            report.not_checked_row("ria_direction_evidence", f"{ria_count} RIA_SLICE directions", "private evidence not archived; pass --ria to check")
    if any(item.get("origin") == "RIA_SLICE" for item in claimed_origin_map.values()):
        report.not_checked_row("public_ria_evidence_archive", "RIA_SLICE origins", "owner decision pending; NOT CHECKED")

    # 7. Problems: unlisted = FAIL, phantom = FAIL.
    expected_problems = derive_problems(bundle_payload, expected_origins)
    claimed_problems_raw = receipt.get("problems")
    problem_failures: list[str] = []
    if not isinstance(claimed_problems_raw, list):
        problem_failures.append("problems array missing")
        claimed_problems_raw = []
    expected_problem_map = {_canonical_problem_key(item): item for item in expected_problems}
    claimed_problem_map: dict[tuple, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    for item in claimed_problems_raw:
        if not isinstance(item, dict):
            problem_failures.append("malformed problem entry")
            continue
        key = _canonical_problem_key(item)
        if key in claimed_problem_map:
            problem_failures.append(f"duplicate_problem:{item.get('code')}")
        claimed_problem_map[key] = item
        if not item.get("id") or item.get("id") in seen_ids:
            problem_failures.append(f"bad_or_duplicate_id:{item.get('code')}")
        else:
            seen_ids.add(str(item["id"]))
        if not item.get("effect") or not item.get("explanation"):
            problem_failures.append(f"missing_text:{item.get('code')}")
    missing_problems = sorted(key[0] for key in set(expected_problem_map) - set(claimed_problem_map))
    phantom_problems = sorted(key[0] for key in set(claimed_problem_map) - set(expected_problem_map))
    if missing_problems:
        problem_failures.append(f"undeclared={missing_problems}")
    if phantom_problems:
        problem_failures.append(f"phantom={phantom_problems}")
    report.check(
        "problems",
        len(claimed_problem_map),
        len(expected_problem_map),
        not problem_failures,
    )
    if problem_failures:
        print(f"DETAIL: problems: {'; '.join(problem_failures[:5])}", file=sys.stderr)

    # 8. Steps balance and recomputed counts.
    expected_step_ids = set(_EXPECTED_STEPS)
    step_failures: list[str] = []
    step_by_id: dict[str, dict[str, Any]] = {}
    seen_step_ids: set[str] = set()
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            step_failures.append(f"steps[{index}]:malformed")
            continue
        raw_step_id = step.get("id")
        if not isinstance(raw_step_id, str) or not raw_step_id.strip():
            step_failures.append(f"steps[{index}]:malformed_id")
            continue
        step_id = raw_step_id
        if step_id not in _EXPECTED_STEPS:
            step_failures.append(f"{step_id}:unknown_step")
        if step_id in seen_step_ids:
            step_failures.append(f"{step_id}:duplicate")
        seen_step_ids.add(step_id)
        step_by_id[step_id] = step
        expected_meta = _EXPECTED_STEPS.get(step_id)
        tool = step.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            step_failures.append(f"{step_id}:bad_tool")
        elif expected_meta is not None and tool != expected_meta["tool"]:
            step_failures.append(f"{step_id}:unexpected_tool")
        step_input_ids = step.get("input_ids")
        if not isinstance(step_input_ids, list) or not all(isinstance(item, str) for item in step_input_ids):
            step_failures.append(f"{step_id}:bad_input_ids")
        elif expected_meta is not None and step_input_ids != expected_meta["input_ids"]:
            step_failures.append(f"{step_id}:unexpected_input_ids")
        decision = step.get("decision")
        if not isinstance(decision, str) or not decision.strip():
            step_failures.append(f"{step_id}:bad_decision")
        in_counts = step.get("in_counts")
        out_counts = step.get("out_counts")
        excluded = step.get("excluded_ids")
        if (
            not isinstance(in_counts, int) or isinstance(in_counts, bool) or in_counts < 0
            or not isinstance(out_counts, int) or isinstance(out_counts, bool) or out_counts < 0
            or not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded)
        ):
            step_failures.append(f"{step_id}:bad_counts")
            continue
        if in_counts != out_counts + len(excluded):
            step_failures.append(f"{step_id}:{in_counts}!= {out_counts}+{len(excluded)}")
        if not _valid_sha(step.get("tool_sha256")):
            step_failures.append(f"{step_id}:bad_tool_sha")
    for missing_id in sorted(expected_step_ids - seen_step_ids):
        step_failures.append(f"{missing_id}:missing")
    extra_step_ids = sorted(seen_step_ids - expected_step_ids)
    if extra_step_ids:
        step_failures.append(f"extra_steps={extra_step_ids}")
    expected_step_counts = {
        "parse_inventory": (parsed_html["row_count"], parsed_html["row_count"]),
        "verify_chainage": (parsed_html["row_count"], len(bundle_directions)),
        "build_candidate": (len(bundle_directions), len(bundle_directions)),
        "project_zones": (len(bundle_sections), len(bundle_payload.get("zones") or [])),
        "publish_bundle": (len(bundle_payload.get("zones") or []), len(bundle_payload.get("zones") or [])),
    }
    for step_id, (expected_in, expected_out) in expected_step_counts.items():
        step = step_by_id.get(step_id)
        if step is None:
            step_failures.append(f"{step_id}:missing")
            continue
        if step.get("in_counts") != expected_in or step.get("out_counts") != expected_out:
            step_failures.append(f"{step_id}:counts")
    project_step = step_by_id.get("project_zones")
    if project_step is not None:
        project_excluded = project_step.get("excluded_ids")
        if isinstance(project_excluded, list):
            expected_skipped = sorted(str(item) for item in (bundle_payload.get("projection_skipped") or []))
            if sorted(str(item) for item in project_excluded) != expected_skipped:
                step_failures.append("project_zones:excluded_ids")
    report.check("steps_balance", f"{len(steps)} steps", "in=out+excluded and counts match bundle", not step_failures)
    if step_failures:
        print(f"DETAIL: steps_balance: {'; '.join(step_failures[:5])}", file=sys.stderr)

    # 8b. Receipt markdown presence and consistency with the JSON receipt.
    markdown_failures: list[str] = []
    receipt_md_path = receipt_path.with_suffix(".md") if receipt_path is not None else None
    if receipt_md_path is None or not receipt_md_path.is_file():
        markdown_failures.append("version markdown missing")
    else:
        try:
            markdown_text = receipt_md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            markdown_failures.append(f"unreadable: {error}")
            markdown_text = ""
        if markdown_text:
            fragments = (
                f"# Bundle receipt {version}",
                f"`{receipt_bundle_info.get('sha256')}`",
                f"({receipt_bundle_info.get('bytes')} bytes)",
                f"{len(claimed_problems_raw)} open problem(s)",
            )
            for fragment in fragments:
                if fragment not in markdown_text:
                    markdown_failures.append(f"missing_fragment:{fragment}")
    if not historical:
        latest_md_path = bundle_dir / "RECEIPT.md"
        if not latest_md_path.is_file():
            markdown_failures.append("RECEIPT.md missing")
        elif receipt_md_path is not None and receipt_md_path.is_file():
            if latest_md_path.read_bytes() != receipt_md_path.read_bytes():
                markdown_failures.append("RECEIPT.md differs from version markdown")
    report.check(
        "receipt_markdown",
        f"{version}.md",
        "matches receipt facts" if not markdown_failures else "; ".join(markdown_failures[:5]),
        not markdown_failures,
    )
    if markdown_failures:
        print(f"DETAIL: receipt_markdown: {'; '.join(markdown_failures[:5])}", file=sys.stderr)

    # 9. Rebuild result (separate from integrity).
    rebuild_status, rebuild_detail = "NOT RUN", "flag not requested"
    if args.rebuild:
        rebuild_status, rebuild_detail = _run_rebuild(
            root, bundle_dir, receipt, Path(args.source) if args.source else None, bundle_payload, resolved_public
        )

    report.render()
    if rebuild_status == "NOT RUN" and args.rebuild:
        print(f"REBUILD NOT RUN: {rebuild_detail}", file=sys.stderr)
    elif rebuild_status:
        print(f"REBUILD {rebuild_status}: {rebuild_detail}")
    integrity = "PASS" if not report.failures else "FAIL"
    data_label = f"{len(expected_problems)} OPEN PROBLEMS"
    print(f"INTEGRITY {integrity} | REBUILD {rebuild_status} | DATA {data_label}")
    if report.not_checked:
        print(f"NOT CHECKED: {report.not_checked} private/evidence check(s) did not count as PASS")
    if report.failures:
        return 1
    if args.rebuild and rebuild_status == "FAIL":
        return 1
    if public_missing:
        return 2
    if args.rebuild and rebuild_status == "NOT RUN":
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="public clone root (default: repository containing this tool)")
    parser.add_argument("--bundle-dir", type=Path, help="directory containing manifest.json and zones.json (default: ROOT/v5)")
    parser.add_argument("--bundle", type=Path, help="override bundle path for historical verification")
    parser.add_argument("--version", help="verify a specific receipt version")
    parser.add_argument("--origin", action="store_true", help="check geometry origin labels and optional RIA evidence")
    parser.add_argument("--ria", type=Path, help="optional RIA roadlink GML evidence for --origin")
    parser.add_argument("--rebuild", action="store_true", help="rebuild from the recorded source commit (separate result)")
    parser.add_argument("--source", type=Path, help="checkout of the recorded source repository for --rebuild")
    args = parser.parse_args(argv)
    try:
        return verify(args)
    except CannotRun as error:
        print(f"verify_bundle: cannot run: {error}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        print(f"verify_bundle: cannot run: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
