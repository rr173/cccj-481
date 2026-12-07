"""Fixtures and HTTP scenario data for the two-studio paper carpet demo.

The colours are not arbitrary: the same integer edge colour is used on every
pair of segments that must continue.  The L template is deliberately allowed
identity and rotate180 so the revised hatch can be tiled without moving any
already laid left-hand pieces.
"""

from __future__ import annotations

from typing import Any

# Colour names double as the registered frame/seam colour vocabulary.
BORDER_A = "border-indigo"      # south x0 / north x3 / west y0 / east y2
BORDER_B = "border-teal"        # south x1 / north x2
BORDER_C = "border-amber"       # west y1 / east y1
TOP_LEFT = "border-rose"        # north x0,x1
WEST_TOP = "border-violet"      # west y2
SOUTH_MID = "border-blue"       # south x2
SOUTH_RIGHT = "border-cobalt"  # south x3
EAST_BOTTOM = "border-lime"    # east y0

SEAM_FUCHSIA = "seam-fuchsia"  # left horizontal join + right lower join
SEAM_CYAN = "seam-cyan"         # two AB vertical joins
SEAM_GREEN = "seam-green"      # B domino/square x2 join
VOID = "hatch-edge-neutral"


def template(tid: str, name: str, shape: list[list[int]], colors: dict[tuple[int, int, str], str],
             transforms: list[str]) -> dict[str, Any]:
    edge_colors = [
        {"cell": [x, y], "side": side, "color": color}
        for (x, y, side), color in sorted(colors.items(), key=lambda kv: (kv[0][1], kv[0][0], kv[0][2]))
    ]
    return {
        "id": tid,
        "code": tid,
        "name": name,
        "shape": shape,
        "edge_colors": edge_colors,
        "allowed_transforms": transforms,
        "version": 1,
    }


def studio_a_templates() -> list[dict[str, Any]]:
    al_shape = [[0, 0], [1, 0], [0, 1]]
    al_colors = {
        (0, 0, "S"): BORDER_A,
        (0, 0, "W"): BORDER_A,
        (1, 0, "S"): BORDER_B,
        (1, 0, "E"): SEAM_CYAN,
        (1, 0, "N"): VOID,
        (0, 1, "E"): VOID,
        (0, 1, "N"): SEAM_FUCHSIA,
        (0, 1, "W"): BORDER_C,
    }
    ad_shape = [[0, 0], [1, 0]]
    ad_colors = {
        (0, 0, "N"): TOP_LEFT,
        (1, 0, "N"): TOP_LEFT,
        (0, 0, "S"): SEAM_FUCHSIA,
        (1, 0, "S"): VOID,
        (0, 0, "W"): WEST_TOP,
        (1, 0, "E"): SEAM_CYAN,
    }
    return [
        template("T-A-L", "A工作室 L形接续裁片", al_shape, al_colors, ["identity", "rotate180"]),
        template("T-A-D", "A工作室 横向双格裁片", ad_shape, ad_colors, ["identity"]),
    ]


def studio_b_templates() -> list[dict[str, Any]]:
    bq_shape = [[0, 0], [1, 0], [0, 1], [1, 1]]
    bq_colors = {
        (0, 0, "S"): SEAM_GREEN,
        (1, 0, "S"): SEAM_FUCHSIA,
        (0, 0, "W"): VOID,
        (0, 1, "W"): SEAM_CYAN,
        (0, 1, "N"): BORDER_B,
        (1, 1, "N"): BORDER_A,
        (1, 1, "E"): BORDER_A,
        (1, 0, "E"): BORDER_C,
    }
    bd_shape = [[0, 0], [1, 0]]
    bd_colors = {
        (0, 0, "S"): SOUTH_MID,
        (1, 0, "S"): SOUTH_RIGHT,
        (0, 0, "W"): SEAM_CYAN,
        (1, 0, "E"): EAST_BOTTOM,
        (0, 0, "N"): SEAM_GREEN,
        (1, 0, "N"): SEAM_FUCHSIA,
    }
    return [
        template("T-B-Q", "B工作室 2x2方块裁片", bq_shape, bq_colors, ["identity"]),
        template("T-B-D", "B工作室 横向双格裁片", bd_shape, bd_colors, ["identity"]),
    ]


def pieces_for_studio(studio_id: str) -> list[dict[str, str]]:
    if studio_id == "A":
        return [
            {"piece_id": "A-L-01", "template_id": "T-A-L", "serial": "A-L-01"},
            {"piece_id": "A-L-02", "template_id": "T-A-L", "serial": "A-L-02"},
            {"piece_id": "A-D-01", "template_id": "T-A-D", "serial": "A-D-01"},
            {"piece_id": "A-D-02", "template_id": "T-A-D", "serial": "A-D-02"},
        ]
    return [
        {"piece_id": "B-Q-01", "template_id": "T-B-Q", "serial": "B-Q-01"},
        {"piece_id": "B-Q-02", "template_id": "T-B-Q", "serial": "B-Q-02"},
        {"piece_id": "B-D-01", "template_id": "T-B-D", "serial": "B-D-01"},
        {"piece_id": "B-D-02", "template_id": "T-B-D", "serial": "B-D-02"},
    ]


def frame_edges_z0() -> list[dict[str, str]]:
    return [
        # South outer frame, y=0.
        {"cell": [0, 0], "side": "S", "color": BORDER_A},
        {"cell": [1, 0], "side": "S", "color": BORDER_B},
        {"cell": [2, 0], "side": "S", "color": SOUTH_MID},
        {"cell": [3, 0], "side": "S", "color": SOUTH_RIGHT},
        # North outer frame, top row y=2.
        {"cell": [0, 2], "side": "N", "color": TOP_LEFT},
        {"cell": [1, 2], "side": "N", "color": TOP_LEFT},
        {"cell": [2, 2], "side": "N", "color": BORDER_B},
        {"cell": [3, 2], "side": "N", "color": BORDER_A},
        # West outer frame, x=0.
        {"cell": [0, 0], "side": "W", "color": BORDER_A},
        {"cell": [0, 1], "side": "W", "color": BORDER_C},
        {"cell": [0, 2], "side": "W", "color": WEST_TOP},
        # East outer frame, x=3.
        {"cell": [3, 0], "side": "E", "color": EAST_BOTTOM},
        {"cell": [3, 1], "side": "E", "color": BORDER_C},
        {"cell": [3, 2], "side": "E", "color": BORDER_A},
    ]


def mandatory_seams_z0() -> list[dict[str, str]]:
    return [
        {"cell": [0, 1], "side": "N"},   # A-L <-> A-D
        {"cell": [1, 2], "side": "E"},    # A-D <-> B-Q
        {"cell": [1, 0], "side": "E"},    # A-L <-> B-D
        {"cell": [2, 0], "side": "N"},    # B-D <-> B-Q lower-left
        {"cell": [3, 0], "side": "N"},    # B-D <-> B-Q lower-right
    ]


def initial_zone() -> dict[str, Any]:
    return {
        "zone_id": "main-hall",
        "name": "主展馆拼接纸毯区",
        "bounds": {"min_x": 0, "min_y": 0, "max_x": 3, "max_y": 2},
        "frame_cells": [
            [x, y] for x in range(4) for y in (0, 2)
        ] + [[0, y] for y in (1,)] + [[3, y] for y in (1,)],
        "outer_frame": {"edges": frame_edges_z0()},
        "maintenance_cells": [[1, 1]],
        "mandatory_seams": mandatory_seams_z0(),
    }


def revised_zone_add_hatch() -> dict[str, Any]:
    zone = initial_zone()
    zone["maintenance_cells"] = [[1, 1], [2, 1]]
    # The seam at (2,0)->N now opens into the new maintenance cell and is no
    # longer a mandatory two-piece continuation.  The right lower seam remains.
    zone["mandatory_seams"] = [
        {"cell": [0, 1], "side": "N"},
        {"cell": [1, 2], "side": "E"},
        {"cell": [1, 0], "side": "E"},
        {"cell": [3, 0], "side": "N"},
    ]
    zone["revision"] = "add-service-hatch-2-1"
    return zone


def impossible_zone() -> dict[str, Any]:
    return {
        "zone_id": "impossible-one-cell",
        "name": "无解格网测试",
        "bounds": {"min_x": 0, "min_y": 0, "max_x": 0, "max_y": 0},
        "frame_cells": [[0, 0]],
        "outer_frame": {"edges": [
            {"cell": [0, 0], "side": "N", "color": "only-one"},
            {"cell": [0, 0], "side": "S", "color": "only-one"},
            {"cell": [0, 0], "side": "E", "color": "only-one"},
            {"cell": [0, 0], "side": "W", "color": "only-one"},
        ]},
        "maintenance_cells": [],
        "mandatory_seams": [],
    }
