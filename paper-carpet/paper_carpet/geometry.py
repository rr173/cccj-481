"""Integer-grid geometry, template validation and exact-cover solver.

The domain is deliberately small and dependency-free.  A unit grid edge is
normalised as one of:

* ``("H", x, y)`` for a horizontal edge at ordinate ``y`` and column ``x``;
* ``("V", x, y)`` for a vertical edge at abscissa ``x`` and row ``y``.

Template edge colours are attached to a cell and one of N/E/S/W sides in the
template's canonical orientation.  Transformations rotate/reflect the complete
cell-and-side description before a placement is anchored on the installation
grid.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

SIDES = ("N", "E", "S", "W")
SIDE_VECTOR = {
    "N": (0, 1),
    "E": (1, 0),
    "S": (0, -1),
    "W": (-1, 0),
}
OPPOSITE = {"N": "S", "S": "N", "E": "W", "W": "E"}

# D4 integer matrices applied to (x, y) with y pointing north.  Each matrix is
# [[a, b], [c, d]] and maps a point/vector to (a*x + b*y, c*x + d*y).
TRANSFORM_MATRICES: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "identity": ((1, 0), (0, 1)),
    "rotate90": ((0, 1), (-1, 0)),          # clockwise
    "rotate180": ((-1, 0), (0, -1)),
    "rotate270": ((0, -1), (1, 0)),         # counter-clockwise
    "reflect_x": ((-1, 0), (0, 1)),         # mirror across the y axis
    "reflect_y": ((1, 0), (0, -1)),         # mirror across the x axis
    "reflect_diagonal": ((0, 1), (1, 0)),
    "reflect_anti_diagonal": ((0, -1), (-1, 0)),
    # Explicit composition aliases used by rotation+flip shorthand.
    "reflect_x_rotate90": ((0, 1), (1, 0)),
    "reflect_x_rotate180": ((1, 0), (0, -1)),
    "reflect_x_rotate270": ((0, -1), (-1, 0)),
}


def _apply_matrix(matrix: tuple[tuple[int, int], tuple[int, int]], x: int, y: int) -> tuple[int, int]:
    (a, b), (c, d) = matrix
    return a * x + b * y, c * x + d * y


TRANSFORM_FNS = {
    name: (lambda x, y, matrix=matrix: _apply_matrix(matrix, x, y))
    for name, matrix in TRANSFORM_MATRICES.items()
}

_VECTOR_TO_SIDE = {vector: side for side, vector in SIDE_VECTOR.items()}

# Side image under each coordinate transformation, derived from its matrix.
TRANSFORM_SIDES: dict[str, dict[str, str]] = {}
for _name, _matrix in TRANSFORM_MATRICES.items():
    TRANSFORM_SIDES[_name] = {
        side: _VECTOR_TO_SIDE[_apply_matrix(_matrix, *SIDE_VECTOR[side])]
        for side in SIDES
    }


def norm_cell(cell: Iterable[int]) -> tuple[int, int]:
    x, y = cell
    return int(x), int(y)


def edge_id(cell: tuple[int, int], side: str) -> tuple[str, int, int]:
    """Return the undirected physical unit-edge identity."""
    x, y = cell
    if side == "N":
        return ("H", x, y + 1)
    if side == "S":
        return ("H", x, y)
    if side == "E":
        return ("V", x + 1, y)
    if side == "W":
        return ("V", x, y)
    raise ValueError(f"unknown side: {side}")


def edge_key_to_str(eid: tuple[str, int, int]) -> str:
    kind, a, b = eid
    return f"{kind}:{a}:{b}"


def parse_edge_key(value: str | tuple[Any, ...]) -> tuple[str, int, int]:
    if isinstance(value, tuple):
        kind, a, b = value
        return str(kind), int(a), int(b)
    parts = str(value).split(":")
    if len(parts) != 3:
        raise ValueError(f"invalid edge key: {value!r}")
    return parts[0], int(parts[1]), int(parts[2])


def edge_descriptor(eid: tuple[str, int, int]) -> dict[str, Any]:
    kind, a, b = eid
    if kind == "H":
        # Canonical descriptor is the lower cell's N side.
        return {"cell": [a, b - 1], "side": "N"}
    return {"cell": [a - 1, b], "side": "E"}


def normalize_cells(cells: Iterable[tuple[int, int]]) -> tuple[list[tuple[int, int]], int, int]:
    cells = list(cells)
    min_x = min(x for x, _ in cells)
    min_y = min(y for _, y in cells)
    return sorted((x - min_x, y - min_y) for x, y in cells), min_x, min_y


def transform_point(point: tuple[int, int], transform: str) -> tuple[int, int]:
    return TRANSFORM_FNS[transform](*point)


def allowed_transform_names(template: dict[str, Any]) -> list[str]:
    """Return explicit transforms, expanding rotation/flip shorthand."""
    explicit = template.get("allowed_transforms")
    if isinstance(explicit, list) and explicit:
        names = [str(x) for x in explicit]
        unknown = [n for n in names if n not in TRANSFORM_FNS]
        if unknown:
            raise ValueError(f"template {template.get('id')}: unknown transforms {unknown}")
        return names

    rotation_names = {0: "identity", 90: "rotate90", 180: "rotate180", 270: "rotate270"}
    flip_combo_names = {
        0: "reflect_x",
        90: "reflect_x_rotate90",
        180: "reflect_x_rotate180",
        270: "reflect_x_rotate270",
    }
    rotations = template.get("allowed_rotations", [0])
    allow_flip = bool(template.get("allow_flip", False))
    names: list[str] = []
    for degree in rotations:
        degree = int(degree) % 360
        name = rotation_names.get(degree)
        if not name:
            raise ValueError(f"template {template.get('id')}: unsupported rotation {degree}")
        if name not in names:
            names.append(name)
    if allow_flip:
        for degree in rotations:
            degree = int(degree) % 360
            combo = flip_combo_names.get(degree)
            if combo and combo not in names:
                names.append(combo)
    if not names:
        names = ["identity"]
    return names


def parse_edge_colors(template: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize either ``edge_colors`` or per-side ``sides`` payload."""
    raw = template.get("edge_colors")
    if isinstance(raw, list) and raw:
        result = []
        for item in raw:
            cell = norm_cell(item["cell"])
            side = str(item["side"]).upper()
            if side not in SIDES:
                raise ValueError("edge side must be N/E/S/W")
            result.append({"cell": cell, "side": side, "color": str(item["color"])})
        return result

    sides = template.get("sides")
    if isinstance(sides, dict):
        result = []
        for side, spec in sides.items():
            side = str(side).upper()
            if side not in SIDES:
                raise ValueError(f"unknown side {side}")
            if isinstance(spec, dict):
                cells = [norm_cell(c) for c in spec.get("cells", [])]
                colors = [str(c) for c in spec.get("colors", [])]
            else:
                cells = [norm_cell(c) for c in spec.get("cells", [])] if False else []
                colors = []
            if len(cells) != len(colors):
                raise ValueError(f"template {template.get('id')} side {side}: cells/colors length mismatch")
            for cell, color in zip(cells, colors):
                result.append({"cell": cell, "side": side, "color": color})
        if result:
            return result
    raise ValueError(f"template {template.get('id')}: missing edge_colors/sides")


def validate_template(template: dict[str, Any]) -> dict[str, Any]:
    """Validate shape/edge coverage and return a normalized template copy."""
    raw_shape = template.get("shape")
    if not isinstance(raw_shape, list) or len(raw_shape) < 1:
        raise ValueError(f"template {template.get('id')}: shape must be a non-empty cell list")
    shape = [norm_cell(c) for c in raw_shape]
    if len(set(shape)) != len(shape):
        raise ValueError(f"template {template.get('id')}: duplicate shape cells")

    # Connectivity (4-neighbour).
    seen = {shape[0]}
    stack = [shape[0]]
    while stack:
        x, y = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nxt = (x + dx, y + dy)
            if nxt in set(shape) and nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    if len(seen) != len(shape):
        raise ValueError(f"template {template.get('id')}: shape is not connected")

    shape, ox, oy = normalize_cells(shape)
    edges = parse_edge_colors(template)
    seen_keys: set[tuple[tuple[int, int], str]] = set()
    for edge in edges:
        key = (edge["cell"], edge["side"])
        if key in seen_keys:
            raise ValueError(f"template {template.get('id')}: duplicate edge {key}")
        seen_keys.add(key)
        if edge["cell"] not in shape:
            raise ValueError(f"template {template.get('id')}: edge cell {edge['cell']} not in normalized shape")

    expected: set[tuple[tuple[int, int], str]] = set()
    shape_set = set(shape)
    for cell in shape:
        for side in SIDES:
            dx, dy = SIDE_VECTOR[side]
            if (cell[0] + dx, cell[1] + dy) not in shape_set:
                expected.add((cell, side))
    if seen_keys != expected:
        missing = sorted(expected - seen_keys)
        extra = sorted(seen_keys - expected)
        raise ValueError(
            f"template {template.get('id')}: edge colours must cover every outer side; "
            f"missing={missing[:8]} extra={extra[:8]}"
        )

    transforms = allowed_transform_names(template)
    return {
        "id": str(template["id"]),
        "studio_id": str(template.get("studio_id", "")),
        "code": str(template.get("code", template["id"])),
        "name": str(template.get("name", template["id"])),
        "shape": shape,
        "edge_colors": edges,
        "allowed_transforms": transforms,
        "version": int(template.get("version", 1)),
    }


@dataclass(frozen=True)
class PlacedPiece:
    placement_id: str
    piece_id: str
    maker_id: str
    template_id: str
    transform: str
    anchor: tuple[int, int]
    cells: tuple[tuple[int, int], ...]
    segment_colors: dict[tuple[str, int, int], str]
    piece_condition: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "placement_id": self.placement_id,
            "piece_id": self.piece_id,
            "maker_id": self.maker_id,
            "template_id": self.template_id,
            "transform": self.transform,
            "anchor": list(self.anchor),
            "cells": [list(c) for c in self.cells],
            "segment_colors": {edge_key_to_str(k): v for k, v in self.segment_colors.items()},
            "piece_condition": self.piece_condition,
        }


def expand_placement(
    *,
    placement_id: str,
    piece: dict[str, Any],
    template: dict[str, Any],
    transform: str,
    anchor: tuple[int, int],
    condition: str = "ok",
) -> PlacedPiece:
    """Expand one transformed template at an integer anchor."""
    if transform not in TRANSFORM_FNS:
        raise ValueError(f"unsupported transform {transform}")
    shape = [norm_cell(c) for c in template["shape"]]
    transformed = [transform_point(c, transform) for c in shape]
    normalized_shape, min_tx, min_ty = normalize_cells(transformed)
    ax, ay = anchor
    cells = tuple(sorted((x + ax, y + ay) for x, y in normalized_shape))

    side_map = TRANSFORM_SIDES[transform]
    colors: dict[tuple[str, int, int], str] = {}
    for edge in template["edge_colors"]:
        source_cell = norm_cell(edge["cell"])
        tx, ty = transform_point(source_cell, transform)
        normalized_cell = (tx - min_tx, ty - min_ty)
        global_cell = (normalized_cell[0] + ax, normalized_cell[1] + ay)
        global_side = side_map[edge["side"]]
        eid = edge_id(global_cell, global_side)
        if eid in colors and colors[eid] != edge["color"]:
            raise ValueError("transform produced conflicting edge colours")
        colors[eid] = str(edge["color"])

    return PlacedPiece(
        placement_id=placement_id,
        piece_id=str(piece["piece_id"]),
        maker_id=str(piece.get("maker_id", template.get("studio_id", ""))),
        template_id=str(template["id"]),
        transform=transform,
        anchor=(int(ax), int(ay)),
        cells=cells,
        segment_colors=colors,
        piece_condition=str(condition or "ok"),
    )


def rectangle_cells(bounds: dict[str, int]) -> set[tuple[int, int]]:
    min_x = int(bounds["min_x"])
    max_x = int(bounds["max_x"])
    min_y = int(bounds["min_y"])
    max_y = int(bounds["max_y"])
    if min_x > max_x or min_y > max_y:
        raise ValueError("invalid grid bounds")
    return {(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)}


def normalize_edge_requirements(outer_frame: dict[str, Any] | None) -> dict[tuple[str, int, int], str]:
    result: dict[tuple[str, int, int], str] = {}
    if not outer_frame:
        return result
    edges = outer_frame.get("edges", [])
    for item in edges:
        cell = norm_cell(item["cell"])
        side = str(item["side"]).upper()
        result[edge_id(cell, side)] = str(item["color"])
    return result


def normalize_required_seams(seams: list[dict[str, Any]] | None) -> set[tuple[str, int, int]]:
    result: set[tuple[str, int, int]] = set()
    for seam in seams or []:
        if "edge" in seam and isinstance(seam["edge"], list) and len(seam["edge"]) == 3:
            kind, a, b = seam["edge"]
            result.add((str(kind), int(a), int(b)))
            continue
        if "cell" in seam and "side" in seam:
            result.add(edge_id(norm_cell(seam["cell"]), str(seam["side"]).upper()))
        elif "a" in seam and "b" in seam:
            a = norm_cell(seam["a"])
            b = norm_cell(seam["b"])
            if b == (a[0] + 1, a[1]):
                result.add(edge_id(a, "E"))
            elif b == (a[0], a[1] + 1):
                result.add(edge_id(a, "N"))
            elif a == (b[0] + 1, b[1]):
                result.add(edge_id(b, "E"))
            elif a == (b[0], b[1] + 1):
                result.add(edge_id(b, "N"))
            else:
                raise ValueError(f"mandatory seam cells are not adjacent: {seam}")
    return result
