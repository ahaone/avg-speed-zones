#!/usr/bin/env python3
"""Reproduce live direction geometry evidence counts from pinned RIA inputs."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any


def load_generator(script: Path) -> Any:
    """Load the RIA direction generator as a module without executing its CLI."""
    spec = importlib.util.spec_from_file_location("ge_live_all", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load RIA direction generator: {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compact_line(points: list[tuple[float, float]]) -> list[list[float]]:
    """Round a verified ordered WGS84 line to six decimal places."""
    return [[round(lat, 6), round(lon, 6)] for lat, lon in points]


def main() -> int:
    """Derive and validate evidence for every live row with verified geometry."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ria-root", type=Path, default=Path.home() / "projects/avg-speed/ria-roadlink")
    parser.add_argument("--output", type=Path, help="write evidence JSON (stdout by default)")
    parser.add_argument("--check", action="store_true", help="run the project direction verifier against rl.gml")
    args = parser.parse_args()

    root = args.ria_root
    live = root / "data/live-20270101"
    report = json.loads((live / "ver_live.json").read_text(encoding="utf-8"))
    generator = load_generator(root / "scripts/ge_live_all.py")
    live_rows = {row["direction_key"]: row for row in report["rows"]}
    map_lines, cameras = generator.load_kml()
    v5 = {s["section_key"]: s for s in json.loads(
        (root / "data/v5-zones-20261025.json").read_text(encoding="utf-8")
    )["sections"]}
    links = generator.gefix.load_links()
    camera_by_name = {name.casefold(): (km, point) for name, km, point in cameras}
    prepared: list[dict[str, Any]] = []

    for section in report["sections"]:
        key, road, span = section["section_key"], section["road_code"], section["declared_span_m"]
        forward = next(d for d in section["directions"] if d["start_chainage_m"] < d["end_chainage_m"])
        reverse = next(d for d in section["directions"] if d is not forward)
        token = generator.resolve_token(road, links)
        if token is None:
            raise ValueError(f"no RIA token for {key} {road}")
        paired = (token + "L") in links
        if key in generator.CAMERA_EXTRA:
            start_name, end_name, use_pair = generator.CAMERA_EXTRA[key]
            start, end = camera_by_name[start_name.casefold()][1], camera_by_name[end_name.casefold()][1]
            guide_key = "Полско Пъдарево - Кабиле" if "8c4c8eb" in key else "Моравица-Омуртаг"
            guide = map_lines.get(guide_key)
            if guide is None:
                raise ValueError(f"no map guide for {key}")
            guide = ([start] + list(reversed(guide)) + [end]) if use_pair else list(reversed(guide))
            if use_pair:
                fwd = generator.cut_between(generator.build_chain(links[token], guide), start, end)
                rev = generator.cut_between(generator.build_chain(links[token + "L"], guide), end, start)
                paired = True
            else:
                fwd = generator.cut_between(generator.build_chain(links[token], guide), start, end)
                rev, paired = list(reversed(fwd)), False
        else:
            v5_geometry = v5.get(key, {}).get("geometry") or {}
            if v5_geometry.get("normalized_polyline"):
                guide = [tuple(point) for point in v5_geometry["normalized_polyline"]]
            elif key in generator.KML_LINE and generator.KML_LINE[key] in map_lines:
                guide = list(map_lines[generator.KML_LINE[key]])
            else:
                continue
            row = live_rows[forward["direction_key"]]
            mapped = row.get("mapped_coordinates", {}).get("start")
            if mapped:
                start = (mapped["lat"], mapped["lon"])
                if generator.hav(guide[0], start) > generator.hav(guide[-1], start):
                    guide.reverse()
            if paired:
                fwd = generator.cut_between(generator.build_chain(links[token], guide), guide[0], guide[-1])
                rev = generator.cut_between(generator.build_chain(links[token + "L"], guide), guide[-1], guide[0])
                if generator.path_len(rev) < 0.5 * span or abs(generator.side_check(fwd, rev)) > 100:
                    paired = False
                elif generator.side_check(fwd, rev) >= 0:
                    guide.reverse()
                    fwd = generator.cut_between(generator.build_chain(links[token], guide), guide[0], guide[-1])
                    rev = generator.cut_between(generator.build_chain(links[token + "L"], guide), guide[-1], guide[0])
            if not paired:
                fwd, rev = list(guide), list(reversed(guide))
        prepared.append({"section": section, "forward": forward, "reverse": reverse,
                         "token": token, "paired": paired, "fwd": fwd, "rev": rev})

    if len(report["sections"]) != 43 or len(report["rows"]) != 86:
        raise ValueError(f"unexpected live source counts: {len(report['sections'])} sections / {len(report['rows'])} rows")

    directions: dict[str, dict[str, Any]] = {}
    for item in prepared:
        for record, points, carriageway in (
            (item["forward"], item["fwd"], item["token"]),
            (item["reverse"], item["rev"], item["token"] + "L" if item["paired"] else item["token"]),
        ):
            if not points or len(points) < 2:
                raise ValueError(f"empty verified geometry: {record['direction_key']}")
            directions[record["direction_key"]] = {
                "status": "VERIFIED",
                "travel_ordered_polyline": compact_line(points),
                "source_road_link_ids": [carriageway],
                "source_carriageway": carriageway,
            }
    missing_geometry = sorted(set(live_rows) - set(directions))
    if len(directions) != 86 or missing_geometry:
        raise ValueError(f"geometry missing for {len(missing_geometry)} live directions: {missing_geometry[:4]}")

    output = {
        "schema_version": 1,
        "source": {
            "url": "https://inspire.api.bg/arcgisinspire/rest/services/INSPIRE/Inspire_API_WFS/MapServer/exts/InspireFeatureDownload/service?service=WFS&version=2.0.0&request=GetFeature&typeNames=tn-ro:RoadLink",
            "snapshot_sha256": "efeab9601e6a69df556be11bb127ab5d116a42f0b1c70762f8c660ea837c06b4",
            "retrieved_at": "2026-12-30T21:07:00Z",
        },
        "live_table": {"snapshot": "ver_live.json", "sections": 43, "directions": 86,
                       "verified_geometry_sections": 43, "verified_geometry_directions": 86,
                       "geometry_free_sections": 0, "geometry_free_directions": 0},
        "directions": directions,
    }
    text = json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.check:
        from zone_verifier import load_ria_road_links, evaluate_direction_geometry

        section_records = {item["section"]["section_key"]: item for item in prepared}
        verifier_report = {"sections": [], "rows": []}
        validated_sections = json.loads((root / "data/live-20270101/ver_live.json").read_text(encoding="utf-8"))["sections"]
        quarantine_by_key = {
            section["section_key"]: next(
                (reason for reason in section.get("reasons", []) if reason.startswith("KNOWN_CONFLICT_")), None
            )
            for section in validated_sections
        }
        for section in report["sections"]:
            record = section_records.get(section["section_key"])
            if record is None:
                raise ValueError(f"missing generated geometry for live section {section['section_key']}")
            verifier_report["sections"].append({
                "section_key": section["section_key"], "road_code": section["road_code"],
                "declared_span_m": section["declared_span_m"],
                "quarantine_reason": quarantine_by_key.get(section["section_key"]),
                "directions": [{
                    "direction_key": direction["direction_key"],
                    "start_chainage_m": direction["start_chainage_m"],
                    "end_chainage_m": direction["end_chainage_m"],
                } for direction in section["directions"]],
            })
            for direction in section["directions"]:
                live_row = live_rows[direction["direction_key"]]
                verifier_report["rows"].append({
                    "direction_key": direction["direction_key"],
                    "road_code": section["road_code"],
                    "raw_labels": {"start": direction["start_label"], "end": direction["end_label"]},
                    "mapped_coordinates": live_row.get("mapped_coordinates"),
                })
        result = evaluate_direction_geometry(
            verifier_report, output, load_ria_road_links(root / "data/rl.gml")
        )
        print(json.dumps({"summary": result["summary"], "violations": result["violations"]}, ensure_ascii=False))
        if not result["valid"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
