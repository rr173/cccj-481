"""Constraint solver for the installation table."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .geometry import (
    PlacedPiece,
    expand_placement,
    normalize_edge_requirements,
    normalize_required_seams,
    parse_edge_key,
    rectangle_cells,
)


def placed_from_dict(data: dict[str, Any]) -> PlacedPiece:
    colors = {}
    for key, color in (data.get("segment_colors") or {}).items():
        colors[parse_edge_key(key)] = str(color)
    anchor = tuple(data.get("anchor", [0, 0]))
    cells = tuple(tuple(c) for c in data.get("cells", []))
    return PlacedPiece(
        placement_id=str(data["placement_id"]),
        piece_id=str(data["piece_id"]),
        maker_id=str(data.get("maker_id", "")),
        template_id=str(data.get("template_id", "")),
        transform=str(data.get("transform", "identity")),
        anchor=(int(anchor[0]), int(anchor[1])),
        cells=cells,
        segment_colors=colors,
        piece_condition=str(data.get("piece_condition", "ok")),
    )


def _conflict(code: str, message: str, **extra: Any) -> dict[str, Any]:
    result = {"code": code, "message": message}
    result.update(extra)
    return result


def _validate_fixed_edges(
    fixed: list[PlacedPiece],
    frame_req: dict[tuple[str, int, int], str],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    color_owner: dict[tuple[str, int, int], list[tuple[str, str]]] = defaultdict(list)
    color_value: dict[tuple[str, int, int], str] = {}

    for piece in fixed:
        for eid, color in piece.segment_colors.items():
            color_owner[eid].append((piece.placement_id, piece.piece_id))
            if eid in color_value and color_value[eid] != color:
                conflicts.append(_conflict(
                    "laid_edge_color_mismatch",
                    f"已铺片 {piece.piece_id} 的边与既有铺片颜色冲突",
                    edge=eid,
                    pieces=sorted({pid for _, pid in color_owner[eid]}),
                ))
            color_value[eid] = color
            if eid in frame_req and frame_req[eid] != color:
                conflicts.append(_conflict(
                    "laid_outer_frame_mismatch",
                    f"已铺片 {piece.piece_id} 的外边不符合外框登记颜色",
                    edge=eid,
                    expected=frame_req[eid],
                    actual=color,
                    piece_id=piece.piece_id,
                ))

    # A repeated mismatch can be reported twice for the same edge; dedupe by
    # code/edge/piece.
    unique: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in conflicts:
        key = (item["code"], item.get("edge"), item.get("piece_id"), item.get("pieces"))
        unique[key] = item
    return list(unique.values())


def solve_configuration(
    zone: dict[str, Any],
    fixed: list[dict[str, Any] | PlacedPiece] | None = None,
    catalog: list[dict[str, Any]] | None = None,
    exclude_piece_ids: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Find a completion preserving every actually laid placement.

    ``fixed`` are records produced by explicit lay events.  Planned-but-not-laid
    placements are never passed here; they are discarded when a new plan is
    created.
    """
    fixed_pieces: list[PlacedPiece] = [
        item if isinstance(item, PlacedPiece) else placed_from_dict(item)
        for item in (fixed or [])
    ]
    excluded = {str(x) for x in (exclude_piece_ids or [])}

    bounds = zone["bounds"]
    all_cells = rectangle_cells(bounds)
    maintenance = {tuple(c) for c in zone.get("maintenance_cells", [])}
    unknown_maintenance = maintenance - all_cells
    if unknown_maintenance:
        return {
            "complete": False,
            "status": "invalid_zone",
            "conflicts": [_conflict(
                "maintenance_outside_grid",
                "检修空格坐标超出登记格网",
                cells=sorted(map(list, unknown_maintenance)),
            )],
            "manual_removals": [],
            "gaps": [],
            "new_placements": [],
            "fixed_placements": [p.to_dict() for p in fixed_pieces],
        }

    required = set(all_cells) - maintenance
    frame_req = normalize_edge_requirements(zone.get("outer_frame"))
    required_seams = normalize_required_seams(zone.get("mandatory_seams"))

    manual_removals: list[dict[str, Any]] = []
    hard_conflicts: list[dict[str, Any]] = []
    removal_piece_ids: set[str] = set()

    for piece in fixed_pieces:
        overlap_hatch = sorted(set(piece.cells) & maintenance)
        outside = sorted(set(piece.cells) - all_cells)
        reasons: list[str] = []
        if piece.piece_condition != "ok":
            reasons.append("毯片缺损")
        if overlap_hatch:
            reasons.append("覆盖了新登记检修口")
        if outside:
            reasons.append("超出登记外框格网")
        if reasons:
            removal = {
                "placement_id": piece.placement_id,
                "piece_id": piece.piece_id,
                "maker_id": piece.maker_id,
                "template_id": piece.template_id,
                "reason": "；".join(reasons),
                "cells": [list(c) for c in piece.cells],
                "conflict_cells": [list(c) for c in (overlap_hatch or outside)],
                "action": "人工拆除该已铺片后才能空出位置；拆除记录以安装台 /remove 为准",
            }
            manual_removals.append(removal)
            removal_piece_ids.add(piece.piece_id)
            hard_conflicts.append(_conflict(
                "laid_piece_requires_manual_removal",
                f"已铺片 {piece.piece_id} 需要人工拆改：{removal['reason']}",
                **{k: v for k, v in removal.items() if k != "action"},
            ))

    hard_conflicts.extend(_validate_fixed_edges(fixed_pieces, frame_req))
    # Edge conflicts also name laid pieces that must be removed/re-laid.
    for conflict in hard_conflicts:
        if conflict["code"] in {"laid_edge_color_mismatch", "laid_outer_frame_mismatch"}:
            pid = conflict.get("piece_id") or (conflict.get("pieces") or [None])[0]
            if pid and pid not in removal_piece_ids:
                piece = next((p for p in fixed_pieces if p.piece_id == pid), None)
                if piece:
                    manual_removals.append({
                        "placement_id": piece.placement_id,
                        "piece_id": piece.piece_id,
                        "maker_id": piece.maker_id,
                        "template_id": piece.template_id,
                        "reason": conflict["message"],
                        "cells": [list(c) for c in piece.cells],
                        "conflict_cells": [],
                        "action": "人工拆除并重新选配；只有实际拆除才释放格位",
                    })
                    removal_piece_ids.add(pid)

    fixed_covered: set[tuple[int, int]] = set()
    for piece in fixed_pieces:
        fixed_covered.update(piece.cells)

    # Cells of pieces that are already condemned but not actually removed are
    # still occupied in the table state.  They are reported as gaps after the
    # required manual removal, not silently reused.
    condemned_cells: set[tuple[int, int]] = set()
    for removal in manual_removals:
        condemned_cells.update(tuple(c) for c in removal.get("cells", []))

    remaining = required - fixed_covered
    initial_edge_colors: dict[tuple[str, int, int], str] = {}
    edge_owners: dict[tuple[str, int, int], list[tuple[str, str]]] = defaultdict(list)
    for piece in fixed_pieces:
        for eid, color in piece.segment_colors.items():
            initial_edge_colors[eid] = color
            edge_owners[eid].append((piece.placement_id, piece.piece_id))

    candidates: list[PlacedPiece] = []
    candidate_index: dict[tuple[tuple[int, int], ...], list[PlacedPiece]] = defaultdict(list)
    for entry in catalog or []:
        piece = entry.get("piece", entry)
        template = entry.get("template")
        if template is None:
            continue
        pid = str(piece.get("piece_id", ""))
        if not pid or pid in excluded or pid in removal_piece_ids:
            continue
        if str(piece.get("condition", "ok")) != "ok":
            excluded.add(pid)
            continue
        # A piece already recorded as installed is never a new candidate.
        if pid in {p.piece_id for p in fixed_pieces}:
            continue
        try:
            normalized_template = template
            # Templates coming from HTTP are already validated/stored normalized.
            for transform in template.get("allowed_transforms", ["identity"]):
                # Use the template shape's extents after transform indirectly by
                # trying anchor range from bounds against expanded cells.
                for ax in range(int(bounds["min_x"]) - 2, int(bounds["max_x"]) + 3):
                    for ay in range(int(bounds["min_y"]) - 2, int(bounds["max_y"]) + 3):
                        expanded = expand_placement(
                            placement_id=f"candidate-{len(candidates)+1}",
                            piece=piece,
                            template=normalized_template,
                            transform=transform,
                            anchor=(ax, ay),
                            condition=str(piece.get("condition", "ok")),
                        )
                        cells_set = set(expanded.cells)
                        if not cells_set.isdisjoint(maintenance):
                            continue
                        if not cells_set.issubset(all_cells):
                            continue
                        if not cells_set.isdisjoint(fixed_covered):
                            continue
                        candidates.append(expanded)
                        for cell in expanded.cells:
                            candidate_index[cell].append(expanded)
        except (KeyError, ValueError, TypeError) as exc:
            hard_conflicts.append(_conflict(
                "bad_template", f"模板 {template.get('id')} 无法展开：{exc}",
                template_id=template.get("id"),
            ))

    # Deduplicate identical candidate expansions and keep deterministic order.
    seen_candidate: set[tuple[str, str, int, int, tuple[tuple[int, int], ...]]] = set()
    unique_candidates: list[PlacedPiece] = []
    for cand in candidates:
        key = (cand.piece_id, cand.transform, cand.anchor[0], cand.anchor[1], cand.cells)
        if key not in seen_candidate:
            seen_candidate.add(key)
            unique_candidates.append(cand)
    candidates = unique_candidates

    def edge_compatible(cand: PlacedPiece, colors: dict[tuple[str, int, int], str]) -> str | None:
        for eid, color in cand.segment_colors.items():
            if eid in frame_req and frame_req[eid] != color:
                return f"outer frame colour mismatch at {eid}: {color} != {frame_req[eid]}"
            if eid in colors and colors[eid] != color:
                return f"joining edge colour mismatch at {eid}: {color} != {colors[eid]}"
        return None

    search_failures: list[dict[str, Any]] = []
    chosen: list[PlacedPiece] = []
    fixed_piece_ids = {p.piece_id for p in fixed_pieces}
    # Candidate identity is its list position; recursion mutates chosen only on
    # successful branches and copies the edge map/used-piece set.  State size is
    # tiny here.
    def search(uncovered: set[tuple[int, int]], colors: dict[tuple[str, int, int], str],
               owners: dict[tuple[str, int, int], list[tuple[str, str]]],
               used_piece_ids: set[str]) -> bool:
        if not uncovered:
            return True

        # MRV: choose the uncovered cell with the fewest locally compatible
        # candidates under the current edge colour map.
        target = min(
            uncovered,
            key=lambda cell: sum(
                1 for cand in candidate_index.get(cell, [])
                if cand.piece_id not in used_piece_ids
                and set(cand.cells).issubset(uncovered)
                and edge_compatible(cand, colors) is None
            ),
        )
        feasible: list[tuple[int, PlacedPiece, str | None]] = []
        for cand in candidate_index.get(target, []):
            if cand.piece_id in used_piece_ids:
                continue
            if any(cell not in uncovered for cell in cand.cells):
                continue
            reason = edge_compatible(cand, colors)
            feasible.append((0 if reason is None else 1, cand, reason))
        feasible.sort(key=lambda item: (item[0], item[1].piece_id, item[1].transform, item[1].anchor))

        if not feasible or feasible[0][0] == 1:
            reasons = sorted({r for _, _, r in feasible if r})
            search_failures.append({
                "cell": list(target),
                "candidate_count": len(feasible),
                "reasons": reasons[:5],
            })
            return False

        for _, cand, _ in feasible:
            # Ensure no overlap with cells already covered by another choice.
            if any(cell not in uncovered for cell in cand.cells):
                continue
            new_uncovered = uncovered - set(cand.cells)
            new_colors = dict(colors)
            new_owners = {k: list(v) for k, v in owners.items()}
            new_used_piece_ids = set(used_piece_ids)
            new_used_piece_ids.add(cand.piece_id)
            ok = True
            for eid, color in cand.segment_colors.items():
                if eid in new_colors and new_colors[eid] != color:
                    ok = False
                    break
                new_colors[eid] = color
                new_owners.setdefault(eid, []).append((cand.placement_id, cand.piece_id))
            if not ok:
                continue
            chosen.append(cand)
            if search(new_uncovered, new_colors, new_owners, new_used_piece_ids):
                return True
            chosen.pop()
        return False

    # Initial uncovered excludes fixed-covered cells.  Candidate generation
    # already excludes fixed pieces/cells; selected overlap is handled in recursion.
    search_ok = search(set(remaining), dict(initial_edge_colors), edge_owners, set(fixed_piece_ids))

    new_placements = [p.to_dict() for p in chosen]
    all_placements = [p.to_dict() for p in fixed_pieces] + new_placements

    conflicts = list(hard_conflicts)
    manual = list(manual_removals)

    seam_problems: list[dict[str, Any]] = []
    final_owners: dict[tuple[str, int, int], set[str]] = defaultdict(set)
    final_colors: dict[tuple[str, int, int], str] = {}
    for placed in fixed_pieces + chosen:
        for eid, color in placed.segment_colors.items():
            # A mandatory seam is between two distinct physical cut pieces.
            final_owners[eid].add(placed.piece_id)
            final_colors.setdefault(eid, color)
    for eid in required_seams:
        owner_count = len(final_owners.get(eid, set()))
        if owner_count != 2:
            seam_problems.append(_conflict(
                "mandatory_seam_not_between_two_pieces",
                f"必须接续纹样边 {edge_descriptor_text(eid)} 未落在两个不同裁片之间",
                edge={"kind": eid[0], "a": eid[1], "b": eid[2]},
                owner_piece_count=owner_count,
                owner_piece_ids=sorted(final_owners.get(eid, set())),
            ))
    for problem in seam_problems:
        conflicts.append(problem)

    solved_coverage = set(fixed_covered) | {c for p in chosen for c in p.cells}
    unresolved = sorted(required - solved_coverage)
    # Condemned laid cells are physically occupied but are reported as cells to
    # reopen after manual removal.
    gap_cells = sorted(set(unresolved) | (condemned_cells & required))

    complete = search_ok and not conflicts and not unresolved
    status = "complete" if complete else ("needs_manual_work" if manual else "no_solution")

    if not search_ok and not manual:
        conflicts.append(_conflict(
            "no_configuration",
            "在整数格、外框颜色、必接纹样边和现有实片限制下找不到完整配置",
            unresolved_cells=[list(c) for c in sorted(remaining)],
            search_dead_ends=search_failures[-5:],
        ))
    elif not search_ok and manual:
        conflicts.append(_conflict(
            "completion_blocked_by_laid_pieces",
            "未铺区域可尝试续铺，但被需人工拆改的已铺片/缺口阻断完整方案",
            unresolved_cells=[list(c) for c in unresolved],
            search_dead_ends=search_failures[-5:],
        ))

    return {
        "complete": complete,
        "status": status,
        "zone_id": zone.get("zone_id"),
        "required_cell_count": len(required),
        "covered_cell_count": len(required & solved_coverage),
        "gaps": [list(c) for c in gap_cells],
        "manual_removals": manual,
        "conflicts": conflicts,
        "new_placements": new_placements,
        "placements": all_placements,
        "fixed_placements": [p.to_dict() for p in fixed_pieces],
        "diagnostics": {
            "candidate_count": len(candidates),
            "remaining_cells": [list(c) for c in sorted(remaining)],
            "search_dead_ends": search_failures[-10:],
        },
    }


def edge_descriptor_text(eid: tuple[str, int, int]) -> str:
    kind, a, b = eid
    if kind == "H":
        return f"horizontal y={b}, x={a}"
    return f"vertical x={a}, y={b}"
