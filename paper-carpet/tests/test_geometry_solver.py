"""Dependency-free unit tests for geometry and the constraint solver."""

from __future__ import annotations

import copy
import unittest

from paper_carpet.scenario_data import (
    impossible_zone,
    initial_zone,
    pieces_for_studio,
    revised_zone_add_hatch,
    studio_a_templates,
    studio_b_templates,
)
from paper_carpet.solver import solve_configuration


def catalog() -> list[dict]:
    items = []
    for studio, templates in (("A", studio_a_templates()), ("B", studio_b_templates())):
        by_id = {t["id"]: t for t in templates}
        for piece in pieces_for_studio(studio):
            items.append({
                "piece": {
                    "piece_id": piece["piece_id"],
                    "maker_id": studio,
                    "condition": "ok",
                    "status": "registered",
                },
                "template": by_id[piece["template_id"]],
            })
    return items


def solve_initial() -> dict:
    return solve_configuration(initial_zone(), [], catalog())


class GeometrySolverTests(unittest.TestCase):
    def test_templates_have_exact_outer_edge_colors(self) -> None:
        for template in [*studio_a_templates(), *studio_b_templates()]:
            # validate_template is invoked indirectly by solver expansion; call
            # it here to assert every outer segment is coloured exactly once.
            from paper_carpet.geometry import validate_template
            normalized = validate_template(template)
            self.assertEqual(normalized["id"], template["id"])
            self.assertGreaterEqual(len(normalized["edge_colors"]), 4)

    def test_initial_tiling_matches_frame_seams_and_uses_expected_pieces(self) -> None:
        result = solve_initial()
        self.assertTrue(result["complete"], result["conflicts"])
        self.assertEqual(
            {p["piece_id"] for p in result["new_placements"]},
            {"A-L-01", "A-D-01", "B-Q-01", "B-D-01"},
        )
        by_piece = {p["piece_id"]: p for p in result["new_placements"]}
        self.assertEqual(by_piece["A-L-01"]["anchor"], [0, 0])
        self.assertEqual(by_piece["A-D-01"]["anchor"], [0, 2])
        self.assertEqual(by_piece["B-Q-01"]["anchor"], [2, 1])
        self.assertEqual(by_piece["B-D-01"]["anchor"], [2, 0])
        self.assertEqual(result["gaps"], [])

    def test_revised_hatch_preserves_laid_left_pieces_and_uses_rotation(self) -> None:
        initial = solve_initial()
        fixed_left = [
            p for p in initial["placements"]
            if p["piece_id"] in {"A-L-01", "A-D-01"}
        ]
        result = solve_configuration(revised_zone_add_hatch(), fixed_left, catalog())
        self.assertTrue(result["complete"], result["conflicts"])
        self.assertEqual(
            {p["piece_id"] for p in result["new_placements"]},
            {"A-L-02", "B-D-01"},
        )
        replacement = next(p for p in result["new_placements"] if p["piece_id"] == "A-L-02")
        self.assertEqual(replacement["transform"], "rotate180")
        self.assertEqual(replacement["anchor"], [2, 1])
        self.assertEqual(
            {tuple(c) for c in replacement["cells"]},
            {(2, 2), (3, 1), (3, 2)},
        )
        self.assertEqual({p["piece_id"] for p in result["fixed_placements"]},
                         {"A-L-01", "A-D-01"})

    def test_defective_laid_piece_reports_manual_removal_and_gap(self) -> None:
        initial = solve_initial()
        revised = solve_configuration(revised_zone_add_hatch(), [], catalog())
        all_laid = copy.deepcopy(revised["placements"])
        # The revised no-fixed solver chooses A-L-01 for the left L in this
        # direct call; replace the corresponding top domino scenario by using
        # the initial four plus rotated spare completion is not necessary:
        # mark A-D-01 from initial fixed set if present.
        for placement in all_laid:
            if placement["piece_id"] == "A-D-01":
                placement["piece_condition"] = "defective"
        # In revised no-fixed output A-D-01 is still the left top piece.
        result = solve_configuration(revised_zone_add_hatch(), all_laid, catalog())
        self.assertFalse(result["complete"])
        self.assertEqual(result["status"], "needs_manual_work")
        self.assertIn("A-D-01", {m["piece_id"] for m in result["manual_removals"]})
        self.assertIn([0, 2], result["gaps"])
        self.assertIn([1, 2], result["gaps"])

    def test_after_actual_removal_and_defect_exclusion_spare_is_used(self) -> None:
        initial = solve_initial()
        left_fixed = [
            p for p in initial["placements"]
            if p["piece_id"] in {"A-L-01", "A-D-01"}
        ]
        completion = solve_configuration(revised_zone_add_hatch(), left_fixed, catalog())
        self.assertTrue(completion["complete"], completion["conflicts"])
        # Real table state after laying the revised completion: left pieces plus
        # A-L-02 and B-D-01.  A-D-01 has now actually been removed.
        fixed_after_remove = [
            p for p in (left_fixed + completion["new_placements"])
            if p["piece_id"] != "A-D-01"
        ]
        result = solve_configuration(
            revised_zone_add_hatch(),
            fixed_after_remove,
            catalog(),
            exclude_piece_ids={"A-D-01"},
        )
        self.assertTrue(result["complete"], result["conflicts"])
        self.assertEqual({p["piece_id"] for p in result["new_placements"]}, {"A-D-02"})
        self.assertEqual(result["new_placements"][0]["anchor"], [0, 2])

    def test_one_physical_piece_cannot_be_selected_twice(self) -> None:
        one_l_catalog = [item for item in catalog() if item["piece"]["piece_id"] == "A-L-01"]
        result = solve_configuration(initial_zone(), [], one_l_catalog)
        used = [p["piece_id"] for p in result["new_placements"]]
        self.assertEqual(len(used), len(set(used)))

    def test_impossible_one_cell_returns_structured_no_solution(self) -> None:
        result = solve_configuration(impossible_zone(), [], catalog())
        self.assertFalse(result["complete"])
        self.assertEqual(result["status"], "no_solution")
        self.assertTrue(any(c["code"] == "no_configuration" for c in result["conflicts"]))
        self.assertEqual(result["gaps"], [[0, 0]])

    def test_maintenance_overlap_with_laid_piece_requires_removal(self) -> None:
        initial = solve_initial()
        fixed = [p for p in initial["placements"] if p["piece_id"] == "A-L-01"]
        zone = initial_zone()
        zone["maintenance_cells"] = [[0, 0]]
        result = solve_configuration(zone, fixed, catalog())
        self.assertFalse(result["complete"])
        removal = next(m for m in result["manual_removals"] if m["piece_id"] == "A-L-01")
        self.assertIn([0, 0], removal["conflict_cells"])


if __name__ == "__main__":
    unittest.main()
