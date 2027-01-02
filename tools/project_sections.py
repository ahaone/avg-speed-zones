#!/usr/bin/env python3
"""Project candidate sections into app-compatible zones for the v5 advisory feed.

The app's list and tracker are still zone-based. The section catalogue is additive
metadata. This tool keeps the sections and adds one zone per physical section so the
v5 app can display the full section inventory without touching the legacy feed.

For sections with no shared line, the zone polyline falls back to the verified
forward direction's `travel_ordered_polyline`; this is projection-only compatibility
geometry. App direction-specific lines continue to take precedence over the zone line.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

CATEGORY_MAP = {
    "А": ["A"],
    "А2": ["A2"],
    "В": ["B"],
    "В1": ["B1"],
    "BE": ["BE"],
    "C и CE": ["C", "CE"],
    "C1": ["C1"],
    "C1E": ["C1E"],
    "D": ["D"],
    "D1": ["D1"],
    "D1E": ["D1E"],
    "DE": ["DE"],
}


def bearing(a, b):
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def project_limits(raw: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for source, targets in CATEGORY_MAP.items():
        if source not in raw:
            continue
        value = raw[source]
        if value is None:
            continue
        normalized = int(value)
        for target in targets:
            out[target] = normalized
    return out


def project(candidate: dict) -> dict:
    zones = []
    skipped = []
    for section in candidate.get("sections", []):
        geometry = section.get("geometry") or {}
        polyline = geometry.get("normalized_polyline") or []
        if len(polyline) < 2:
            directions = section.get("directions") or {}
            forward_geometry = (directions.get("forward") or {}).get("geometry") or {}
            reverse_geometry = (directions.get("reverse") or {}).get("geometry") or {}
            forward_line = forward_geometry.get("travel_ordered_polyline") or []
            reverse_line = reverse_geometry.get("travel_ordered_polyline") or []
            if (
                len(forward_line) >= 2
                and len(reverse_line) >= 2
                and forward_geometry.get("status") == "VERIFIED"
                and reverse_geometry.get("status") == "VERIFIED"
            ):
                # With no shared line, project the forward travel-ordered line as
                # the zone fallback; app direction geometry remains authoritative.
                polyline = forward_line
            else:
                skipped.append(section.get("section_key"))
                continue
        directions = section.get("directions") or {}
        forward = directions.get("forward") or {}
        span = section.get("span_m") or forward.get("span_m") or geometry.get("geometry_len_m")
        if not isinstance(span, (int, float)) or span <= 0:
            skipped.append(section.get("section_key"))
            continue
        name = section.get("name_bg") or forward.get("name_bg") or section.get("section_key")
        raw_limits = geometry.get("limit_by_category") or section.get("limit_by_category") or {}
        limits = project_limits(raw_limits)
        if not limits:
            skipped.append(section.get("section_key"))
            continue
        zones.append({
            "id": section["section_key"],
            "section_key": section["section_key"],
            "name_bg": name,
            "road": section["road"],
            "cert_len_m": int(round(span)),
            "start_heading": round(bearing(polyline[0], polyline[1]), 3),
            "polyline": polyline,
            "limit_by_category": limits,
        })
    out = dict(candidate)
    out["zones"] = zones
    out["advisory_projection"] = True
    out["projection_skipped"] = skipped
    # The app does not use these diagnostic inventories; keeping them doubles the
    # download and made the emulator reload path ANR on the 3.3 MB v6 payload.
    out.pop("geometry_inventory", None)
    out.pop("certificate_inventory", None)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    data = json.loads(args.candidate.read_text(encoding="utf-8"))
    projected = project(data)
    args.output.write_text(json.dumps(projected, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"zones": len(projected["zones"]), "sections": len(projected.get("sections", []))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
