"""Tests for the official chainage and RIA endpoint verifier."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from tools.bgtoll_inventory import parse_inventory
from tools.zone_verifier import (
    ChainageIndex,
    build_report,
    evaluate_direction_geometry,
    load_ria_road_links,
    map_road_code,
    validate_direction_geometry_evidence,
    verify_inventory,
)


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "bgtoll-vaprosi-i-otgovori.html"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
DIRECTION_SHA = "f" * 64


def direction_evidence_doc(entries: dict, *, snapshot_sha256: str = DIRECTION_SHA) -> dict:
    """Build a provenance-bearing direction geometry evidence document for verifier tests."""
    return {
        "schema_version": 1,
        "source": {
            "url": "https://example.invalid/roadlinks.gml",
            "snapshot_sha256": snapshot_sha256,
            "retrieved_at": "2026-12-30T21:07:00Z",
        },
        "directions": entries,
    }


def direction_evidence_entry(
    key: str, line: list, *, carriageway: str, status: str = "VERIFIED"
) -> tuple[str, dict]:
    """Build one direction geometry evidence entry."""
    return key, {
        "status": status,
        "travel_ordered_polyline": line,
        "source_road_link_ids": [carriageway],
        "source_carriageway": carriageway,
    }


def straight_line(start_lat: float, end_lat: float, lon: float, points: int = 3) -> list:
    """Interpolate a straight north/south polyline at a fixed longitude."""
    return [
        [start_lat + (end_lat - start_lat) * index / (points - 1), lon]
        for index in range(points)
    ]


def synthetic_report(
    road_code: str = "A-1",
    *,
    span_m: int = 2000,
    declared_span_m: int | None = None,
    low: dict | None = None,
    high: dict | None = None,
    section_key: str = "section-syn",
) -> dict:
    """Build a minimal verification report for one section with forward/reverse rows."""
    start_lat = 42.0
    end_lat = 42.0 + span_m / 111_194.9
    base_lon = 23.0 if road_code not in {"A-1", "A-2", "A-3", "A-4", "A-6"} else 23.0002
    low = low or {"lat": start_lat, "lon": base_lon}
    high = high or {"lat": end_lat, "lon": base_lon}
    forward_key, reverse_key = f"{section_key}:forward", f"{section_key}:reverse"
    span_value = declared_span_m if declared_span_m is not None else span_m
    sections = [{
        "section_key": section_key,
        "road_code": road_code,
        "declared_span_m": span_value,
        "directions": [
            {
                "direction_key": forward_key,
                "start_chainage_m": 0,
                "end_chainage_m": span_value,
                "start_label": "Alpha",
                "end_label": "Beta",
            },
            {
                "direction_key": reverse_key,
                "start_chainage_m": span_value,
                "end_chainage_m": 0,
                "start_label": "Beta",
                "end_label": "Alpha",
            },
        ],
    }]
    rows = [
        {
            "direction_key": forward_key,
            "section_key": section_key,
            "mapped_coordinates": {"start": low, "end": high},
        },
        {
            "direction_key": reverse_key,
            "section_key": section_key,
            "mapped_coordinates": {"start": high, "end": low},
        },
    ]
    return {"summary": {"rows": 2, "sections": 1}, "rows": rows, "sections": sections}


def paired_fixture() -> tuple[dict, dict, dict]:
    """Return report, RIA links, and valid evidence for a synthetic paired A-1 section."""
    report = synthetic_report()
    line_length = 2000.0 / 111_194.9
    forward_line = straight_line(42.0, 42.0 + line_length, 23.0002)
    reverse_line = straight_line(42.0 + line_length, 42.0, 23.0)
    links = {"A-1": [tuple(tuple(point) for point in forward_line)],
             "A-1L": [tuple(tuple(point) for point in reverse_line)]}
    forward_key, reverse_key = "section-syn:forward", "section-syn:reverse"
    evidence = direction_evidence_doc(dict([
        direction_evidence_entry(forward_key, forward_line, carriageway="A-1"),
        direction_evidence_entry(reverse_key, reverse_line, carriageway="A-1L"),
    ]))
    return report, links, evidence


def _violation_codes(result: dict) -> set[str]:
    """Return the set of violation codes from an evaluation report."""
    return {item["code"] for item in result["violations"]}


def paired_inventory(road: str = "I-1", start: str = "Alpha (км 0+000)", end: str = "Beta (км 1+000)") -> dict:
    """Return a minimal Phase 1 inventory containing two opposite directions."""
    source = f"""<!doctype html><html><body>
<h3>Сертифицирани отсечки за средна скорост:</h3>
<table><tr><th>Път</th><th>Начална точка</th><th>Крайна точка</th><th>Карта (изображение)</th></tr>
<tr><td>{road}</td><td>{start}</td><td>{end}</td><td></td></tr>
<tr><td>{road}</td><td>{end}</td><td>{start}</td><td></td></tr></table>
<h3>Отсечки, за които предстои последваща метрологична проверка:</h3>
<table><tr><th>Път</th><th>Начална точка</th><th>Крайна точка</th><th>Карта (изображение)</th></tr>
<tr><td>III-8407</td><td>Gamma (км 0+000)</td><td>Delta (км 1+000)</td><td></td></tr></table>
</body></html>"""
    parsed = parse_inventory(source)
    selected_rows = [row for row in parsed["rows"] if row["road_label"] == road]
    selected_keys = {row["section_key"] for row in selected_rows}
    return {"rows": selected_rows, "sections": [section for section in parsed["sections"] if section["section_key"] in selected_keys]}


def ria_xml(local_id: str, coordinates: tuple[tuple[float, float], ...]) -> str:
    """Serialize a tiny RIA RoadLink with EPSG:4258 latitude/longitude pairs."""
    positions = " ".join(f"{lat} {lon}" for lat, lon in coordinates)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
 xmlns:tn-ro="http://inspire.ec.europa.eu/schemas/tn-ro/4.0"
 xmlns:net="http://inspire.ec.europa.eu/schemas/net/4.0"
 xmlns:base="http://inspire.ec.europa.eu/schemas/base/3.3"
 xmlns:gml="http://www.opengis.net/gml/3.2">
 <wfs:member><tn-ro:RoadLink><net:inspireId><base:Identifier>
  <base:localId>{local_id}</base:localId>
 </base:Identifier></net:inspireId><net:centrelineGeometry>
  <gml:LineString srsName="http://www.opengis.net/def/crs/EPSG/0/4258" srsDimension="2">
   <gml:posList>{positions}</gml:posList>
  </gml:LineString></net:centrelineGeometry></tn-ro:RoadLink></wfs:member>
</wfs:FeatureCollection>"""


class RoadCodeTests(unittest.TestCase):
    """Check every supported official road label form and fail-closed unknowns."""

    def test_all_twelve_supported_road_label_mappings(self) -> None:
        """Map motorway labels and all three numbered-road forms to API RoadID."""
        expected = {
            'АМ "Тракия"': "A-1",
            'АМ "Хемус"': "A-2",
            'АМ "Струма"': "A-3",
            'АМ "Марица"': "A-4",
            'АМ "Черно море"': "A-5",
            'АМ "Европа" (Северна скоростна тангента)': "A-6",
            "I-1": "1",
            "I-9": "9",
            "II-21": "21",
            "II-99": "99",
            "III-8407": "8407",
            "III-1000": "1000",
        }
        for label, code in expected.items():
            with self.subTest(label=label):
                self.assertEqual(map_road_code(label), code)

    def test_unknown_or_malformed_labels_are_not_guessed(self) -> None:
        """Reject unsupported formatting and road classes rather than infer IDs."""
        for label in ("I-10", "II-1", "III-123", "IV-1234", 'АМ "Европа"'):
            with self.subTest(label=label):
                self.assertIsNone(map_road_code(label))


class ChainageIndexTests(unittest.TestCase):
    """Exercise validated chainage records, interpolation, and ambiguity guards."""

    def setUp(self) -> None:
        """Create a two-point road whose interpolation is easy to audit."""
        self.index = ChainageIndex([
            ["1", 0, 42.0, 23.0],
            ["1", 1000, 42.01, 23.0],
        ])

    def test_exact_known_point_is_returned_without_extrapolation(self) -> None:
        """Return exact source coordinates and a zero residual at a known marker."""
        result = self.index.interpolate("1", 1000)
        self.assertEqual(result["status"], "CHAINAGE_OK")
        self.assertEqual(result["coordinates"], {"lat": 42.01, "lon": 23.0})
        self.assertEqual(result["bracketing_km_m"], [1000, 1000])
        self.assertEqual(result["residual_m"], 0)

    def test_between_markers_is_linearly_interpolated_with_audit_bracket(self) -> None:
        """Interpolate between bracketing points and report fraction/residual."""
        result = self.index.interpolate("1", 250)
        self.assertEqual(result["status"], "CHAINAGE_OK")
        self.assertAlmostEqual(result["coordinates"]["lat"], 42.0025)
        self.assertAlmostEqual(result["coordinates"]["lon"], 23.0)
        self.assertEqual(result["bracketing_km_m"], [0, 1000])
        self.assertEqual(result["fraction"], 0.25)
        self.assertEqual(result["residual_m"], 250)

    def test_outside_road_coverage_is_unverified(self) -> None:
        """Never extrapolate before the first or beyond the last known road marker."""
        for km_m in (-1, 1001):
            with self.subTest(km_m=km_m):
                self.assertEqual(self.index.interpolate("1", km_m)["status"], "CHAINAGE_UNVERIFIED")

    def test_identical_duplicate_records_are_deduplicated(self) -> None:
        """Accept repeated identical records as one source marker."""
        index = ChainageIndex([["1", 0, 42.0, 23.0], ["1", 0, 42.0, 23.0]])
        self.assertEqual(index.interpolate("1", 0)["status"], "CHAINAGE_OK")
        self.assertEqual(len(index.points["1"]), 1)

    def test_conflicting_coordinates_at_one_marker_are_ambiguous(self) -> None:
        """Refuse to choose between distinct coordinates for the same road and km."""
        index = ChainageIndex([
            ["1", 0, 42.0, 23.0], ["1", 1000, 42.01, 23.0],
            ["1", 1000, 42.02, 23.0], ["1", 2000, 42.03, 23.0],
        ])
        self.assertEqual(index.interpolate("1", 1000)["status"], "CHAINAGE_AMBIGUOUS")
        self.assertEqual(index.interpolate("1", 1500)["status"], "CHAINAGE_AMBIGUOUS")
        self.assertEqual(index.interpolate("1", 0)["status"], "CHAINAGE_OK")

    def test_implausibly_wide_bracket_is_a_gap(self) -> None:
        """Do not interpolate over a sparse gap beyond the documented limit."""
        index = ChainageIndex([["1", 0, 42.0, 23.0], ["1", 3000, 42.03, 23.0]])
        self.assertEqual(index.interpolate("1", 1500)["status"], "CHAINAGE_GAP")

    def test_invalid_records_are_rejected(self) -> None:
        """Reject malformed and out-of-range point records at load time."""
        for record in (["1", 0, 91, 23], ["1", -1, 42, 23], ["", 0, 42, 23], ["1", 0, math.nan, 23]):
            with self.subTest(record=record):
                with self.assertRaises(ValueError):
                    ChainageIndex([record])


class InventoryVerificationTests(unittest.TestCase):
    """Validate the archived official inventory and its section-level result."""

    @classmethod
    def setUpClass(cls) -> None:
        """Parse the reviewed snapshot and load its official chainage points once."""
        cls.inventory = parse_inventory(ARCHIVE.read_bytes())
        cls.chainage = ChainageIndex.from_file(ROOT / "data" / "reference" / "km_points.json")
        cls.result = verify_inventory(cls.inventory, cls.chainage)

    def test_archived_snapshot_has_expected_mapping_and_coverage_counts(self) -> None:
        """Retain the measured 82/41/78/4/39/2 coverage without offset fixes."""
        summary = self.result["summary"]
        self.assertEqual((summary["rows"], summary["sections"]), (82, 41))
        self.assertEqual((summary["mapped_rows"], summary["unresolved_rows"]), (78, 4))
        self.assertEqual((summary["chainage_ok_sections"], summary["chainage_unverified_sections"]), (39, 2))
        self.assertEqual(sum(row["status"] == "CHAINAGE_OK" for row in self.result["rows"]), 78)
        unresolved = [row for row in self.result["rows"] if row["status"] != "CHAINAGE_OK"]
        self.assertEqual(len(unresolved), 4)
        self.assertTrue(all(row["status"] == "CHAINAGE_UNVERIFIED" for row in unresolved))

    def test_c1_and_c2_are_explicit_quarantines(self) -> None:
        """Carry both known disputes as named quarantine reasons without resolving them."""
        sections = self.result["sections"]
        c1 = [section for section in sections if "KNOWN_CONFLICT_C1" in section["reasons"]]
        c2 = [section for section in sections if "KNOWN_CONFLICT_C2" in section["reasons"]]
        self.assertEqual(len(c1), 1)
        self.assertEqual(len(c2), 1)
        self.assertEqual(c1[0]["status"], "QUARANTINE")
        self.assertEqual(c2[0]["status"], "QUARANTINE")

    def test_absent_ria_keeps_all_non_quarantined_sections_in_review(self) -> None:
        """Missing optional RIA evidence is explicitly unverified and never a PASS."""
        self.assertTrue(all(section["ria_alignment"] == "UNVERIFIED" for section in self.result["sections"]))
        self.assertTrue(all(section["status"] != "PASS" for section in self.result["sections"]))
        self.assertTrue(all(
            "RIA_ALIGNMENT" in section["requires"]
            for section in self.result["sections"]
            if section["status"] == "REVIEW" and section["chainage_status"] == "CHAINAGE_OK"
        ))
        self.assertEqual(self.result["summary"]["review_sections"], 39)
        self.assertEqual(self.result["summary"]["quarantine_sections"], 2)

    def test_bad_ria_file_keeps_every_section_unverified(self) -> None:
        """Treat malformed optional GML as unverified rather than accepting a pass."""
        with tempfile.TemporaryDirectory() as directory:
            bad_gml = Path(directory) / "broken.gml"
            bad_gml.write_text("<not-closed>", encoding="utf-8")
            report = build_report(ARCHIVE, ROOT / "data" / "reference" / "km_points.json", bad_gml)
        self.assertIsNotNone(report["ria_error"])
        self.assertTrue(all(section["ria_alignment"] == "UNVERIFIED" for section in report["sections"]))
        self.assertTrue(all(section["status"] != "PASS" for section in report["sections"]))

    def test_empty_parsed_ria_collection_reports_road_not_found(self) -> None:
        """Treat a valid but empty RoadLink collection as a missing road reference."""
        inventory = paired_inventory()
        chainage = ChainageIndex([["1", 0, 42.0, 23.0], ["1", 1000, 42.01, 23.0]])
        result = verify_inventory(inventory, chainage, ria_links={})
        self.assertEqual(result["sections"][0]["ria_alignment"], "ROAD_NOT_FOUND")
        self.assertIn("RIA_ROAD_NOT_FOUND", result["sections"][0]["reasons"])

    def test_rows_preserve_source_labels_chainage_and_mapped_coordinates(self) -> None:
        """Expose source raw text unchanged alongside coordinates and source brackets."""
        original = self.inventory["rows"][0]
        verified = next(row for row in self.result["rows"] if row["direction_key"] == original["direction_key"])
        self.assertEqual(verified["raw_labels"]["road"], original["road_raw"])
        self.assertEqual(verified["raw_labels"]["start"], original["start_raw"])
        self.assertEqual(verified["chainage_m"]["start"], original["start_chainage_m"])
        if verified["status"] == "CHAINAGE_OK":
            self.assertIsNotNone(verified["mapped_coordinates"]["start"])
            self.assertIn("bracketing_km_m", verified["endpoint_audit"]["start"])

    def test_direction_span_mismatch_is_flagged(self) -> None:
        """Flag reciprocal named endpoints whose declared spans differ by more than 2 m."""
        inventory = paired_inventory()
        section_key = inventory["rows"][0]["section_key"]
        inventory["rows"][0]["end_chainage_m"] += 3
        chainage = ChainageIndex([["1", 0, 42, 23], ["1", 1000, 42.01, 23]])
        result = verify_inventory(inventory, chainage)
        section = next(item for item in result["sections"] if item["section_key"] == section_key)
        self.assertIn("DIRECTION_MISMATCH", section["reasons"])
        self.assertEqual(section["status"], "REVIEW")


class RiaAlignmentTests(unittest.TestCase):
    """Exercise standard-library GML parsing and the endpoint alignment threshold."""

    def verify_with_gml(self, coordinates: tuple[tuple[float, float], ...], local_id: str = "I-1") -> dict:
        """Parse a temporary synthetic RoadLink and verify its two BGTOLL directions."""
        inventory = paired_inventory()
        chainage = ChainageIndex([["1", 0, 42.0, 23.0], ["1", 1000, 42.01, 23.0]])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roadlinks.gml"
            path.write_text(ria_xml(local_id, coordinates), encoding="utf-8")
            links = load_ria_road_links(path)
        return verify_inventory(inventory, chainage, ria_links=links)

    def test_synthetic_gml_aligned_centerline_passes_ria_gate(self) -> None:
        """Match the RoadLink by road code and measure both endpoint distances."""
        result = self.verify_with_gml(((42.0, 23.0), (42.005, 23.0), (42.01, 23.0)))
        section = result["sections"][0]
        self.assertEqual(section["ria_alignment"], "OK")
        self.assertLessEqual(section["ria_median_distance_m"], 1)
        self.assertEqual(section["status"], "PASS")
        self.assertEqual(section["requires"], [])

    def test_committed_synthetic_gml_fixture_is_parsed(self) -> None:
        """Parse a small checked-in GML fixture without network access."""
        links = load_ria_road_links(ROOT / "tests" / "fixtures" / "roadlinks-aligned.gml")
        self.assertIn("I-1", links)
        self.assertEqual(len(links["I-1"]), 1)
        self.assertEqual(len(links["I-1"][0]), 3)

    def test_synthetic_gml_matches_inspire_road_name_suffix(self) -> None:
        """Match canonical road code prefixes in INSPIRE IDs that include metadata suffixes."""
        result = self.verify_with_gml(((42.0, 23.0), (42.01, 23.0)), "I-1 (E-79)")
        self.assertEqual(result["sections"][0]["ria_alignment"], "OK")
        self.assertEqual(result["sections"][0]["ria_road_link_ids"], ["I-1 (E-79)"])

    def test_synthetic_gml_decimal_comma_positions_are_parsed(self) -> None:
        """Normalize the live RIA snapshot's decimal commas inside posList coordinates."""
        xml = ria_xml("I-1", ((42.0, 23.0), (42.01, 23.0))).replace(
            "42.0 23.0 42.01 23.0", "42,0 23,0 42,01 23,0"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roadlinks.gml"
            path.write_text(xml, encoding="utf-8")
            links = load_ria_road_links(path)
        self.assertEqual(links["I-1"], [((42.0, 23.0), (42.01, 23.0))])

    def test_synthetic_gml_does_not_match_road_code_prefix_collision(self) -> None:
        """Reject a similarly named local link with an extra road-class suffix."""
        result = self.verify_with_gml(((42.0, 23.0), (42.01, 23.0)), "I-1L нов")
        self.assertEqual(result["sections"][0]["ria_alignment"], "ROAD_NOT_FOUND")
        self.assertEqual(result["sections"][0]["ria_road_link_ids"], [])

    def test_synthetic_gml_mismatch_and_missing_road_are_reviewed(self) -> None:
        """Reject a distant centerline and explicitly distinguish a missing road link."""
        far = self.verify_with_gml(((42.2, 23.2), (42.21, 23.2)))
        self.assertEqual(far["sections"][0]["ria_alignment"], "MISMATCH")
        self.assertEqual(far["sections"][0]["status"], "REVIEW")

        inventory = paired_inventory()
        chainage = ChainageIndex([["1", 0, 42.0, 23.0], ["1", 1000, 42.01, 23.0]])
        result = verify_inventory(inventory, chainage, ria_links={})
        self.assertEqual(result["sections"][0]["ria_alignment"], "ROAD_NOT_FOUND")
        self.assertIn("RIA_ROAD_NOT_FOUND", result["sections"][0]["reasons"])


class DirectionGeometryVerifierTests(unittest.TestCase):
    """Validate per-direction RIA geometry gates and v8 absence compatibility."""

    def load_live_record(self, section_key: str) -> dict:
        """Load one real-section record from the committed F-0443/F-0448 fixture."""
        fixture = json.loads((FIXTURES / "direction-geometry-live-f0443-f0448.json").read_text(encoding="utf-8"))
        return next(item for item in fixture["sections"] if item["section_key"] == section_key)

    def live_fixture_parts(self, record: dict) -> tuple[dict, dict, dict]:
        """Build report, RIA links, and evidence template for one live fixture section."""
        forward, reverse = record["forward"], record["reverse"]
        low, high = record["mapped_coordinates"]["low"], record["mapped_coordinates"]["high"]
        section_key = record["section_key"]
        report = {
            "summary": {"rows": 2, "sections": 1},
            "sections": [{
                "section_key": section_key,
                "road_code": record["road_code"],
                "declared_span_m": record["declared_span_m"],
                "directions": [
                    {
                        "direction_key": forward["direction_key"],
                        "start_chainage_m": forward["start_chainage_m"],
                        "end_chainage_m": forward["end_chainage_m"],
                    },
                    {
                        "direction_key": reverse["direction_key"],
                        "start_chainage_m": reverse["start_chainage_m"],
                        "end_chainage_m": reverse["end_chainage_m"],
                    },
                ],
            }],
            "rows": [
                {"direction_key": forward["direction_key"], "section_key": section_key,
                 "mapped_coordinates": {"start": low, "end": high}},
                {"direction_key": reverse["direction_key"], "section_key": section_key,
                 "mapped_coordinates": {"start": high, "end": low}},
            ],
        }
        links = {
            record["road_code"]: [tuple(tuple(point) for point in record["forward_line"])],
            record["road_code"] + "L": [tuple(tuple(point) for point in record["reverse_line"])],
        }
        return report, links, {
            forward["direction_key"]: direction_evidence_entry(
                forward["direction_key"], record["forward_line"], carriageway=record["road_code"]
            )[1],
            reverse["direction_key"]: direction_evidence_entry(
                reverse["direction_key"], record["reverse_line"], carriageway=record["road_code"] + "L"
            )[1],
        }

    def test_valid_paired_direction_geometry_passes_all_gates(self) -> None:
        """Accept paired A-n/A-nL lines on the correct carriageway with zero lateral and side errors."""
        report, links, evidence = paired_fixture()
        result = evaluate_direction_geometry(report, evidence, links)
        self.assertTrue(result["valid"], result["violations"])
        self.assertEqual(result["summary"]["violations"], 0)
        self.assertEqual(result["summary"]["side_violations"], 0)
        section = result["sections"]["section-syn"]
        self.assertTrue(section["paired"])
        forward = section["directions"]["forward"]
        reverse = section["directions"]["reverse"]
        self.assertLessEqual(forward["median_lateral_m"], 0.2)
        self.assertLessEqual(forward["max_lateral_m"], 2.5)
        self.assertLess(section["side_dot_m"], 0.0)
        self.assertAlmostEqual(forward["geometry_len_m"], 2000.0, delta=5.0)
        self.assertAlmostEqual(reverse["geometry_len_m"], 2000.0, delta=5.0)
        validated = validate_direction_geometry_evidence(report, evidence, links)
        self.assertTrue(validated["valid"])

    def test_v8_without_direction_fields_remains_valid_but_inapplicable(self) -> None:
        """Treat absent direction geometry evidence as legacy/v8-compatible, not a failure."""
        report, links, _ = paired_fixture()
        result = evaluate_direction_geometry(report, None, links)
        self.assertTrue(result["valid"])
        self.assertFalse(result["applicable"])
        self.assertEqual(result["violations"], [])
        validated = validate_direction_geometry_evidence(report, None, links)
        self.assertFalse(validated["applicable"])

    def test_missing_unverified_malformed_and_incomplete_evidence_fail(self) -> None:
        """Fail on missing/unverified evidence, malformed coordinates, incomplete pairs and bad provenance."""
        report, links, evidence = paired_fixture()
        forward_key, reverse_key = "section-syn:forward", "section-syn:reverse"
        forward_line = evidence["directions"][forward_key]["travel_ordered_polyline"]
        reverse_line = evidence["directions"][reverse_key]["travel_ordered_polyline"]
        cases = [
            ("missing", direction_evidence_doc({forward_key: evidence["directions"][forward_key]}),
             "MISSING_DIRECTION_GEOMETRY_EVIDENCE"),
            ("unverified", direction_evidence_doc({
                forward_key: direction_evidence_entry(forward_key, forward_line, carriageway="A-1", status="UNVERIFIED")[1],
                reverse_key: evidence["directions"][reverse_key],
            }), "UNVERIFIED_DIRECTION_GEOMETRY"),
            ("malformed", direction_evidence_doc({
                forward_key: direction_evidence_entry(forward_key, [[95.0, 23.0], [42.0, 23.0]], carriageway="A-1")[1],
                reverse_key: evidence["directions"][reverse_key],
            }), "MALFORMED_DIRECTION_COORDINATES"),
            ("bad_sha", direction_evidence_doc(evidence["directions"], snapshot_sha256="bad"),
             "EVIDENCE_PROVENANCE_INVALID"),
            ("missing_provenance", {"schema_version": 1, "directions": evidence["directions"]},
             "EVIDENCE_PROVENANCE_INVALID"),
        ]
        for label, candidate_evidence, expected_code in cases:
            with self.subTest(case=label):
                result = evaluate_direction_geometry(report, candidate_evidence, links)
                self.assertFalse(result["valid"])
                self.assertIn(expected_code, _violation_codes(result))
                with self.assertRaises(ValueError):
                    validate_direction_geometry_evidence(report, candidate_evidence, links)
        result = evaluate_direction_geometry(report, evidence, None)
        self.assertFalse(result["valid"])
        self.assertIn("RIA_EVIDENCE_MISSING", _violation_codes(result))

    def test_f0443_shared_line_hopping_carriageways_is_rejected_and_per_direction_lines_pass(self) -> None:
        """Reproduce F-0443 red on the hopped shared line, then green on separate A-1/A-1L lines."""
        record = self.load_live_record("section-8c8c52d0fb1588fd54e2")
        report, links, entries = self.live_fixture_parts(record)
        forward_key = record["forward"]["direction_key"]
        reverse_key = record["reverse"]["direction_key"]
        hopped = dict(entries)
        hopped[forward_key] = direction_evidence_entry(
            forward_key, record["legacy_shared_polyline"], carriageway="A-1"
        )[1]
        red = evaluate_direction_geometry(report, direction_evidence_doc(hopped), links)
        self.assertFalse(red["valid"])
        self.assertIn("CARRIAGEWAY_SWITCH", _violation_codes(red))
        green = evaluate_direction_geometry(report, direction_evidence_doc(entries), links)
        self.assertTrue(green["valid"], green["violations"])
        self.assertEqual(green["summary"]["side_violations"], 0)

    def test_short_carriageway_deviation_under_150m_is_ignored_for_switch_gate(self) -> None:
        """Ignore carriageway noise runs shorter than 150 m rather than flagging a switch."""
        report, links, evidence = paired_fixture()
        forward_key = "section-syn:forward"
        reverse_line = evidence["directions"]["section-syn:reverse"]["travel_ordered_polyline"]
        delta = 2000.0 / 111_194.9
        line = [
            [42.0, 23.0002],
            [42.0 + delta * 0.4, 23.0002],
            [42.0 + delta * 0.4, 23.0],
            [42.0 + delta * 0.45, 23.0],
            [42.0 + delta * 0.45, 23.0002],
            [42.0 + delta, 23.0002],
        ]
        evidence["directions"][forward_key] = direction_evidence_entry(
            forward_key, line, carriageway="A-1"
        )[1]
        result = evaluate_direction_geometry(report, evidence, links)
        self.assertNotIn("CARRIAGEWAY_SWITCH", _violation_codes(result))

    def test_f0448_forward_on_a3l_is_rejected_and_per_direction_lines_pass(self) -> None:
        """Reproduce F-0448 red when the forward line sits on A-3L, then green with A-3/A-3L lines."""
        record = self.load_live_record("section-cfa194d49715190d1f97")
        report, links, entries = self.live_fixture_parts(record)
        forward_key = record["forward"]["direction_key"]
        wrong = dict(entries)
        wrong[forward_key] = direction_evidence_entry(
            forward_key, record["legacy_shared_polyline"], carriageway="A-3"
        )[1]
        red = evaluate_direction_geometry(report, direction_evidence_doc(wrong), links)
        self.assertFalse(red["valid"])
        self.assertIn("WRONG_CARRIAGEWAY", _violation_codes(red))
        green = evaluate_direction_geometry(report, direction_evidence_doc(entries), links)
        self.assertTrue(green["valid"], green["violations"])

    def test_lateral_median_and_max_limits(self) -> None:
        """Accept lateral <=0.2 m median and <=2.5 m max; reject values above either threshold."""
        for offset_m, expected_code in ((0.15, None), (0.4, "LATERAL_MEDIAN_EXCEEDED"), (3.0, "LATERAL_MAX_EXCEEDED")):
            with self.subTest(offset_m=offset_m):
                report, links, evidence = paired_fixture()
                forward_key = "section-syn:forward"
                line = [list(point) for point in evidence["directions"][forward_key]["travel_ordered_polyline"]]
                long_delta = offset_m / (111_320.0 * math.cos(math.radians(42.0)))
                for point in line:
                    point[1] += long_delta
                evidence["directions"][forward_key] = direction_evidence_entry(
                    forward_key, line, carriageway="A-1"
                )[1]
                result = evaluate_direction_geometry(report, evidence, links)
                if expected_code is None:
                    self.assertTrue(result["valid"], result["violations"])
                else:
                    self.assertIn(expected_code, _violation_codes(result))
                forward = result["sections"]["section-syn"]["directions"]["forward"]
                self.assertAlmostEqual(forward["median_lateral_m"], offset_m, delta=0.05)

    def test_c1_quarantine_keeps_verified_line_and_records_declared_length_conflict(self) -> None:
        """Keep C1 geometry eligible while preserving the explicit quarantine conflict."""
        report = synthetic_report(
            "1", span_m=7500, declared_span_m=11266,
            section_key="section-8b27d9c66a59f094f958",
        )
        section = report["sections"][0]
        section["directions"][0].update({"start_label": "Жеглица (км 23+485)", "end_label": "Срацимирово (км 34+751)"})
        section["directions"][1].update({"start_label": "Срацимирово (км 34+751)", "end_label": "Жеглица (км 23+485)"})
        for row in report["rows"]:
            row["raw_labels"] = {"start": "Жеглица", "end": "Срацимирово"}
            row["road_code"] = "1"
        line = straight_line(42.0, 42.0 + 7500 / 111_194.9, 23.0002)
        reverse_line = list(reversed(line))
        links = {"I-1": [tuple(tuple(point) for point in line)]}
        evidence = direction_evidence_doc(dict([
            direction_evidence_entry("section-8b27d9c66a59f094f958:forward", line, carriageway="I-1"),
            direction_evidence_entry("section-8b27d9c66a59f094f958:reverse", reverse_line, carriageway="I-1"),
        ]))
        result = evaluate_direction_geometry(report, evidence, links)
        self.assertTrue(result["valid"], result["violations"])
        self.assertEqual(result["summary"]["directions"], 2)
        self.assertAlmostEqual(result["sections"][section["section_key"]]["directions"]["forward"]["geometry_len_m"], 7500, delta=2)
        self.assertAlmostEqual(result["sections"][section["section_key"]]["directions"]["reverse"]["geometry_len_m"], 7500, delta=2)
        self.assertEqual(result["sections"][section["section_key"]]["status"], "QUARANTINE")
        self.assertEqual(result["sections"][section["section_key"]]["length_conflict"], "KNOWN_CONFLICT_C1")
        self.assertTrue(result["sections"][section["section_key"]]["skip_declared_length_gate"])

    def test_declared_length_over_one_km_must_be_within_five_percent(self) -> None:
        """Gate declared spans over 1 km at +/-5% and skip shorter spans."""
        report, links, evidence = paired_fixture()
        within = evaluate_direction_geometry(
            synthetic_report(declared_span_m=2050), evidence, links
        )
        self.assertNotIn("DIRECTION_LENGTH_OUT_OF_TOLERANCE", _violation_codes(within))
        outside = evaluate_direction_geometry(
            synthetic_report(declared_span_m=2300), evidence, links
        )
        self.assertIn("DIRECTION_LENGTH_OUT_OF_TOLERANCE", _violation_codes(outside))
        short_report = synthetic_report(span_m=900, declared_span_m=900)
        short_links = {"A-1": [tuple(tuple(p) for p in straight_line(42.0, 42.0 + 900 / 111_194.9, 23.0002))],
                       "A-1L": [tuple(tuple(p) for p in straight_line(42.0 + 900 / 111_194.9, 42.0, 23.0))]}
        short_evidence = direction_evidence_doc(dict([
            direction_evidence_entry("section-syn:forward",
                                     straight_line(42.0, 42.0 + 900 / 111_194.9, 23.0002), carriageway="A-1"),
            direction_evidence_entry("section-syn:reverse",
                                     straight_line(42.0 + 900 / 111_194.9, 42.0, 23.0), carriageway="A-1L"),
        ]))
        short = evaluate_direction_geometry(short_report, short_evidence, short_links)
        self.assertNotIn("DIRECTION_LENGTH_OUT_OF_TOLERANCE", _violation_codes(short))

    def test_repeated_edges_and_turns_over_150_degrees_reject_loop_but_clean_single_line_passes(self) -> None:
        """Reject a moravitsa-style out-and-back loop; accept a clean single-carriageway line."""
        report = synthetic_report("4", span_m=4000, declared_span_m=4000, section_key="section-i4")
        clean_line = straight_line(42.0, 42.0 + 4000 / 111_194.9, 23.0, points=5)
        loop_line = [
            [42.0, 23.0],
            [42.0 + 1000 / 111_194.9, 23.0],
            [42.0 + 2000 / 111_194.9, 23.0],
            [42.0 + 1000 / 111_194.9, 23.0],
            [42.0, 23.0],
            [42.0 + 1000 / 111_194.9, 23.0],
            [42.0 + 2000 / 111_194.9, 23.0],
            [42.0 + 3000 / 111_194.9, 23.0],
            [42.0 + 4000 / 111_194.9, 23.0],
        ]
        links = {"I-4": [tuple(tuple(point) for point in clean_line)]}
        clean_evidence = direction_evidence_doc(dict([
            direction_evidence_entry("section-i4:forward", clean_line, carriageway="I-4"),
            direction_evidence_entry("section-i4:reverse", list(reversed(clean_line)), carriageway="I-4"),
        ]))
        green = evaluate_direction_geometry(report, clean_evidence, links)
        self.assertTrue(green["valid"], green["violations"])
        self.assertFalse(green["sections"]["section-i4"]["paired"])
        loop_evidence = direction_evidence_doc(dict([
            direction_evidence_entry("section-i4:forward", loop_line, carriageway="I-4"),
            direction_evidence_entry("section-i4:reverse", list(reversed(loop_line)), carriageway="I-4"),
        ]))
        red = evaluate_direction_geometry(report, loop_evidence, links)
        self.assertFalse(red["valid"])
        codes = _violation_codes(red)
        self.assertIn("REPEATED_EDGE", codes)
        self.assertIn("TURN_EXCEEDS_150", codes)

    def test_reversed_travel_order_fails_heading_travel_gate(self) -> None:
        """Reject a direction line whose start/end are swapped relative to its official row."""
        report, links, evidence = paired_fixture()
        forward_key = "section-syn:forward"
        forward_line = evidence["directions"][forward_key]["travel_ordered_polyline"]
        evidence["directions"][forward_key] = direction_evidence_entry(
            forward_key, list(reversed(forward_line)), carriageway="A-1"
        )[1]
        result = evaluate_direction_geometry(report, evidence, links)
        self.assertFalse(result["valid"])
        self.assertIn("DIRECTION_TRAVEL_ORDER", _violation_codes(result))


if __name__ == "__main__":
    unittest.main()
