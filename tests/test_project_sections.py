"""Tests for app-zone projection from section candidates."""

import unittest

from tools.project_sections import project


class ProjectSectionsTests(unittest.TestCase):
    """Verify app-compatible projection with shared and direction-only geometry."""

    def test_no_shared_line_uses_forward_geometry_and_candidate_limits(self) -> None:
        """Fallback zones retain the KML category limits from candidate records."""
        forward_line = [[42.0, 23.0], [42.01, 23.0]]
        candidate = {
            "sections": [{
                "section_key": "no-shared",
                "road": "A-1",
                "name_bg": "Start – End",
                "span_m": 1500,
                "geometry": {
                    "normalized_polyline": None,
                    "limit_by_category": {},
                },
                "directions": {
                    "forward": {
                        "span_m": 1500,
                        "geometry": {
                            "status": "VERIFIED",
                            "travel_ordered_polyline": forward_line,
                        },
                    },
                    "reverse": {
                        "geometry": {
                            "status": "VERIFIED",
                            "travel_ordered_polyline": list(reversed(forward_line)),
                        },
                    },
                },
                "limit_by_category": {"А": 90},
            }],
        }
        projected = project(candidate)
        self.assertEqual(len(projected["zones"]), 1)
        self.assertEqual(projected["zones"][0]["polyline"], forward_line)
        self.assertEqual(projected["zones"][0]["cert_len_m"], 1500)
        self.assertEqual(projected["zones"][0]["limit_by_category"], {"A": 90})

    def test_does_not_fallback_without_both_verified_direction_lines(self) -> None:
        """Keep projection fail-closed when either direction is absent or unverified."""
        candidate = {"sections": [{
            "section_key": "incomplete",
            "road": "I-1",
            "span_m": 1000,
            "geometry": {},
            "directions": {
                "forward": {
                    "geometry": {
                        "status": "VERIFIED",
                        "travel_ordered_polyline": [[42.0, 23.0], [42.1, 23.0]],
                    },
                },
                "reverse": {},
            },
        }]}
        projected = project(candidate)
        self.assertEqual(projected["zones"], [])
        self.assertEqual(projected["projection_skipped"], ["incomplete"])
