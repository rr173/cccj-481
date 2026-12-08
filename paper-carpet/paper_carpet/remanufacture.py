"""Return-to-stock and remanufacture domain logic.

A *return stock* record is the maker-station view of one physical piece that
was actually removed at the installation table and handed back.  It keeps an
immutable **physical snapshot** (normalised integer cells plus every outer
unit-edge colour) and a per-cell provenance ledger.  Later template edits never
touch a snapshot, so a returned piece always keeps the grid shape and edge
colours it really had when it was laid.

A *remake job* cuts connected cell blocks out of return-stock pieces (or out of
whole, not-yet-claimed remade inventory pieces), rotates each block by a right
angle only, translates it into a new piece and optionally splices several
blocks together.  The validation here is pure geometry; the maker service wraps
it in a single SQLite transaction so a conflicting/failed job never consumes a
single cell or registers a single partial output.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .geometry import (
    SIDES,
    SIDE_VECTOR,
    TRANSFORM_SIDES,
    edge_id,
    normalize_cells,
    validate_template,
)

# Only right-angle rotations are permitted for remade material (no reflections).
ROTATION_TRANSFORMS = ("identity", "rotate90", "rotate180", "rotate270")
_INVERSE_ROTATION = {
    "identity": "identity",
    "rotate90": "rotate270",
    "rotate180": "rotate180",
    "rotate270": "rotate90",
}


# --------------------------------------------------------------------------- #
# Small geometry helpers
# --------------------------------------------------------------------------- #
def _as_cell(value: Any) -> tuple[int, int]:
    x, y = value
    return int(x), int(y)


def normalize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical physical snapshot with cells anchored at (0, 0)."""
    cells = sorted(_as_cell(c) for c in snapshot["cells"])
    normalized, min_x, min_y = normalize_cells(cells)
    edge_colors: list[dict[str, Any]] = []
    for edge in snapshot.get("edge_colors", []):
        x, y = _as_cell(edge["cell"])
        edge_colors.append({
            "cell": [x - min_x, y - min_y],
            "side": str(edge["side"]).upper(),
            "color": str(edge["color"]),
        })
    edge_colors.sort(key=lambda e: (e["cell"][1], e["cell"][0], e["side"]))
    transforms = snapshot.get("allowed_transforms") or list(ROTATION_TRANSFORMS)
    transforms = [t for t in transforms if t in ROTATION_TRANSFORMS] or list(ROTATION_TRANSFORMS)
    return {
        "cells": [list(c) for c in normalized],
        "edge_colors": edge_colors,
        "allowed_transforms": transforms,
    }


def snapshot_edge_map(snapshot: dict[str, Any]) -> dict[tuple[tuple[int, int], str], str]:
    result: dict[tuple[tuple[int, int], str], str] = {}
    for edge in snapshot["edge_colors"]:
        result[(_as_cell(edge["cell"]), edge["side"])] = str(edge["color"])
    return result


def _rotate_cell(cell: tuple[int, int], transform: str) -> tuple[int, int]:
    x, y = cell
    if transform == "identity":
        return x, y
    if transform == "rotate90":
        return y, -x
    if transform == "rotate180":
        return -x, -y
    if transform == "rotate270":
        return -y, x
    raise ValueError(f"unsupported rotation {transform}")


def shapes_congruent(cells_a: list[tuple[int, int]],
                     cells_b: list[tuple[int, int]]) -> str | None:
    """Return a right-angle rotation mapping shape A onto shape B, else None."""
    target = set(cells_b)
    norm_b, _, _ = normalize_cells(cells_b)
    target = set(norm_b)
    for transform in ROTATION_TRANSFORMS:
        rotated = [_rotate_cell(c, transform) for c in cells_a]
        norm_a, _, _ = normalize_cells(rotated)
        if set(norm_a) == target:
            return transform
    return None


def snapshot_matches(candidate: dict[str, Any], reference: dict[str, Any]) -> bool:
    """Congruence under a right-angle rotation + translation, edge colours included."""
    cand = normalize_snapshot(candidate)
    ref = normalize_snapshot(reference)
    transform = shapes_congruent([_as_cell(c) for c in cand["cells"]],
                                 [_as_cell(c) for c in ref["cells"]])
    if transform is None:
        return False
    # Re-orient the candidate edge colours into the reference frame and compare.
    side_map = TRANSFORM_SIDES[transform]
    rotated_cells = [_rotate_cell(_as_cell(c), transform) for c in cand["cells"]]
    _, min_x, min_y = normalize_cells(rotated_cells)
    reoriented: dict[tuple[tuple[int, int], str], str] = {}
    for edge in cand["edge_colors"]:
        rx, ry = _rotate_cell(_as_cell(edge["cell"]), transform)
        key = ((rx - min_x, ry - min_y), side_map[edge["side"]])
        reoriented[key] = edge["color"]
    return reoriented == snapshot_edge_map(ref)


def placement_physical_snapshot(placement: dict[str, Any],
                                allowed_transforms: list[str] | None) -> dict[str, Any]:
    """Build the immutable physical snapshot of a piece as it was really laid.

    A stored placement only carries the segments that were on the carpet's
    outer boundary or on a seam against another piece.  Unit edges that ended up
    adjacent to a cell of the *same* piece are not stored there, so they are
    reconstructed from the piece's connected cell shape.
    """
    cells = sorted(_as_cell(c) for c in placement["cells"])
    normalized, min_x, min_y = normalize_cells(cells)
    cell_set = set(normalized)
    segment_colors: dict[tuple[str, int, int], str] = {}
    colors = placement.get("segment_colors") or {}
    for key, color in colors.items():
        if isinstance(key, str):
            kind, a, b = key.split(":")
        else:
            kind, a, b = key
        segment_colors[(str(kind), int(a), int(b))] = str(color)

    edge_colors: list[dict[str, Any]] = []
    for cell in normalized:
        gx, gy = cell[0] + min_x, cell[1] + min_y
        for side in SIDES:
            dx, dy = SIDE_VECTOR[side]
            if (cell[0] + dx, cell[1] + dy) in cell_set:
                continue  # internal to this piece: not an outer edge
            eid = edge_id((gx, gy), side)
            if eid not in segment_colors:
                # An outer edge that was internal to the whole carpet (a seam
                # between two pieces) is not on the placement; it cannot be
                # reconstructed here and is reported by the caller separately.
                continue
            edge_colors.append({"cell": list(cell), "side": side,
                                "color": segment_colors[eid]})
    edge_colors.sort(key=lambda e: (e["cell"][1], e["cell"][0], e["side"]))
    return normalize_snapshot({
        "cells": [list(c) for c in normalized],
        "edge_colors": edge_colors,
        "allowed_transforms": allowed_transforms or list(ROTATION_TRANSFORMS),
    })


def reconstruct_full_snapshot(placement: dict[str, Any],
                              template: dict[str, Any],
                              transform: str,
                              anchor: tuple[int, int],
                              allowed_transforms: list[str] | None) -> dict[str, Any]:
    """Reconstruct every outer unit edge of a laid piece from its template.

    The maker's template authoritatively describes all of the piece's outer
    edges in its canonical frame.  Applying the same transform/anchor as the
    real placement yields the complete physical piece, including edges hidden on
    internal carpet seams (and therefore absent from ``segment_colors``).
    """
    from .geometry import TRANSFORM_SIDES as _SIDES, transform_point

    shape = [_as_cell(c) for c in template["shape"]]
    transformed = [transform_point(c, transform) for c in shape]
    norm_shape, rmin_x, rmin_y = normalize_cells(transformed)
    side_map = _SIDES[transform]
    ax, ay = anchor
    cells = [(c[0] + ax, c[1] + ay) for c in norm_shape]
    edge_colors: list[dict[str, Any]] = []
    for edge in template["edge_colors"]:
        tx, ty = transform_point(_as_cell(edge["cell"]), transform)
        norm_cell = (tx - rmin_x, ty - rmin_y)
        global_cell = (norm_cell[0] + ax, norm_cell[1] + ay)
        edge_colors.append({"cell": list(global_cell), "side": side_map[edge["side"]],
                            "color": str(edge["color"])})
    return normalize_snapshot({
        "cells": [list(c) for c in cells],
        "edge_colors": edge_colors,
        "allowed_transforms": allowed_transforms or list(ROTATION_TRANSFORMS),
    })


def canonical_request_hash(payload: dict[str, Any]) -> str:
    """Stable hash of the business content; retry keys (job id/timestamps) excluded."""
    content = {k: v for k, v in payload.items()
               if k not in {"job_id", "occurred_at", "operator", "recorded_at"}}
    blob = json.dumps(content, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# --------------------------------------------------------------------------- #
# Remake job validation / assembly
# --------------------------------------------------------------------------- #
class RemakeError(ValueError):
    """A remake request is invalid (HTTP 400) or conflicts with stock (HTTP 409)."""

    def __init__(self, message: str, *, status: int = 400, code: str = "remake_invalid",
                 detail: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.detail = detail


def _is_connected(cells: set[tuple[int, int]]) -> bool:
    if not cells:
        return False
    seen = {next(iter(cells))}
    stack = [next(iter(cells))]
    while stack:
        x, y = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nxt = (x + dx, y + dy)
            if nxt in cells and nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen == cells


def _splice_side_color(inherited: dict[tuple[tuple[int, int], str], str],
                       cut_edges: dict[tuple[tuple[int, int], str], str],
                       cell: tuple[int, int], side: str) -> str | None:
    """Colour of one side of a splice.

    An original outer edge keeps its inherited colour and may not be recoloured;
    a genuinely cut unit edge uses the worker-recorded colour.
    """
    key = (cell, side)
    inherited_color = inherited.get(key)
    cut_color = cut_edges.get(key)
    if inherited_color is not None and cut_color is not None and cut_color != inherited_color:
        raise RemakeError(
            f"splice side cell {list(cell)} {side} is an original outer edge "
            f"({inherited_color!r}) and cannot be recoloured to {cut_color!r}",
            code="inherited_edge_recolor",
        )
    return inherited_color if inherited_color is not None else cut_color


def validate_remake_job(
    request: dict[str, Any],
    *,
    get_return: Any,
    get_piece: Any,
) -> dict[str, Any]:
    """Pure validation/assembly of a remake request.

    ``get_return(return_id)`` must return a dict with keys
    ``return_id, piece_id, maker_id, origin_kind, physical_snapshot_json,
    provenance_json, status`` plus ``available_cells`` (list of [x, y]) and
    ``cell_states`` ({[x,y]: state}), or raise KeyError.

    ``get_piece(piece_id)`` must return the maker piece row (dict) or raise
    KeyError.  Whole-piece remake input is only accepted for ``piece_kind``
    ``remade`` rows that are not bound/handed over.

    Returns a fully resolved plan with output templates, per-cell consumption
    instructions and provenance.  No database writes happen here.
    """
    job_id = str(request.get("job_id") or "")
    if not job_id:
        raise RemakeError("remake job requires job_id")
    inputs = request.get("inputs")
    outputs = request.get("outputs")
    if not isinstance(inputs, list) or not inputs:
        raise RemakeError("remake job requires a non-empty inputs list")
    if not isinstance(outputs, list) or not outputs:
        raise RemakeError("remake job requires a non-empty outputs list")

    # ---- resolve every input block ------------------------------------------------
    # block_id -> resolved mapping information
    resolved_blocks: dict[str, dict[str, Any]] = {}
    # every source cell this job intends to touch, keyed by return inventory
    planned_cells: dict[str, set[tuple[int, int]]] = {}
    whole_input_pieces: set[str] = set()
    direct_recycle = False

    def reserve(return_id: str, cell: tuple[int, int]) -> None:
        bucket = planned_cells.setdefault(return_id, set())
        if cell in bucket:
            raise RemakeError(
                f"cell {cell} of return {return_id} is used more than once in this job",
                code="cell_double_use", detail={"return_id": return_id, "cell": list(cell)},
            )
        bucket.add(cell)

    for index, raw_input in enumerate(inputs):
        kind = str(raw_input.get("kind") or "block")
        if kind == "whole_piece":
            direct_recycle = True
            piece_id = str(raw_input["piece_id"])
            piece = _safe_get_piece(get_piece, piece_id)
            if piece.get("piece_kind") != "remade":
                raise RemakeError(
                    f"whole-piece input {piece_id} must be remade inventory stock",
                    status=409, code="input_not_remade_stock")
            if piece.get("status") in {"bound", "remade_bound", "handed_over"} or piece.get("bound_claim_id"):
                raise RemakeError(
                    f"remade piece {piece_id} is already bound to a claim; it cannot be remade",
                    status=409, code="piece_claim_bound",
                    detail={"piece_id": piece_id, "bound_claim_id": piece.get("bound_claim_id")})
            if piece.get("status") != "remade":
                # Only in-stock remade inventory can be a whole-piece input.  A
                # returned piece's material lives in return_cells (using it here
                # too would double-count), and consumed/scrapped/isolated pieces
                # have permanently left the inventory.
                raise RemakeError(
                    f"whole-piece input {piece_id} is not in-stock remade inventory "
                    f"(status={piece.get('status')})",
                    status=409, code="input_not_remade_stock")
            if piece_id in whole_input_pieces:
                raise RemakeError(f"whole piece {piece_id} listed twice", code="duplicate_input")
            whole_input_pieces.add(piece_id)
            snapshot = normalize_snapshot(json.loads(piece["physical_snapshot_json"]))
            block = {
                "block_id": str(raw_input.get("block_id") or f"whole-{index}"),
                "kind": "whole_piece",
                "piece_id": piece_id,
                "return_id": f"whole:{piece_id}",
                "origin_piece_id": piece_id,
                "snapshot": snapshot,
                "source_cells": [_as_cell(c) for c in snapshot["cells"]],
                # Whole-piece provenance is read from piece_provenance by the
                # service; carry the piece id so the chain can be attached there.
                "provenance": None,
            }
            block["whole_provenance_piece_id"] = piece_id
            resolved_blocks[block["block_id"]] = block
            continue

        if kind != "block":
            raise RemakeError(f"unknown input kind {kind!r}")
        return_id = str(raw_input["return_id"])
        record = _safe_get_return(get_return, return_id)
        snapshot = normalize_snapshot(json.loads(record["physical_snapshot_json"]))
        snapshot_cells = {_as_cell(c) for c in snapshot["cells"]}
        source_cells = [_as_cell(c) for c in raw_input.get("cells", [])]
        if not source_cells:
            raise RemakeError(f"input block {index} requires cells")
        if len(set(source_cells)) != len(source_cells):
            raise RemakeError(f"input block {index} has duplicate cells", code="duplicate_cell")
        unknown = [c for c in source_cells if c not in snapshot_cells]
        if unknown:
            raise RemakeError(
                f"block cells {unknown} are not part of return {return_id}",
                code="cell_not_in_return", detail={"return_id": return_id, "cells": unknown})
        available = {_as_cell(c) for c in record["available_cells"]}
        unavailable = [c for c in source_cells if c not in available]
        if unavailable:
            raise RemakeError(
                f"cells {unavailable} of return {return_id} are already consumed or scrapped",
                status=409, code="cell_not_available",
                detail={"return_id": return_id, "cells": unavailable})
        if not _is_connected(set(source_cells)):
            raise RemakeError(f"block cut from return {return_id} must be edge-connected",
                              code="block_not_connected")
        transform = str(raw_input.get("transform") or "identity")
        if transform not in ROTATION_TRANSFORMS:
            raise RemakeError(f"transform {transform!r} must be one of {ROTATION_TRANSFORMS}")
        block_id = str(raw_input.get("block_id") or f"block-{index}")
        if block_id in resolved_blocks:
            raise RemakeError(f"duplicate block_id {block_id!r}", code="duplicate_block_id")
        for cell in source_cells:
            reserve(return_id, cell)
        resolved_blocks[block_id] = {
            "block_id": block_id,
            "kind": "block",
            "return_id": return_id,
            "origin_piece_id": record["piece_id"],
            "maker_id": record["maker_id"],
            "origin_kind": record["origin_kind"],
            "snapshot": snapshot,
            "source_cells": source_cells,
            "transform": transform,
            "provenance": json.loads(record["provenance_json"]),
        }

    # explicit scrap requests (unused cells condemned in this same job)
    scrap_requests: dict[str, set[tuple[int, int]]] = {}
    whole_scrap: dict[str, set[tuple[int, int]]] = {}
    for scrap in request.get("scrap_cells", []) or []:
        if scrap.get("piece_id") and not scrap.get("return_id"):
            # Scrapping part of a whole remade-piece input (direct recycle).
            piece_id = str(scrap["piece_id"])
            piece = _safe_get_piece(get_piece, piece_id)
            if piece_id not in whole_input_pieces:
                raise RemakeError(
                    f"scrap piece {piece_id} is not a whole-piece input of this job",
                    code="scrap_without_whole_input")
            snapshot = normalize_snapshot(json.loads(piece["physical_snapshot_json"]))
            snapshot_cells = {_as_cell(c) for c in snapshot["cells"]}
            for raw_cell in scrap.get("cells", []):
                cell = _as_cell(raw_cell)
                if cell not in snapshot_cells:
                    raise RemakeError(f"scrap cell {cell} not in piece {piece_id}",
                                      code="cell_not_in_piece")
                bucket = whole_scrap.setdefault(piece_id, set())
                if cell in bucket:
                    raise RemakeError(f"cell {cell} of {piece_id} scrapped twice",
                                      code="cell_double_use")
                bucket.add(cell)
            continue
        return_id = str(scrap["return_id"])
        record = _safe_get_return(get_return, return_id)
        available = {_as_cell(c) for c in record["available_cells"]}
        for raw_cell in scrap.get("cells", []):
            cell = _as_cell(raw_cell)
            if cell not in {_as_cell(c) for c in json.loads(record["physical_snapshot_json"])["cells"]}:
                raise RemakeError(f"scrap cell {cell} not in return {return_id}",
                                  code="cell_not_in_return")
            if cell not in available:
                raise RemakeError(f"scrap cell {cell} of {return_id} already used",
                                  status=409, code="cell_not_available")
            bucket = scrap_requests.setdefault(return_id, set())
            if cell in bucket or cell in planned_cells.get(return_id, set()):
                raise RemakeError(f"cell {cell} of {return_id} declared twice in job",
                                  code="cell_double_use")
            bucket.add(cell)

    # ---- assemble outputs ----------------------------------------------------------
    output_results: list[dict[str, Any]] = []
    all_consumptions: list[dict[str, Any]] = []
    used_output_ids: set[str] = set()

    for out_index, output in enumerate(outputs):
        piece_id = str(output.get("piece_id") or "")
        if not piece_id:
            raise RemakeError(f"output {out_index} requires piece_id")
        if piece_id in used_output_ids:
            raise RemakeError(f"output piece_id {piece_id} duplicated", code="duplicate_output")
        used_output_ids.add(piece_id)
        block_refs = output.get("blocks")
        if not isinstance(block_refs, list) or not block_refs:
            raise RemakeError(f"output {piece_id} needs at least one block")

        # source cell -> output cell, and output cell -> origin info
        cell_origin: dict[tuple[int, int], dict[str, Any]] = {}
        output_cells: set[tuple[int, int]] = set()
        # inherited outer edges kept with the material: ((out cell), side) -> color
        inherited: dict[tuple[tuple[int, int], str], str] = {}
        # worker-recorded cut edges: ((out cell), side) -> color
        cut_edges_input: dict[tuple[tuple[int, int], str], str] = {}
        for edge in output.get("cut_edges", []) or []:
            key = (_as_cell(edge["cell"]), str(edge["side"]).upper())
            if key[1] not in SIDES:
                raise RemakeError("cut edge side must be N/E/S/W")
            if key in cut_edges_input:
                raise RemakeError(f"duplicate cut edge {key}", code="duplicate_cut_edge")
            cut_edges_input[key] = str(edge["color"])
        # which block owns each output cell, for splice ownership checks
        cell_owner_block: dict[tuple[int, int], str] = {}
        block_source_edges: dict[str, dict[tuple[tuple[int, int], str], str]] = {}

        for ref_index, ref in enumerate(block_refs):
            block_id = str(ref.get("block_id"))
            block = resolved_blocks.get(block_id)
            if block is None:
                raise RemakeError(f"output {piece_id} references unknown block {block_id!r}",
                                  code="unknown_block")
            offset = _as_cell(ref.get("anchor") or ref.get("offset") or (0, 0))
            transform = block["transform"] if block["kind"] == "block" else str(
                ref.get("transform") or "identity")
            if transform not in ROTATION_TRANSFORMS:
                raise RemakeError(f"block {block_id} transform must be a right-angle rotation")
            snapshot = block["snapshot"]
            source_edge_map = snapshot_edge_map(snapshot)
            side_map = TRANSFORM_SIDES[transform]
            inverse = _INVERSE_ROTATION[transform]

            rotated = [_rotate_cell(c, transform) for c in block["source_cells"]]
            norm_rotated, rmin_x, rmin_y = normalize_cells(rotated)
            source_to_rotated: dict[tuple[int, int], tuple[int, int]] = {}
            for src in block["source_cells"]:
                rx, ry = _rotate_cell(src, transform)
                source_to_rotated[src] = (rx - rmin_x, ry - rmin_y)

            block_inherited: dict[tuple[tuple[int, int], str], str] = {}
            for src in block["source_cells"]:
                rotated_cell = source_to_rotated[src]
                out_cell = (rotated_cell[0] + offset[0], rotated_cell[1] + offset[1])
                if out_cell in output_cells:
                    raise RemakeError(
                        f"output {piece_id} has overlapping cells at {out_cell}",
                        status=409, code="output_overlap", detail={"cell": list(out_cell)})
                output_cells.add(out_cell)
                cell_owner_block[out_cell] = block_id
                cell_origin[out_cell] = {
                    "source_cell": src,
                    "block": block,
                    "source_to_output": (transform, offset, (rmin_x, rmin_y)),
                }
                # carry every source outer edge that belongs to a used cell
                for side in SIDES:
                    color = source_edge_map.get((src, side))
                    if color is None:
                        continue
                    rotated_side = side_map[side]
                    out_side_cell = (out_cell[0], out_cell[1])
                    block_inherited[(out_side_cell, rotated_side)] = color
                    inherited[(out_side_cell, rotated_side)] = color
            block_source_edges[block_id] = block_inherited

        if not _is_connected(output_cells):
            raise RemakeError(f"output piece {piece_id} must be edge-connected",
                              code="output_not_connected")

        # ---- classify every boundary edge and validate splices ---------------------
        edge_colors: list[dict[str, Any]] = []
        boundary_origin: dict[tuple[tuple[int, int], str], str] = {}
        splice_pairs: list[dict[str, Any]] = []
        for cell in sorted(output_cells):
            for side in SIDES:
                dx, dy = SIDE_VECTOR[side]
                neighbour = (cell[0] + dx, cell[1] + dy)
                eid = edge_id(cell, side)
                if neighbour in output_cells:
                    # internal edge: only interesting when it joins two blocks
                    owner_a = cell_owner_block[cell]
                    owner_b = cell_owner_block[neighbour]
                    if owner_a != owner_b:
                        opposite = {"N": "S", "S": "N", "E": "W", "W": "E"}[side]
                        color_a = _splice_side_color(inherited, cut_edges_input, cell, side)
                        color_b = _splice_side_color(
                            inherited, cut_edges_input, neighbour, opposite)
                        splice_pairs.append({
                            "edge": [eid[0], eid[1], eid[2]],
                            "blocks": [owner_a, owner_b],
                            "color_a": color_a, "color_b": color_b,
                        })
                        if color_a is None or color_b is None:
                            raise RemakeError(
                                f"splice between {owner_a} and {owner_b} at {eid} needs a colour "
                                "on both cut sides", code="splice_color_missing")
                        if color_a != color_b:
                            raise RemakeError(
                                f"spliced sides at {eid} have different colours {color_a!r}/{color_b!r}",
                                status=409, code="splice_color_mismatch",
                                detail={"edge": [eid[0], eid[1], eid[2]],
                                        "colors": [color_a, color_b]})
                    continue
                # boundary edge of the output piece
                key = (cell, side)
                if key in inherited:
                    if key in cut_edges_input and cut_edges_input[key] != inherited[key]:
                        raise RemakeError(
                            f"cut edge {key} recolours an inherited original outer edge",
                            code="inherited_edge_recolor")
                    edge_colors.append({"cell": list(cell), "side": side, "color": inherited[key]})
                    boundary_origin[key] = "inherited"
                elif key in cut_edges_input:
                    edge_colors.append({"cell": list(cell), "side": side,
                                        "color": cut_edges_input[key]})
                    boundary_origin[key] = "cut"
                else:
                    raise RemakeError(
                        f"output {piece_id} boundary edge cell {list(cell)} {side} has no colour; "
                        "record a cut edge colour or keep the inherited outer colour",
                        code="boundary_edge_missing_color",
                        detail={"cell": list(cell), "side": side})

        # cut_edges that point at a non-boundary, non-splice edge are meaningless
        for key in cut_edges_input:
            cell, side = key
            if cell not in output_cells:
                raise RemakeError(f"cut edge {key} references a cell not in output {piece_id}",
                                  code="cut_edge_outside_output")
            dx, dy = SIDE_VECTOR[side]
            neighbour = (cell[0] + dx, cell[1] + dy)
            if neighbour in output_cells and cell_owner_block[cell] == cell_owner_block[neighbour]:
                raise RemakeError(
                    f"cut edge {key} lies inside one connected block; unit edges inside a block "
                    "are never cut", code="cut_edge_inside_block")

        # ---- build the validated output template -----------------------------------
        norm_cells, out_min_x, out_min_y = normalize_cells(output_cells)
        normalized_colors: list[dict[str, Any]] = []
        for edge in edge_colors:
            normalized_colors.append({
                "cell": [edge["cell"][0] - out_min_x, edge["cell"][1] - out_min_y],
                "side": edge["side"],
                "color": edge["color"],
            })
        allowed = output.get("allowed_transforms") or list(ROTATION_TRANSFORMS)
        allowed = [a for a in allowed if a in ROTATION_TRANSFORMS]
        if not allowed:
            raise RemakeError(f"output {piece_id} allowed_transforms must contain a rotation")
        template_payload = {
            "id": str(output.get("template_id") or f"T-RM-{piece_id}"),
            "code": str(output.get("template_code") or f"T-RM-{piece_id}"),
            "name": str(output.get("template_name") or f"再制片 {piece_id} 实物模板"),
            "shape": [list(c) for c in norm_cells],
            "edge_colors": normalized_colors,
            "allowed_transforms": allowed,
            "version": 1,
        }
        template = validate_template(template_payload)

        # ---- consumption rows (the service turns these into provenance) -------------
        output_consumptions: list[dict[str, Any]] = []
        for out_cell in sorted(output_cells):
            info = cell_origin[out_cell]
            block = info["block"]
            src_cell = info["source_cell"]
            norm_out = (out_cell[0] - out_min_x, out_cell[1] - out_min_y)
            if block["kind"] == "block":
                origin = block["provenance"]["cells"][str(list(src_cell))]
                chain_step = {
                    "job_id": job_id,
                    "from_return_id": block["return_id"],
                    "from_piece_id": block["origin_piece_id"],
                    "from_cell": list(src_cell),
                    "transform": block["transform"],
                    "output_piece_id": piece_id,
                    "output_cell": list(norm_out),
                }
                chain = [*origin.get("chain", []), chain_step]
                output_consumptions.append({
                    "kind": "return_cell",
                    "block_id": block["block_id"],
                    "return_id": block["return_id"],
                    "input_piece_id": block["origin_piece_id"],
                    "cell": list(src_cell),
                    "disposition": "consumed",
                    "output_piece_id": piece_id,
                    "output_cell": list(norm_out),
                    "transform": block["transform"],
                    "origin_return_id": origin["origin_return_id"],
                    "origin_piece_id": origin["origin_piece_id"],
                    "origin_cell": origin["origin_cell"],
                })
            else:
                # Whole remade piece: the service resolves the origin chain from
                # piece_provenance of the consumed piece.
                output_consumptions.append({
                    "kind": "whole_piece_cell",
                    "block_id": block["block_id"],
                    "return_id": None,
                    "input_piece_id": block["piece_id"],
                    "cell": list(src_cell),
                    "disposition": "consumed",
                    "output_piece_id": piece_id,
                    "output_cell": list(norm_out),
                    "whole_source_piece_id": block["whole_provenance_piece_id"],
                })
        output_results.append({
            "piece_id": piece_id,
            "template_id": template["id"],
            "template": template,
            "cells": [list(c) for c in norm_cells],
            "edge_colors": normalized_colors,
            "allowed_transforms": allowed,
            "boundary_origin": {f"{k[0][0]},{k[0][1]}:{k[1]}": v for k, v in boundary_origin.items()},
            "splices": splice_pairs,
            "consumptions": output_consumptions,
            "block_ids": [str(r.get("block_id")) for r in block_refs],
        })
        all_consumptions.extend(output_consumptions)

    # direct recycle: every cell of a whole input must be consumed or scrapped
    for block in resolved_blocks.values():
        if block["kind"] != "whole_piece":
            continue
        piece_id = block["piece_id"]
        snapshot_cells = {_as_cell(c) for c in block["snapshot"]["cells"]}
        used = {_as_cell(c["cell"]) for c in all_consumptions
                if c.get("input_piece_id") == piece_id}
        scrapped = whole_scrap.get(piece_id, set())
        overlap = used & scrapped
        if overlap:
            raise RemakeError(
                f"whole piece {piece_id} cell {sorted(overlap)} is both consumed and scrapped",
                code="cell_double_use")
        missing = sorted(snapshot_cells - used - scrapped)
        if missing:
            raise RemakeError(
                f"direct recycle of whole piece {piece_id} must put every cell in an output or "
                f"explicitly scrap it; unaccounted={missing}",
                code="whole_piece_not_fully_consumed", detail={"cells": missing})

    return {
        "job_id": job_id,
        "direct_recycle": direct_recycle,
        "planned_cells": {rid: sorted(cells) for rid, cells in planned_cells.items()},
        "scrap_cells": {rid: sorted(cells) for rid, cells in scrap_requests.items()},
        "whole_scrap_cells": {pid: sorted(cells) for pid, cells in whole_scrap.items()},
        "whole_input_pieces": sorted(whole_input_pieces),
        "outputs": output_results,
        "consumptions": all_consumptions,
        "request_hash": canonical_request_hash(request),
    }


def _safe_get_return(get_return: Any, return_id: str) -> dict[str, Any]:
    try:
        record = get_return(return_id)
    except KeyError as exc:
        raise RemakeError(f"return stock {return_id} not found", status=404,
                          code="return_not_found") from exc
    if record is None:
        raise RemakeError(f"return stock {return_id} not found", status=404,
                          code="return_not_found")
    return record


def _safe_get_piece(get_piece: Any, piece_id: str) -> dict[str, Any]:
    try:
        piece = get_piece(piece_id)
    except KeyError as exc:
        raise RemakeError(f"piece {piece_id} not found", status=404,
                          code="piece_not_found") from exc
    if piece is None:
        raise RemakeError(f"piece {piece_id} not found", status=404, code="piece_not_found")
    return piece


def self_provenance(record: dict[str, Any]) -> dict[str, Any]:
    """Build the per-cell provenance stored when a return stock is received."""
    snapshot = normalize_snapshot(json.loads(record["physical_snapshot_json"]))
    cells = {
        str(list(_as_cell(cell))): {
            "origin_return_id": record["return_id"],
            "origin_piece_id": record["piece_id"],
            "origin_cell": list(_as_cell(cell)),
            "chain": [{
                "step": "initial_return",
                "return_id": record["return_id"],
                "piece_id": record["piece_id"],
                "cell": list(_as_cell(cell)),
                "removal_event_id": record["removal_event_id"],
            }],
        }
        for cell in snapshot["cells"]
    }
    return {"return_id": record["return_id"], "piece_id": record["piece_id"], "cells": cells}
