"""Tests for deterministic, fail-closed geometry/candidate assembly."""
from __future__ import annotations

import contextlib
import copy

import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import candidate_builder, publish_bundle


CERTIFICATE_SHA = "a" * 64
DIRECTION_GEOMETRY_SHA = "e" * 64
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _direction_evidence(
    entries: dict,
    *,
    snapshot_sha256: str = DIRECTION_GEOMETRY_SHA,
    url: str = "https://example.invalid/roadlinks.gml",
    retrieved_at: str = "2026-12-30T21:07:00Z",
) -> dict:
    """Build a provenance-bearing per-direction geometry evidence document."""
    return {
        "schema_version": 1,
        "source": {
            "url": url,
            "snapshot_sha256": snapshot_sha256,
            "retrieved_at": retrieved_at,
        },
        "directions": entries,
    }


def _direction_geometry_entry(
    line: list,
    *,
    carriageway: str = "A-2",
    status: str = "VERIFIED",
    road_link_ids: list[str] | None = None,
) -> dict:
    """Create one verified per-direction RIA geometry evidence entry."""
    return {
        "status": status,
        "travel_ordered_polyline": line,
        "source_road_link_ids": list(road_link_ids) if road_link_ids is not None else [carriageway],
        "source_carriageway": carriageway,
    }


def _section_direction_keys(verification: dict, section_key: str) -> tuple[str, str]:
    """Return the forward (ascending chainage) and reverse direction keys."""
    section = next(item for item in verification["sections"] if item["section_key"] == section_key)
    forward = next(item for item in section["directions"] if item["start_chainage_m"] < item["end_chainage_m"])
    reverse = next(item for item in section["directions"] if item is not forward)
    return forward["direction_key"], reverse["direction_key"]


def _live_fixture_inputs(fixture: dict) -> tuple[dict, str]:
    """Build a minimal two-section verification report and matching KML from the live fixture."""
    rows: list[dict] = []
    sections: list[dict] = []
    kml_lines: list[str] = []
    for record in fixture["sections"]:
        forward, reverse = record["forward"], record["reverse"]
        road_code = record["road_code"]
        low, high = record["mapped_coordinates"]["low"], record["mapped_coordinates"]["high"]
        direction_summaries = [
            {
                "direction_key": forward["direction_key"],
                "official_status": "CERTIFIED",
                "start_label": forward["start_label"],
                "end_label": forward["end_label"],
                "start_chainage_m": forward["start_chainage_m"],
                "end_chainage_m": forward["end_chainage_m"],
                "declared_span_m": record["declared_span_m"],
                "status": "CHAINAGE_OK",
                "reasons": [],
            },
            {
                "direction_key": reverse["direction_key"],
                "official_status": "CERTIFIED",
                "start_label": reverse["start_label"],
                "end_label": reverse["end_label"],
                "start_chainage_m": reverse["start_chainage_m"],
                "end_chainage_m": reverse["end_chainage_m"],
                "declared_span_m": record["declared_span_m"],
                "status": "CHAINAGE_OK",
                "reasons": [],
            },
        ]
        sections.append({
            "section_key": record["section_key"],
            "road_label": record["road_label"],
            "road_code": road_code,
            "endpoints": [forward["start_label"], forward["end_label"]],
            "declared_span_m": record["declared_span_m"],
            "mapped_span_m": record["declared_span_m"],
            "chainage_status": "CHAINAGE_OK",
            "directions": direction_summaries,
            "ria_alignment": "OK",
            "ria_road_link_ids": [road_code],
            "ria_median_distance_m": 0.0,
            "status": "PASS",
            "reasons": [],
            "requires": [],
        })
        for summary, start_point, end_point in (
            (direction_summaries[0], low, high),
            (direction_summaries[1], high, low),
        ):
            rows.append({
                "direction_key": summary["direction_key"],
                "section_key": record["section_key"],
                "official_status": summary["official_status"],
                "raw_labels": {
                    "road": record["road_label"],
                    "start": summary["start_label"],
                    "end": summary["end_label"],
                },
                "road_code": road_code,
                "chainage_m": {"start": summary["start_chainage_m"], "end": summary["end_chainage_m"]},
                "declared_span_m": record["declared_span_m"],
                "mapped_coordinates": {"start": start_point, "end": end_point},
                "endpoint_audit": {"start": {"status": "CHAINAGE_OK"}, "end": {"status": "CHAINAGE_OK"}},
                "coordinate_distance_m": record["declared_span_m"],
                "status": "CHAINAGE_OK",
                "reasons": [],
            })
        kml_lines.append(_kml_line(
            f"{forward['start_label']} - {forward['end_label']}",
            road_code,
            [{"lat": point[0], "lon": point[1]} for point in record["legacy_shared_polyline"]],
        ))
    kml = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
""" + "\n".join(kml_lines) + "</Document></kml>"
    verification = {
        "generated_at": "2027-01-01T12:00:00Z",
        "source_path": "/archive/bgtoll-live.html",
        "source_sha256": "b" * 64,
        "km_points_path": "/archive/km_points.json",
        "km_points_sha256": "c" * 64,
        "ria_road_links_path": "/archive/rl.gml",
        "ria_road_links_sha256": fixture["provenance"]["snapshot_sha256"],
        "summary": {"rows": len(rows), "sections": len(sections)},
        "rows": rows,
        "sections": sections,
    }
    return verification, kml


def _coordinates(index: int) -> tuple[dict[str, float], dict[str, float]]:
    """Return distinct, exactly 0.01-degree endpoints for one synthetic section."""
    latitude = 42.0 + index * 0.02
    longitude = 23.0
    return ({"lat": latitude, "lon": longitude}, {"lat": latitude + 0.01, "lon": longitude})


def _direction(key: str, start: str, end: str, start_m: int, end_m: int, status: str) -> dict:
    """Create one verifier-shaped directional row summary."""
    return {
        "direction_key": key,
        "official_status": status,
        "start_label": start,
        "end_label": end,
        "start_chainage_m": start_m,
        "end_chainage_m": end_m,
        "declared_span_m": abs(end_m - start_m),
        "status": "CHAINAGE_OK",
        "reasons": [],
    }


def make_inputs(
    *,
    target_road: str = "I-1",
    target_labels: tuple[str, str] = ("Alpha", "Beta"),
    conflict: str | None = None,
    section_count: int = 41,
) -> tuple[dict, str, dict]:
    """Build a complete two-row-per-section Phase 2 report and matching synthetic KML."""
    rows: list[dict] = []
    sections: list[dict] = []
    line_records: list[tuple[str, str, str, str, list[dict[str, float]]]] = []
    evidence_images: list[dict] = []

    for index in range(section_count):
        section_key = "target" if index == 0 else f"dummy-{index:02d}"
        start_coord, end_coord = _coordinates(index)
        if index == 0:
            road_label = target_road
            road_code = {"I-1": "1", "A-2": "A-2"}.get(target_road, candidate_builder.map_road_code(target_road))
            start_label, end_label = target_labels
            forward_status = "CERTIFIED"
            reverse_status = "CERTIFIED"
            start_coord, end_coord = _coordinates(0)
        else:
            road_label, road_code = 'АМ "Тракия"', "A-1"
            start_label, end_label = f"Dummy {index} A", f"Dummy {index} B"
            forward_status = reverse_status = "PENDING_VERIFICATION"

        if road_code is None:
            raise AssertionError(f"unsupported test road {target_road}")
        forward_key, reverse_key = f"{section_key}:forward", f"{section_key}:reverse"
        dirs = [
            _direction(forward_key, start_label, end_label, 0, 1000, forward_status),
            _direction(reverse_key, end_label, start_label, 1000, 0, reverse_status),
        ]
        section_reasons = [conflict] if index == 0 and conflict else []
        sections.append({
            "section_key": section_key,
            "road_label": road_label,
            "road_code": road_code,
            "endpoints": [start_label, end_label],
            "declared_span_m": 1000,
            "mapped_span_m": 1111.95,
            "chainage_status": "CHAINAGE_OK",
            "directions": dirs,
            "ria_alignment": "OK",
            "ria_road_link_ids": [road_code],
            "ria_median_distance_m": 0.0,
            "status": "QUARANTINE" if section_reasons else "PASS",
            "reasons": section_reasons,
            "requires": [],
        })

        for direction_key, direction, start_point, end_point in (
            (forward_key, dirs[0], start_coord, end_coord),
            (reverse_key, dirs[1], end_coord, start_coord),
        ):
            rows.append({
                "direction_key": direction_key,
                "section_key": section_key,
                "official_status": direction["official_status"],
                "raw_labels": {"road": road_label, "start": direction["start_label"], "end": direction["end_label"]},
                "road_code": road_code,
                "chainage_m": {"start": direction["start_chainage_m"], "end": direction["end_chainage_m"]},
                "declared_span_m": 1000,
                "mapped_coordinates": {"start": start_point, "end": end_point},
                "endpoint_audit": {"start": {"status": "CHAINAGE_OK"}, "end": {"status": "CHAINAGE_OK"}},
                "coordinate_distance_m": 1111.95,
                "status": "CHAINAGE_OK",
                "reasons": [],
            })

        line_records.append((section_key, road_code, start_label, end_label, [start_coord, end_coord]))
        if index == 0:
            for direction_key in (forward_key, reverse_key):
                evidence_images.append({
                    "direction_key_claim": direction_key,
                    "status": "SINGLE_CALLOUT",
                    "candidate_cert_len_m": 1112,
                    "image_sha256": CERTIFICATE_SHA,
                    "image_path": f"/tmp/{direction_key}.jpg",
                    "cert_url": f"https://example.invalid/{direction_key}.jpg",
                })

    kml_lines = [
        _kml_line(f"{start_label} - {end_label}", road_code, points)
        for _, road_code, start_label, end_label, points in line_records
    ]
    if conflict == "KNOWN_CONFLICT_C1":
        kml_lines[0] = _kml_line("Жеглица - Срацимирово", "1", list(_coordinates(0)))
    elif conflict == "KNOWN_CONFLICT_C2":
        kml_lines[0] = _kml_line("Девня - Игнатиево", "A-2", list(_coordinates(0)))
    kml = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
<Placemark><name>camera, not a zone</name><Point><coordinates>23,42,0</coordinates></Point></Placemark>
""" + "\n".join(kml_lines) + "</Document></kml>"
    verification = {
        "generated_at": "2026-10-24T12:00:00Z",
        "source_path": "/archive/bgtoll.html",
        "source_sha256": "b" * 64,
        "km_points_path": "/archive/km_points.json",
        "km_points_sha256": "c" * 64,
        "ria_road_links_path": "/archive/roadlinks.gml",
        "ria_road_links_sha256": "d" * 64,
        "summary": {"rows": len(rows), "sections": len(sections)},
        "rows": rows,
        "sections": sections,
    }
    evidence = {"generated_at": "2026-10-24T12:00:00Z", "engine": "tesseract", "images": evidence_images}
    return verification, kml, evidence


def _kml_line(name: str, road_code: str, points: list[dict[str, float]]) -> str:
    """Serialize a synthetic KML line with a road identity in its description."""
    coordinates = " ".join(f"{point['lon']},{point['lat']},0" for point in points)
    return (
        "<Placemark>"
        f"<name>{name}</name><description><![CDATA[Път {road_code}<br>Категория А,А2,В - 90 km/h]]></description>"
        f"<LineString><coordinates>{coordinates}</coordinates></LineString>"
        "</Placemark>"
    )


def _build(verification: dict, kml: str, evidence: dict | None = None, **kwargs) -> dict:
    """Build a candidate from the synthetic documents with a fixed generation time."""
    return candidate_builder.build_candidate(
        verification,
        kml,
        certificate_evidence=evidence,
        generated_at="2026-10-24T13:00:00Z",
        **kwargs,
    )


class CandidateBuilderTests(unittest.TestCase):
    """Exercise matching, reversal, provenance, release gates, and determinism."""

    def test_correct_match_normalizes_orientation_and_preserves_source_order(self) -> None:
        """Match by road and mapped endpoints, then reverse vertices to low chainage first."""
        verification, kml, evidence = make_inputs()
        # Reverse only the target LineString; do not alter its labels or its road code.
        target = _kml_line("Alpha - Beta", "1", [_coordinates(0)[1], _coordinates(0)[0]])
        kml = kml.replace(_kml_line("Alpha - Beta", "1", list(_coordinates(0))), target)
        candidate = _build(verification, kml, evidence)
        section = next(item for item in candidate["sections"] if item["section_key"] == "target")
        geometry = section["geometry"]
        self.assertEqual(candidate["geometry_inventory"]["line_count"], 41)
        self.assertEqual(geometry["source_line_index"], 0)
        self.assertTrue(geometry["source_reversed"])
        self.assertEqual(geometry["source_vertices"][0][:2], [23.0, 42.01])
        self.assertAlmostEqual(geometry["normalized_polyline"][0][0], 42.0)
        self.assertAlmostEqual(geometry["normalized_polyline"][-1][0], 42.01)
        self.assertGreater(geometry["geometry_len_m"], 1110)
        self.assertEqual(section["span_m"], 1000)
        self.assertEqual(section["directions"]["forward"]["cert_len_m"], 1112)
        self.assertEqual(section["directions"]["forward"]["release_state"], "ACTIVE")
        self.assertEqual(len(candidate["zones"]), 1)

    def test_duplicate_line_for_one_section_is_quarantined(self) -> None:
        """Reject two lines matching one physical section without explicit mapping."""
        verification, kml, evidence = make_inputs()
        duplicate = _kml_line("Alpha - Beta", "1", list(_coordinates(0)))
        candidate = _build(verification, kml.replace("</Document>", duplicate + "</Document>"), evidence)
        section = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(section["release_state"], "QUARANTINED")
        self.assertIn("DUPLICATE_LINES_FOR_SECTION", section["reasons"])
        self.assertEqual(candidate["zones"], [])
        self.assertEqual(candidate["geometry_inventory"]["duplicate_line_count"], 2)

    def test_unmatched_extra_line_is_held_and_blocks_legacy_projection(self) -> None:
        """Retain a road/coordinate-unmatched line as a quarantine reconciliation issue."""
        verification, kml, evidence = make_inputs()
        extra = _kml_line("Unknown road", "II-99", [{"lat": 48.0, "lon": 27.0}, {"lat": 48.01, "lon": 27.0}])
        candidate = _build(verification, kml.replace("</Document>", extra + "</Document>"), evidence)
        self.assertEqual(candidate["geometry_inventory"]["unmatched_line_count"], 1)
        self.assertEqual(candidate["geometry_inventory"]["reconciliation_status"], "QUARANTINE")
        self.assertEqual(candidate["zones"], [])

    def test_missing_certificate_evidence_holds_direction(self) -> None:
        """Never infer certificate length when the explicit direction binding is absent."""
        verification, kml, evidence = make_inputs()
        evidence["images"] = [image for image in evidence["images"] if image["direction_key_claim"] != "target:reverse"]
        candidate = _build(verification, kml, evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["directions"]["reverse"]["cert_len_m"], None)
        self.assertEqual(target["directions"]["reverse"]["gates"]["length"], "REVIEW")
        self.assertEqual(target["release_state"], "UNDER_VERIFICATION")
        self.assertEqual(candidate["zones"], [])

    def test_geometry_length_mismatch_over_two_percent_is_quarantined(self) -> None:
        """Use certificate callout only, and quarantine a >2% geometry discrepancy."""
        verification, kml, evidence = make_inputs()
        for image in evidence["images"]:
            image["candidate_cert_len_m"] = 1200
        candidate = _build(verification, kml, evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["directions"]["forward"]["gates"]["length"], "QUARANTINE")
        self.assertEqual(target["directions"]["forward"]["release_state"], "QUARANTINED")
        self.assertEqual(candidate["zones"], [])

    def test_c1_and_c2_are_explicit_quarantines(self) -> None:
        """Keep both known source conflicts quarantined without inferring a correction."""
        for road, labels, conflict in (
            ("I-1", ("Жеглица", "Срацимирово"), "KNOWN_CONFLICT_C1"),
            ("A-2", ("Девня", "Игнатиево"), "KNOWN_CONFLICT_C2"),
        ):
            with self.subTest(conflict=conflict):
                verification, kml, evidence = make_inputs(target_road=road, target_labels=labels, conflict=conflict)
                candidate = _build(verification, kml, evidence)
                target = next(item for item in candidate["sections"] if item["section_key"] == "target")
                self.assertEqual(target["release_state"], "QUARANTINED")
                self.assertIn(conflict, target["reasons"])
                self.assertEqual(candidate["zones"], [])

    def test_legacy_zone_requires_both_directions_to_pass(self) -> None:
        """Project only a two-direction, certified, active, evidence-bound section."""
        verification, kml, evidence = make_inputs()
        candidate = _build(verification, kml, evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual([zone["id"] for zone in candidate["zones"]], ["target"], repr(target["directions"]))
        bundle, _, summary = publish_bundle.build_artifacts(candidate)
        self.assertEqual(json.loads(bundle)["zones"][0]["id"], "target")
        self.assertEqual(summary["zone_count"], 1)
        verification, kml, evidence = make_inputs()
        evidence["images"] = [image for image in evidence["images"] if image["direction_key_claim"] != "target:reverse"]
        held = _build(verification, kml, evidence)
        self.assertEqual(held["zones"], [])

    def test_pending_direction_never_becomes_active(self) -> None:
        """Preserve official pending state even if matching certificate evidence exists."""
        verification, kml, evidence = make_inputs()
        target = next(section for section in verification["sections"] if section["section_key"] == "target")
        reverse_key = target["directions"][1]["direction_key"]
        target["directions"][1]["official_status"] = "PENDING_VERIFICATION"
        row = next(row for row in verification["rows"] if row["direction_key"] == reverse_key)
        row["official_status"] = "PENDING_VERIFICATION"
        candidate = _build(verification, kml, evidence)
        section = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(section["directions"]["reverse"]["status"], "PENDING_VERIFICATION")
        self.assertNotEqual(section["directions"]["reverse"]["release_state"], "ACTIVE")
        self.assertEqual(candidate["zones"], [])

    def test_row_section_official_status_conflict_is_quarantined(self) -> None:
        """Do not promote a pending Phase 2 row from a conflicting section summary."""
        verification, kml, evidence = make_inputs()
        target = next(section for section in verification["sections"] if section["section_key"] == "target")
        reverse_key = target["directions"][1]["direction_key"]
        row = next(row for row in verification["rows"] if row["direction_key"] == reverse_key)
        row["official_status"] = "PENDING_VERIFICATION"

        candidate = _build(verification, kml, evidence)
        section = next(item for item in candidate["sections"] if item["section_key"] == "target")
        reverse = section["directions"]["reverse"]
        self.assertEqual(reverse["status"], "PENDING_VERIFICATION")
        self.assertEqual(reverse["release_state"], "QUARANTINED")
        self.assertIn("OFFICIAL_STATUS_CONFLICT", reverse["gate_details"]["reasons"])
        self.assertEqual(candidate["zones"], [])

    def test_ambiguous_or_integer_certificate_evidence_is_held(self) -> None:
        """Require exactly SINGLE_CALLOUT evidence plus an exact direction claim."""
        for status in ("AMBIGUOUS", "UNREADABLE", "INTEGER_REVIEW"):
            with self.subTest(status=status):
                verification, kml, evidence = make_inputs()
                evidence["images"][0]["status"] = status
                candidate = _build(verification, kml, evidence)
                target = next(item for item in candidate["sections"] if item["section_key"] == "target")
                self.assertIsNone(target["directions"]["forward"]["cert_len_m"])
                self.assertNotEqual(target["directions"]["forward"]["release_state"], "ACTIVE")

    def test_endpoint_review_and_quarantine_bands_are_applied(self) -> None:
        """Keep 150–500 m endpoints in review and endpoints over 500 m quarantined."""
        verification, kml, evidence = make_inputs()
        # Shift the target line by approximately 200 m north while preserving road identity.
        offset = 200 / 111195
        shifted = _kml_line(
            "Alpha - Beta", "1",
            [{"lat": 42.0 + offset, "lon": 23.0}, {"lat": 42.01 + offset, "lon": 23.0}],
        )
        original = _kml_line("Alpha - Beta", "1", list(_coordinates(0)))
        candidate = _build(verification, kml.replace(original, shifted), evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["directions"]["forward"]["gates"]["chainage"], "REVIEW")
        far = _kml_line(
            "Alpha - Beta", "1",
            [{"lat": 42.0 + 0.006, "lon": 23.0}, {"lat": 42.01 + 0.006, "lon": 23.0}],
        )
        candidate = _build(verification, kml.replace(original, far), evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["release_state"], "QUARANTINED")
        self.assertEqual(candidate["zones"], [])

    def test_unverified_ria_never_passes(self) -> None:
        """Treat absent RIA alignment as REVIEW, not PASS or ACTIVE."""
        verification, kml, evidence = make_inputs()
        section = next(item for item in verification["sections"] if item["section_key"] == "target")
        section["ria_alignment"] = "UNVERIFIED"
        candidate = _build(verification, kml, evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["directions"]["forward"]["gates"]["ria"], "REVIEW")
        self.assertNotEqual(target["directions"]["forward"]["release_state"], "ACTIVE")

    def test_output_is_deterministic_for_fixed_generation_timestamp(self) -> None:
        """Serialize identical evidence to identical candidate objects and bytes."""
        verification, kml, evidence = make_inputs()
        first = _build(verification, kml, evidence)
        second = _build(copy.deepcopy(verification), str(kml), copy.deepcopy(evidence))
        self.assertEqual(candidate_builder.canonical_json(first), candidate_builder.canonical_json(second))

    def test_cli_dry_run_does_not_write_and_write_refuses_zones_json(self) -> None:
        """Keep the CLI dry by default and forbid overwriting the legacy bundle name."""
        verification, kml, evidence = make_inputs()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            verification_path = root / "verification.json"
            kml_path = root / "candidate.kml"
            evidence_path = root / "certificates.json"
            output_path = root / "candidate-v5.json"
            verification_path.write_text(json.dumps(verification), encoding="utf-8")
            kml_path.write_text(kml, encoding="utf-8")
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = candidate_builder.main([
                    "--verification", str(verification_path), "--kml", str(kml_path),
                    "--certificate-evidence", str(evidence_path), "--output", str(output_path),
                ])
            self.assertEqual(result, 0)
            self.assertFalse(output_path.exists())
            summary = json.loads(stdout.getvalue())
            self.assertFalse(summary["wrote"])
            self.assertEqual(summary["section_count"], 41)
            self.assertEqual(candidate_builder.main([
                "--verification", str(verification_path), "--kml", str(kml_path),
                "--certificate-evidence", str(evidence_path), "--output", str(root / "zones.json"), "--write",
            ]), 2)

    def test_43_sections_86_rows_report_succeeds_with_derived_counts(self) -> None:
        """Accept a 43-section/86-row report and expose counts derived from its lists."""
        verification, kml, evidence = make_inputs(section_count=43)
        candidate = _build(verification, kml, evidence)
        self.assertEqual(candidate["summary"]["row_count"], 86)
        self.assertEqual(candidate["summary"]["section_count"], 43)
        self.assertEqual(candidate["summary"]["direction_count"], 86)
        self.assertEqual(len(candidate["sections"]), 43)
        self.assertEqual(candidate["geometry_inventory"]["line_count"], 43)
        self.assertEqual(candidate["geometry_inventory"]["matched_line_count"], 43)
        self.assertEqual([zone["id"] for zone in candidate["zones"]], ["target"])

    def test_summary_counts_must_match_report_list_lengths(self) -> None:
        """Fail closed when summary counts disagree with the report's actual lists."""
        for field, mismatched_value in (("rows", 81), ("sections", 40)):
            with self.subTest(field=field):
                verification, kml, evidence = make_inputs()
                verification["summary"][field] = mismatched_value
                with self.assertRaisesRegex(candidate_builder.CandidateError, "summary counts differ"):
                    _build(verification, kml, evidence)

    def test_duplicate_section_keys_are_rejected(self) -> None:
        """Reject duplicate section keys without relying on a fixed baseline count."""
        verification, kml, evidence = make_inputs()
        verification["sections"][1]["section_key"] = "target"
        with self.assertRaisesRegex(candidate_builder.CandidateError, "section keys are not unique"):
            _build(verification, kml, evidence)

    def test_section_requires_exactly_two_direction_rows(self) -> None:
        """Reject a section that does not list exactly two direction rows."""
        verification, kml, evidence = make_inputs()
        verification["sections"][0]["directions"].pop()
        with self.assertRaisesRegex(candidate_builder.CandidateError, "exactly two direction rows"):
            _build(verification, kml, evidence)

    def test_section_requires_two_distinct_direction_rows(self) -> None:
        """Reject a section whose two direction entries reference the same row."""
        verification, kml, evidence = make_inputs()
        forward_key = verification["sections"][0]["directions"][0]["direction_key"]
        verification["sections"][0]["directions"][1]["direction_key"] = forward_key
        with self.assertRaisesRegex(candidate_builder.CandidateError, "two distinct direction rows"):
            _build(verification, kml, evidence)

    def test_section_direction_row_from_another_section_is_rejected(self) -> None:
        """Reject a section direction entry that references another section's row."""
        verification, kml, evidence = make_inputs()
        foreign_key = verification["sections"][1]["directions"][0]["direction_key"]
        verification["sections"][0]["directions"][0]["direction_key"] = foreign_key
        with self.assertRaisesRegex(candidate_builder.CandidateError, "from another section"):
            _build(verification, kml, evidence)

    def test_extra_direction_row_owned_by_no_section_is_rejected(self) -> None:
        """Reject an unowned direction row even when summary counts match the lists."""
        verification, kml, evidence = make_inputs()
        extra = copy.deepcopy(verification["rows"][0])
        extra["direction_key"] = "extra:forward"
        verification["rows"].append(extra)
        verification["summary"]["rows"] = len(verification["rows"])
        with self.assertRaisesRegex(candidate_builder.CandidateError, "exactly the two direction rows per section"):
            _build(verification, kml, evidence)

    def test_direction_geometry_evidence_attaches_paired_lines_and_preserves_shared_geometry(self) -> None:
        """Attach each paired direction's own travel-ordered line without changing shared geometry."""
        verification, kml, evidence = make_inputs(target_road="A-2")
        forward_key, reverse_key = _section_direction_keys(verification, "target")
        forward_line = [[42.0, 23.0], [42.005, 23.0], [42.01, 23.0]]
        reverse_line = [[42.01, 23.001], [42.005, 23.001], [42.0, 23.001]]
        direction_evidence = _direction_evidence({
            forward_key: _direction_geometry_entry(forward_line, carriageway="A-2"),
            reverse_key: _direction_geometry_entry(reverse_line, carriageway="A-2L"),
        })
        baseline = _build(verification, kml, evidence)
        candidate = _build(verification, kml, evidence, direction_geometry_evidence=direction_evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        baseline_target = next(item for item in baseline["sections"] if item["section_key"] == "target")
        self.assertEqual(target["geometry"], baseline_target["geometry"])
        self.assertIsNotNone(target["geometry"])
        forward = target["directions"]["forward"]
        reverse = target["directions"]["reverse"]
        self.assertEqual(forward["geometry"]["travel_ordered_polyline"], forward_line)
        self.assertEqual(reverse["geometry"]["travel_ordered_polyline"], reverse_line)
        self.assertEqual(forward["geometry"]["status"], "VERIFIED")
        self.assertEqual(forward["geometry"]["source"], "RIA")
        self.assertEqual(forward["geometry"]["source_carriageway"], "A-2")
        self.assertEqual(reverse["geometry"]["source_carriageway"], "A-2L")
        self.assertEqual(forward["geometry"]["source_snapshot_sha256"], DIRECTION_GEOMETRY_SHA)
        self.assertEqual(
            candidate["source"]["sha256"]["direction_geometry_evidence_sha256"],
            candidate_builder.hashlib.sha256(
                candidate_builder.canonical_json(direction_evidence).encode("utf-8")
            ).hexdigest(),
        )
        for field in ("status", "release_state", "cert_len_m", "cert_url", "cert_sha256", "gates", "direction_key"):
            self.assertEqual(forward[field], baseline_target["directions"]["forward"][field])
            self.assertEqual(reverse[field], baseline_target["directions"]["reverse"][field])
        bundle, _, _ = publish_bundle.build_artifacts(candidate)
        published = next(item for item in json.loads(bundle)["sections"] if item["section_key"] == "target")
        self.assertEqual(published["directions"]["forward"]["geometry"]["travel_ordered_polyline"], forward_line)
        self.assertEqual(published["directions"]["reverse"]["geometry"]["travel_ordered_polyline"], reverse_line)

    def test_non_paired_quarantined_section_uses_verified_direction_geometry(self) -> None:
        """Keep verified RIA direction lines on quarantined non-paired sections."""
        verification, kml, evidence = make_inputs(conflict="KNOWN_CONFLICT_C1")
        forward_key, reverse_key = _section_direction_keys(verification, "target")
        forward_line = [[43.0, 23.0], [43.01, 23.0]]
        reverse_line = [[43.01, 23.001], [43.0, 23.001]]
        direction_evidence = _direction_evidence({
            forward_key: _direction_geometry_entry(forward_line, carriageway="1"),
            reverse_key: _direction_geometry_entry(reverse_line, carriageway="1"),
        })
        candidate = _build(verification, kml, evidence, direction_geometry_evidence=direction_evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        self.assertEqual(target["release_state"], "QUARANTINED")
        self.assertIn("KNOWN_CONFLICT_C1", target["reasons"])
        self.assertEqual(target["directions"]["forward"]["geometry"]["travel_ordered_polyline"], forward_line)
        self.assertEqual(target["directions"]["reverse"]["geometry"]["travel_ordered_polyline"], reverse_line)
        self.assertIn("KNOWN_CONFLICT_C1", target["directions"]["forward"]["gate_details"]["reasons"])

    def test_single_carriageway_direction_geometry_uses_shared_geometry(self) -> None:
        """Use the verified shared line (forward and reversed) for single-carriageway sections."""
        verification, kml, evidence = make_inputs()
        forward_key, reverse_key = _section_direction_keys(verification, "target")
        bogus_forward = [[10.0, 10.0], [10.01, 10.01]]
        bogus_reverse = [[10.01, 10.01], [10.0, 10.0]]
        direction_evidence = _direction_evidence({
            forward_key: _direction_geometry_entry(bogus_forward, carriageway="1"),
            reverse_key: _direction_geometry_entry(bogus_reverse, carriageway="1"),
        })
        candidate = _build(verification, kml, evidence, direction_geometry_evidence=direction_evidence)
        target = next(item for item in candidate["sections"] if item["section_key"] == "target")
        shared_polyline = target["geometry"]["normalized_polyline"]
        forward_geometry = target["directions"]["forward"]["geometry"]
        reverse_geometry = target["directions"]["reverse"]["geometry"]
        self.assertEqual(forward_geometry["travel_ordered_polyline"], shared_polyline)
        self.assertEqual(reverse_geometry["travel_ordered_polyline"], list(reversed(shared_polyline)))
        self.assertEqual(forward_geometry["source"], "SHARED_GEOMETRY")
        self.assertEqual(reverse_geometry["source"], "SHARED_GEOMETRY")
        self.assertEqual(forward_geometry["source_snapshot_sha256"],
                         candidate_builder.hashlib.sha256(kml.encode("utf-8")).hexdigest())
        self.assertAlmostEqual(forward_geometry["geometry_len_m"], target["geometry"]["geometry_len_m"])
        self.assertAlmostEqual(reverse_geometry["geometry_len_m"], target["geometry"]["geometry_len_m"])

    def test_unverified_direction_evidence_is_not_attached(self) -> None:
        """Leave direction geometry absent when provided evidence is not verified."""
        for target_road in ("A-2", "I-1"):
            with self.subTest(target_road=target_road):
                verification, kml, evidence = make_inputs(target_road=target_road)
                forward_key, reverse_key = _section_direction_keys(verification, "target")
                carriageway = "A-2" if target_road == "A-2" else "1"
                line = [[42.0, 23.0], [42.01, 23.0]]
                direction_evidence = _direction_evidence({
                    forward_key: _direction_geometry_entry(line, carriageway=carriageway, status="UNVERIFIED"),
                    reverse_key: _direction_geometry_entry(list(reversed(line)), carriageway=carriageway, status="UNVERIFIED"),
                })
                baseline = _build(verification, kml, evidence)
                candidate = _build(verification, kml, evidence, direction_geometry_evidence=direction_evidence)
                target = next(item for item in candidate["sections"] if item["section_key"] == "target")
                baseline_target = next(item for item in baseline["sections"] if item["section_key"] == "target")
                self.assertNotIn("geometry", target["directions"]["forward"])
                self.assertNotIn("geometry", target["directions"]["reverse"])
                self.assertIn("DIRECTION_GEOMETRY_UNVERIFIED", target["reasons"])
                self.assertEqual(target["release_state"], baseline_target["release_state"])
                self.assertEqual(target["status"], baseline_target["status"])

    def test_incomplete_pairs_and_malformed_direction_evidence_are_rejected(self) -> None:
        """Fail closed on incomplete direction pairs, malformed coordinates, and bad provenance."""
        verification, kml, evidence = make_inputs(target_road="A-2")
        forward_key, reverse_key = _section_direction_keys(verification, "target")
        line = [[42.0, 23.0], [42.01, 23.0]]
        cases = [
            ("incomplete", _direction_evidence({forward_key: _direction_geometry_entry(line)})),
            ("empty_directions", _direction_evidence({})),
            ("out_of_bounds", _direction_evidence({
                forward_key: _direction_geometry_entry([[95.0, 23.0], [42.0, 23.0]]),
                reverse_key: _direction_geometry_entry(line, carriageway="A-2L"),
            })),
            ("malformed_coords", _direction_evidence({
                forward_key: _direction_geometry_entry("not-a-line"),
                reverse_key: _direction_geometry_entry(line, carriageway="A-2L"),
            })),
            ("single_point", _direction_evidence({
                forward_key: _direction_geometry_entry([[42.0, 23.0]]),
                reverse_key: _direction_geometry_entry(line, carriageway="A-2L"),
            })),
            ("bad_sha", _direction_evidence({
                forward_key: _direction_geometry_entry(line),
                reverse_key: _direction_geometry_entry(line, carriageway="A-2L"),
            }, snapshot_sha256="not-a-sha256")),
            ("missing_source", {"schema_version": 1, "directions": {
                forward_key: _direction_geometry_entry(line),
                reverse_key: _direction_geometry_entry(line, carriageway="A-2L"),
            }}),
        ]
        for label, direction_evidence in cases:
            with self.subTest(case=label), self.assertRaises(candidate_builder.CandidateError):
                _build(verification, kml, evidence, direction_geometry_evidence=direction_evidence)

    def test_legacy_candidate_output_is_unchanged_without_direction_geometry_evidence(self) -> None:
        """Keep legacy/v8 output identical when the optional direction geometry input is absent."""
        verification, kml, evidence = make_inputs()
        implicit = _build(verification, kml, evidence)
        explicit = _build(verification, kml, evidence, direction_geometry_evidence=None)
        self.assertEqual(candidate_builder.canonical_json(implicit), candidate_builder.canonical_json(explicit))
        target = next(item for item in implicit["sections"] if item["section_key"] == "target")
        self.assertNotIn("geometry", target["directions"]["forward"])
        self.assertNotIn("geometry", target["directions"]["reverse"])
        self.assertNotIn("direction_geometry_evidence_sha256", implicit["source"]["sha256"])

    def test_live_f0443_f0448_direction_lines_are_separate_and_shared_geometry_is_preserved(self) -> None:
        """Use the real F-0443/F-0448 per-direction RIA lines, never the hopped/opposite shared line."""
        fixture = json.loads((FIXTURES / "direction-geometry-live-f0443-f0448.json").read_text(encoding="utf-8"))
        verification, kml = _live_fixture_inputs(fixture)
        entries = {}
        for record in fixture["sections"]:
            forward, reverse = record["forward"], record["reverse"]
            road_code = record["road_code"]
            entries[forward["direction_key"]] = _direction_geometry_entry(
                record["forward_line"], carriageway=road_code, road_link_ids=[road_code]
            )
            entries[reverse["direction_key"]] = _direction_geometry_entry(
                record["reverse_line"], carriageway=road_code + "L", road_link_ids=[road_code + "L"]
            )
        direction_evidence = _direction_evidence(
            entries,
            snapshot_sha256=fixture["provenance"]["snapshot_sha256"],
            url=fixture["provenance"]["url"],
            retrieved_at=fixture["provenance"]["retrieved_at"],
        )
        candidate = _build(verification, kml, None, direction_geometry_evidence=direction_evidence)
        for record in fixture["sections"]:
            section = next(item for item in candidate["sections"] if item["section_key"] == record["section_key"])
            self.assertEqual(section["geometry"]["normalized_polyline"], record["legacy_shared_polyline"])
            self.assertNotEqual(record["forward_line"], record["reverse_line"])
            self.assertNotEqual(record["forward_line"], record["legacy_shared_polyline"])
            self.assertNotEqual(record["reverse_line"], record["legacy_shared_polyline"])
            self.assertEqual(
                section["directions"]["forward"]["geometry"]["travel_ordered_polyline"],
                record["forward_line"],
            )
            self.assertEqual(
                section["directions"]["reverse"]["geometry"]["travel_ordered_polyline"],
                record["reverse_line"],
            )
            self.assertEqual(
                section["directions"]["forward"]["geometry"]["source_carriageway"],
                record["road_code"],
            )
            self.assertEqual(
                section["directions"]["reverse"]["geometry"]["source_carriageway"],
                record["road_code"] + "L",
            )
        bundle, _, _ = publish_bundle.build_artifacts(candidate, allow_empty_legacy=True)
        published = json.loads(bundle)
        self.assertEqual(published["schema_version"], 1)
        self.assertEqual(len(published["sections"]), 2)

    def test_cli_accepts_optional_direction_geometry_evidence_file(self) -> None:
        """Load optional direction geometry evidence through the CLI and record its digest."""
        verification, kml, evidence = make_inputs(target_road="A-2")
        forward_key, reverse_key = _section_direction_keys(verification, "target")
        line = [[42.0, 23.0], [42.01, 23.0]]
        direction_evidence = _direction_evidence({
            forward_key: _direction_geometry_entry(line),
            reverse_key: _direction_geometry_entry(list(reversed(line)), carriageway="A-2L"),
        })
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            verification_path = root / "verification.json"
            kml_path = root / "candidate.kml"
            evidence_path = root / "certificates.json"
            direction_path = root / "direction-geometry.json"
            output_path = root / "candidate-v6.json"
            verification_path.write_text(json.dumps(verification), encoding="utf-8")
            kml_path.write_text(kml, encoding="utf-8")
            evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
            direction_path.write_text(json.dumps(direction_evidence), encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = candidate_builder.main([
                    "--verification", str(verification_path), "--kml", str(kml_path),
                    "--certificate-evidence", str(evidence_path),
                    "--direction-geometry-evidence", str(direction_path),
                    "--output", str(output_path), "--write",
                ])
            self.assertEqual(result, 0)
            written = json.loads(output_path.read_text(encoding="utf-8"))
            target = next(item for item in written["sections"] if item["section_key"] == "target")
            self.assertEqual(target["directions"]["forward"]["geometry"]["travel_ordered_polyline"], line)
            self.assertEqual(written["source"]["paths"]["direction_geometry_evidence"], str(direction_path))
            self.assertEqual(
                written["source"]["sha256"]["direction_geometry_evidence_sha256"],
                candidate_builder.hashlib.sha256(direction_path.read_bytes()).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()
