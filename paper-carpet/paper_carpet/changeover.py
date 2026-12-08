"""Changeover work orders (换场工单) for the installation table.

Between two exhibitions the carpet already laid on the floor must be replaced
by a freshly specified arrangement.  This module turns the handler's target
partition, explicit target placements/orientations, usable boundary entrances
and a small back-room storage grid into one persistent, step-by-step work
order.

The planner jointly decides:

* the order of one-piece-at-a-time actions (remove / store / lay / dispatch),
* a flat, rotation-only storage slot for every relocated retained piece,
* a walkable bare-floor route (or a direct door operation) for every action.

Every confirmation writes the same lay/remove ledger tables as the ordinary
HTTP endpoints, updates the storage ledger and advances the single current
step inside one SQLite transaction.  All state lives in the install database,
so killing and restarting the process resumes the same order.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from .geometry import (
    SIDES,
    SIDE_VECTOR,
    TRANSFORM_SIDES,
    TRANSFORM_FNS,
    PlacedPiece,
    edge_id,
    edge_key_to_str,
    expand_placement,
    normalize_cells,
    norm_cell,
    normalize_edge_requirements,
    normalize_required_seams,
)
from .http_common import HttpError
from .solver import placed_from_dict

# Storage handling may only translate and apply right-angle rotations; flips
# are forbidden because every stored piece stays front-side up.
STORAGE_ROTATIONS = ["identity", "rotate90", "rotate180", "rotate270"]

HALL_MAX_SPAN = 12          # 展区最多 12×12 格
STORAGE_MAX_W = 4           # 暂存格在 4×6 的格网内
STORAGE_MAX_H = 6
MAX_ACTIONABLE_PIECES = 8   # 每次编排最多 8 张需要移动/进场/退场的实片

ACTIVE_STATUSES = ("published", "in_progress")


class ChangeoverError(HttpError):
    """A request that cannot be served (maps to an HTTP status)."""

    def __init__(self, status: int, message: str, body: dict[str, Any] | None = None):
        super().__init__(status, message, body or {"code": "changeover_error", "message": message})


def blocker(code: str, message: str = "", **details: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message or code}
    item.update(details)
    return item


# ---------------------------------------------------------------------------
# Small geometry helpers
# ---------------------------------------------------------------------------

def cell_set(cells: Any) -> set[tuple[int, int]]:
    return {norm_cell(c) for c in cells or []}


def parse_storage_spec(spec: dict[str, Any] | None) -> set[tuple[int, int]]:
    """Return the explicit integer storage cells and enforce the 4×6 envelope."""
    if not isinstance(spec, dict):
        raise ChangeoverError(400, "换场请求缺少 storage（后场可暂存整数格）",
                              blocker("storage_required", "storage 必须给出 cells 或 bounds"))
    cells: set[tuple[int, int]] = set()
    if isinstance(spec.get("cells"), list) and spec["cells"]:
        for raw in spec["cells"]:
            c = norm_cell(raw)
            if len(raw) != 2:
                raise ChangeoverError(400, f"暂存格坐标必须是 [x,y]: {raw!r}")
            cells.add(c)
    elif isinstance(spec.get("bounds"), dict):
        b = spec["bounds"]
        try:
            x0, x1 = int(b["min_x"]), int(b["max_x"])
            y0, y1 = int(b["min_y"]), int(b["max_y"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ChangeoverError(400, f"storage.bounds 非法: {exc}") from exc
        if x0 > x1 or y0 > y1:
            raise ChangeoverError(400, "storage.bounds min 大于 max")
        cells = {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}
    else:
        raise ChangeoverError(400, "storage 必须包含非空 cells 或 bounds")

    xs = [x for x, _ in cells]
    ys = [y for _, y in cells]
    width = max(xs) - min(xs) + 1
    height = max(ys) - min(ys) + 1
    if width > STORAGE_MAX_W or height > STORAGE_MAX_H:
        raise ChangeoverError(400,
                              f"暂存格范围 {width}×{height} 超出 4×6 格网上限",
                              blocker("storage_grid_too_large",
                                      "暂存格必须落在 4×6 格网内",
                                      width=width, height=height,
                                      max_width=STORAGE_MAX_W, max_height=STORAGE_MAX_H))
    return cells


def parse_entrances(raw_edges: Any, bounds: dict[str, int]) -> list[dict[str, Any]]:
    """Normalise registered boundary unit edges that workers may enter through.

    Each entrance is ``{"cell": [x, y], "side": "N|E|S|W"}`` where ``cell`` is
    the hall cell owning the boundary edge.  The edge must lie on the bounds
    rectangle boundary.
    """
    if not isinstance(raw_edges, list) or not raw_edges:
        raise ChangeoverError(400, "换场请求缺少 entry_edges（可进出的边界单位边）",
                              blocker("entrances_required", "至少登记一条入口边界单位边"))
    x0, x1 = int(bounds["min_x"]), int(bounds["max_x"])
    y0, y1 = int(bounds["min_y"]), int(bounds["max_y"])
    all_cells = {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for item in raw_edges:
        eid = None
        inside: tuple[int, int] | None = None
        side: str | None = None
        if isinstance(item, dict) and isinstance(item.get("edge"), list) and len(item["edge"]) == 3:
            kind, a, b = str(item["edge"][0]), int(item["edge"][1]), int(item["edge"][2])
            eid = (kind, a, b)
            # Canonical descriptor: H edge -> lower cell's N side; V edge ->
            # left cell's E side.  Recover the hall-side owning cell from the
            # request when possible; otherwise use the canonical cell.
            if kind == "H":
                inside = (a, b - 1)
                side = "N"
            else:
                inside = (a - 1, b)
                side = "E"
        elif isinstance(item, dict) and "cell" in item and "side" in item:
            inside = norm_cell(item["cell"])
            side = str(item["side"]).upper()
            if side not in SIDES:
                raise ChangeoverError(400, f"入口边方向非法: {item}")
            eid = edge_id(inside, side)
        else:
            raise ChangeoverError(400, f"入口边格式无法识别: {item!r}")
        if eid in seen:
            continue
        seen.add(eid)
        if inside not in all_cells:
            raise ChangeoverError(400,
                                  f"入口边 {edge_key_to_str(eid)} 的场内侧格 {list(inside)} 不在分区格网内",
                                  blocker("entrance_outside_zone", "入口必须是展区边界单位边",
                                          edge=edge_key_to_str(eid), inside_cell=list(inside)))
        dx, dy = SIDE_VECTOR[side]
        outside_neighbour = (inside[0] + dx, inside[1] + dy)
        if outside_neighbour in all_cells:
            raise ChangeoverError(400,
                                  f"入口边 {edge_key_to_str(eid)} 不是分区边界边（外侧邻格 "
                                  f"{list(outside_neighbour)} 仍在格网内）",
                                  blocker("entrance_not_boundary", "入口必须位于分区外框边界",
                                          edge=edge_key_to_str(eid)))
        result.append({
            "edge_key": edge_key_to_str(eid),
            "eid": eid,
            "inside_cell": list(inside),
            "side": side,
            "descriptor": {"cell": list(inside), "side": side},
        })
    return result


def zone_required_cells(zone: dict[str, Any]) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    b = zone["bounds"]
    all_cells = {(x, y) for x in range(int(b["min_x"]), int(b["max_x"]) + 1)
                 for y in range(int(b["min_y"]), int(b["max_y"]) + 1)}
    maintenance = cell_set(zone.get("maintenance_cells", []))
    unknown = maintenance - all_cells
    if unknown:
        raise ChangeoverError(400, f"检修格超出分区格网: {sorted(map(list, unknown))}",
                              blocker("maintenance_outside_grid", "检修空格必须在 bounds 内",
                                      cells=sorted(map(list, unknown))))
    width = int(b["max_x"]) - int(b["min_x"]) + 1
    height = int(b["max_y"]) - int(b["min_y"]) + 1
    if width > HALL_MAX_SPAN or height > HALL_MAX_SPAN:
        raise ChangeoverError(400, f"展区格网 {width}×{height} 超过 12×12 上限",
                              blocker("zone_too_large", "展区最多 12×12 格", width=width, height=height))
    return all_cells - maintenance, maintenance


def perimeter_edges(cells: set[tuple[int, int]]) -> set[tuple[str, int, int]]:
    edges: set[tuple[str, int, int]] = set()
    for cell in cells:
        x, y = cell
        for side in SIDES:
            dx, dy = SIDE_VECTOR[side]
            if (x + dx, y + dy) not in cells:
                edges.add(edge_id(cell, side))
    return edges


def reachability_witness(
    entrances: list[dict[str, Any]],
    walkable: set[tuple[int, int]],
    op_cells: set[tuple[int, int]],
) -> dict[str, Any] | None:
    """Find how workers reach one edge of an operation position.

    Returns a witness ``{mode, entrance, path, approach_cell}`` or ``None`` when
    no legal approach exists.  The walkable set already excludes every covered
    cell and the operation's own cells.
    """
    op_edges = perimeter_edges(op_cells)
    # Direct door operation: a registered entrance is itself a perimeter edge
    # of the piece being handled.
    for ent in entrances:
        if ent["eid"] in op_edges:
            return {
                "mode": "door",
                "entrance": ent["edge_key"],
                "entrance_descriptor": ent["descriptor"],
                "path": [],
                "approach_cell": None,
                "note": "入口正对本次操作片边，可在门口直接操作",
            }

    op_set = set(op_cells)
    for ent in entrances:
        start = tuple(ent["inside_cell"])
        if start not in walkable:
            continue
        # BFS over bare, non-maintenance cells.
        parent: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
        queue = [start]
        hit: tuple[int, int] | None = None
        head = 0
        while head < len(queue):
            cur = queue[head]
            head += 1
            x, y = cur
            if any((x + dx, y + dy) in op_set for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))):
                hit = cur
                break
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nxt = (x + dx, y + dy)
                if nxt in walkable and nxt not in parent:
                    parent[nxt] = cur
                    queue.append(nxt)
        if hit is None:
            continue
        path: list[tuple[int, int]] = []
        cur: tuple[int, int] | None = hit
        while cur is not None:
            path.append(cur)
            cur = parent[cur]
        path.reverse()
        return {
            "mode": "walk",
            "entrance": ent["edge_key"],
            "entrance_descriptor": ent["descriptor"],
            "path": [list(c) for c in path],
            "approach_cell": list(hit),
            "note": "沿未被实片覆盖的非检修格共边步行至操作片边",
        }
    return None


# ---------------------------------------------------------------------------
# Physical piece records and target-rule validation
# ---------------------------------------------------------------------------

@dataclass
class PieceRecord:
    piece_id: str
    maker_id: str
    template_id: str
    template: dict[str, Any]
    condition: str
    source: str

    @property
    def shape(self) -> list[tuple[int, int]]:
        return [norm_cell(c) for c in self.template["shape"]]

    @property
    def allowed_transforms(self) -> list[str]:
        return list(self.template.get("allowed_transforms") or ["identity"])


def build_physical_index(service: Any) -> tuple[dict[str, PieceRecord], list[str]]:
    """Resolve every registered physical piece from live catalogs and cache."""
    index: dict[str, PieceRecord] = {}
    errors: list[str] = []
    try:
        catalogs, catalog_errors = service.fetch_catalogs()
        errors.extend(f"{mid}: {err}" for mid, err in catalog_errors.items())
    except Exception as exc:  # noqa: BLE001 - catalog aggregation must not kill planning
        catalogs = {}
        errors.append(f"catalog fetch failed: {type(exc).__name__}: {exc}")
    for maker_id, catalog in catalogs.items():
        if not isinstance(catalog, dict):
            continue
        for piece in catalog.get("pieces", []) or []:
            template = piece.get("template")
            pid = str(piece.get("piece_id", ""))
            if not pid or not template:
                continue
            index[pid] = PieceRecord(
                piece_id=pid,
                maker_id=str(piece.get("maker_id") or maker_id),
                template_id=str(template.get("id") or piece.get("template_id") or ""),
                template=template,
                condition=str(piece.get("condition", "ok") or "ok"),
                source=f"catalog:{maker_id}",
            )
    # The install table keeps the last verified catalog snapshot; it is a
    # registered physical record even when a maker is temporarily unreachable.
    with service.lock:
        rows = service.conn.execute("SELECT maker_id, catalog_json FROM catalog_cache").fetchall()
    for row in rows:
        try:
            catalog = json.loads(row["catalog_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        maker_id = row["maker_id"]
        for piece in catalog.get("pieces", []) or []:
            pid = str(piece.get("piece_id", ""))
            template = piece.get("template")
            if not pid or not template or pid in index:
                continue
            index[pid] = PieceRecord(
                piece_id=pid,
                maker_id=str(piece.get("maker_id") or maker_id),
                template_id=str(template.get("id") or piece.get("template_id") or ""),
                template=template,
                condition=str(piece.get("condition", "ok") or "ok"),
                source=f"catalog_cache:{maker_id}",
            )
    return index, errors


def _pose_signature(placed: PlacedPiece) -> tuple[frozenset[tuple[int, int]], frozenset[tuple[str, int, int, str]]]:
    colors = {(eid, color) for eid, color in placed.segment_colors.items()}
    return frozenset(placed.cells), frozenset(colors)


def _laid_signature(placement_json: dict[str, Any]) -> tuple[frozenset[tuple[int, int]], frozenset[tuple[str, int, int, str]]]:
    placed = placed_from_dict(placement_json)
    return _pose_signature(placed)


def validate_target_arrangement(
    zone: dict[str, Any],
    target_reqs: list[dict[str, Any]],
    records: dict[str, PieceRecord],
    laid: dict[str, dict[str, Any]],
    stored: dict[str, dict[str, Any]],
    handover_pids: set[str],
    defect_ids: set[str],
    recall_excluded: dict[str, str],
) -> dict[str, Any]:
    """Check explicit targets against registered physical pieces and zone rules.

    Returns placements, classification and all machine-checkable blockers.
    """
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    required, maintenance = zone_required_cells(zone)
    frame_req = normalize_edge_requirements(zone.get("outer_frame"))
    required_seams = normalize_required_seams(zone.get("mandatory_seams"))
    bounds = zone["bounds"]
    all_cells = {(x, y) for x in range(int(bounds["min_x"]), int(bounds["max_x"]) + 1)
                 for y in range(int(bounds["min_y"]), int(bounds["max_y"]) + 1)}

    placements: dict[str, PlacedPiece] = {}
    req_by_pid: dict[str, dict[str, Any]] = {}
    for raw in target_reqs:
        pid = str(raw.get("piece_id") or "")
        if not pid:
            blockers.append(blocker("target_missing_piece_id", "目标条目缺少 piece_id", raw=raw))
            continue
        if pid in req_by_pid:
            blockers.append(blocker("duplicate_target_piece", f"目标中实片 {pid} 出现多次",
                                    piece_id=pid))
            continue
        req_by_pid[pid] = raw
        rec = records.get(pid)
        if rec is None:
            blockers.append(blocker(
                "physical_record_unavailable",
                f"目标实片 {pid} 没有安装台可核对的已登记实片格形/外缘记录",
                piece_id=pid,
            ))
            continue
        transform = str(raw.get("transform") or "identity")
        if transform not in TRANSFORM_FNS:
            blockers.append(blocker("unknown_transform", f"{pid}: 未知朝向 {transform}",
                                    piece_id=pid, transform=transform))
            continue
        if transform not in rec.allowed_transforms:
            blockers.append(blocker(
                "target_transform_not_allowed",
                f"实片 {pid} 的登记可用朝向不含 {transform}（可用：{rec.allowed_transforms}）",
                piece_id=pid, transform=transform, allowed_transforms=rec.allowed_transforms,
                template_id=rec.template_id,
            ))
            continue
        try:
            anchor = norm_cell(raw.get("anchor") or [0, 0])
            placed = expand_placement(
                placement_id=f"TARGET-{pid}",
                piece={"piece_id": pid, "maker_id": rec.maker_id},
                template=rec.template,
                transform=transform,
                anchor=anchor,
                condition=rec.condition,
            )
        except (KeyError, ValueError, TypeError) as exc:
            blockers.append(blocker("target_expand_failed", f"实片 {pid} 目标展开失败: {exc}",
                                    piece_id=pid))
            continue
        placements[pid] = placed
        cells = set(placed.cells)
        outside = sorted(cells - all_cells)
        on_maintenance = sorted(cells & maintenance)
        if outside:
            blockers.append(blocker("target_outside_bounds", f"{pid} 目标格超出分区格网",
                                    piece_id=pid, cells=outside))
        if on_maintenance:
            blockers.append(blocker("target_covers_maintenance", f"{pid} 目标压到检修格",
                                    piece_id=pid, cells=on_maintenance))

    # Pairwise target overlap and exact coverage.
    owner_cells: dict[tuple[int, int], list[str]] = {}
    for pid, placed in placements.items():
        for cell in placed.cells:
            owner_cells.setdefault(cell, []).append(pid)
    overlaps = {cell: pids for cell, pids in owner_cells.items() if len(pids) > 1}
    if overlaps:
        blockers.append(blocker(
            "target_overlap", "目标实片之间存在格位重叠",
            overlaps={f"{x},{y}": pids for (x, y), pids in sorted(overlaps.items())},
        ))
    target_cells = set(owner_cells)
    gaps = sorted(required - target_cells)
    extra = sorted(target_cells - required)
    if gaps:
        blockers.append(blocker("target_coverage_gap", "目标布置未覆盖全部应铺格",
                                gaps=[list(c) for c in gaps]))
    if extra:
        blockers.append(blocker("target_coverage_extra", "目标布置占用了检修格或格外格",
                                cells=[list(c) for c in extra]))

    # Edge rules over the explicit final arrangement.
    edge_owners: dict[tuple[str, int, int], list[tuple[str, str]]] = {}
    edge_colors: dict[tuple[str, int, int], str] = {}
    for pid, placed in placements.items():
        for eid, color in placed.segment_colors.items():
            edge_owners.setdefault(eid, []).append((pid, color))
            if eid in edge_colors and edge_colors[eid] != color:
                blockers.append(blocker(
                    "seam_color_mismatch",
                    f"目标接边颜色冲突 {edge_key_to_str(eid)}: {edge_colors[eid]} != {color}",
                    edge=edge_key_to_str(eid), pieces=sorted({p for p, _ in edge_owners[eid]}),
                ))
            edge_colors[eid] = color
            if eid in frame_req and frame_req[eid] != color:
                blockers.append(blocker(
                    "outer_frame_mismatch",
                    f"目标外框边 {edge_key_to_str(eid)} 颜色 {color} 不符合登记外框 {frame_req[eid]}",
                    edge=edge_key_to_str(eid), expected=frame_req[eid], actual=color, piece_id=pid,
                ))
    for eid, owners in edge_owners.items():
        colors = {c for _, c in owners}
        if len(colors) > 1:
            blockers.append(blocker("seam_color_mismatch",
                                    f"共边 {edge_key_to_str(eid)} 两侧颜色不一致",
                                    edge=edge_key_to_str(eid),
                                    owners=[{"piece_id": p, "color": c} for p, c in owners]))
    for eid in required_seams:
        pids = {p for p, _ in edge_owners.get(eid, [])}
        if len(pids) != 2:
            blockers.append(blocker(
                "mandatory_seam_not_between_two_pieces",
                f"必接边 {edge_key_to_str(eid)} 未落在两个不同目标实片之间",
                edge=edge_key_to_str(eid), owner_piece_ids=sorted(pids), owner_count=len(pids),
            ))

    # Classification against the actual ledger / storage state.
    kept: list[str] = []
    moves: list[str] = []
    relay: list[str] = []          # already in this order's storage, still wanted
    incoming: list[str] = []
    lay_class: set[str] = set()
    for pid, placed in placements.items():
        if pid in laid:
            if _laid_signature(laid[pid]) == _pose_signature(placed):
                kept.append(pid)
                continue
            moves.append(pid)
            lay_class.add(pid)
        elif pid in stored:
            relay.append(pid)
            lay_class.add(pid)
        else:
            incoming.append(pid)
            lay_class.add(pid)
            if pid not in handover_pids:
                blockers.append(blocker(
                    "incoming_handover_missing",
                    f"新进场实片 {pid} 在安装台没有可核对的实物移交回执",
                    piece_id=pid,
                    hint="先在制作站办理移交并把移交回执摄入安装台 /api/receipts/ingest",
                ))

    exits = sorted(pid for pid in laid if pid not in placements)
    dispatch = sorted(pid for pid in stored if pid not in placements)

    # Existing no-lay rules apply to every piece that will be laid anew.
    for pid in sorted(lay_class):
        rec = records.get(pid)
        if pid in defect_ids or (rec is not None and rec.condition == "defective"):
            blockers.append(blocker(
                "piece_defective", f"实片 {pid} 有缺损记录，适用禁铺规则，不能安排新铺设",
                piece_id=pid, rule="defective_no_lay"))
        if pid in recall_excluded:
            blockers.append(blocker(
                "recall_hold", f"实片 {pid} 涉及追缴案件（{recall_excluded[pid]}），暂停铺设",
                piece_id=pid, reason=recall_excluded[pid], rule="recall_hold"))
    for pid in kept:
        if pid in defect_ids:
            warnings.append(blocker("kept_piece_defective",
                                    f"原位保留片 {pid} 有缺损记录；本单不拆不铺，实物与状态原样保留",
                                    piece_id=pid))
        if pid in recall_excluded:
            warnings.append(blocker("kept_piece_recall_hold",
                                    f"原位保留片 {pid} 涉及追缴案件；本单不触碰，状态按实物保留",
                                    piece_id=pid, reason=recall_excluded[pid]))

    actionable = len(moves) + len(exits) + len(incoming) + len(dispatch)
    if actionable > MAX_ACTIONABLE_PIECES:
        blockers.append(blocker(
            "too_many_actionable_pieces",
            f"本次编排需要移动/进场/退场的实片共 {actionable} 张，超过每次最多 {MAX_ACTIONABLE_PIECES} 张",
            actionable=actionable, max=MAX_ACTIONABLE_PIECES,
            counts={"moves": len(moves), "exits": len(exits),
                    "incoming": len(incoming), "dispatch": len(dispatch)}))

    # Current laid footprints must belong to the target hall grid.
    for pid, placement in laid.items():
        cells = cell_set(placement.get("cells"))
        stray = sorted(cells - all_cells)
        if stray:
            blockers.append(blocker(
                "current_layout_outside_target_zone",
                f"当前已铺片 {pid} 的实格不在目标分区格网内，无法按本单通道编排",
                piece_id=pid, cells=stray))

    return {
        "placements": placements,
        "blockers": blockers,
        "warnings": warnings,
        "required_cells": sorted(required),
        "classification": {
            "kept": sorted(kept), "moves": sorted(moves), "relay": sorted(relay),
            "incoming": sorted(incoming), "exits": exits, "dispatch": dispatch,
        },
        "actionable_count": actionable,
    }


# ---------------------------------------------------------------------------
# Storage packing (rotation-only, one piece per grid cell)
# ---------------------------------------------------------------------------

def storage_slot_candidates(shape: list[tuple[int, int]], storage_cells: set[tuple[int, int]],
                            pin: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """All legal flat slots for one piece, optionally restricted to a pin."""
    sx = [x for x, _ in storage_cells]
    sy = [y for _, y in storage_cells]
    min_sx, max_sx = min(sx), max(sx)
    min_sy, max_sy = min(sy), max(sy)
    candidates: list[dict[str, Any]] = []
    rotations = [str(pin.get("transform"))] if pin else STORAGE_ROTATIONS
    for transform in rotations:
        if transform not in STORAGE_ROTATIONS:
            raise ChangeoverError(400, f"暂存只允许平移或直角旋转，收到朝向 {transform}",
                                  blocker("storage_transform_not_rotation",
                                          "暂存朝向只能是 identity/rotate90/rotate180/rotate270",
                                          transform=transform))
        transformed = [TRANSFORM_FNS[transform](x, y) for x, y in shape]
        normalized, _, _ = normalize_cells(transformed)
        norm_set = set(normalized)
        max_nx = max(x for x, _ in norm_set)
        max_ny = max(y for _, y in norm_set)
        if pin and pin.get("anchor") is not None:
            anchors = [norm_cell(pin["anchor"])]
        else:
            ax_lo = min_sx - max_nx
            ax_hi = max_sx
            ay_lo = min_sy - max_ny
            ay_hi = max_sy
            anchors = [(ax, ay) for ax in range(ax_lo, ax_hi + 1) for ay in range(ay_lo, ay_hi + 1)]
        for ax, ay in anchors:
            cells = tuple(sorted((x + ax, y + ay) for x, y in normalized))
            cell_set_here = set(cells)
            if cell_set_here <= storage_cells:
                candidates.append({"transform": transform, "anchor": [ax, ay],
                                   "cells": [list(c) for c in cells]})
    # Deterministic dedupe/sort.
    seen: set[tuple[str, int, int]] = set()
    unique: list[dict[str, Any]] = []
    for cand in sorted(candidates, key=lambda c: (c["transform"], c["anchor"][0], c["anchor"][1])):
        key = (cand["transform"], cand["anchor"][0], cand["anchor"][1])
        if key in seen:
            continue
        seen.add(key)
        unique.append(cand)
    return unique


def find_storage_packing(
    move_pieces: list[str],
    records: dict[str, PieceRecord],
    storage_cells: set[tuple[int, int]],
    pins: dict[str, dict[str, Any]] | None = None,
    fixed_slots: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assign disjoint flat slots to every piece that will enter storage.

    ``fixed_slots`` are slots of pieces already in storage after a replan and
    are treated as occupied.  ``pins`` are handler-chosen positions that must be
    honoured; a pin that is individually illegal or packs the rest into a
    dead end produces a checkable blocker.
    """
    pins = pins or {}
    fixed_slots = fixed_slots or {}
    assignment: dict[str, dict[str, Any]] = {}
    occupied: set[tuple[int, int]] = set()
    pin_reports: list[dict[str, Any]] = []

    for pid, slot in fixed_slots.items():
        cells = cell_set(slot.get("cells"))
        if not cells <= storage_cells:
            return {"ok": False, "blockers": [blocker(
                "fixed_storage_slot_invalid", f"已暂存片 {pid} 的实际位置不在当前暂存格内",
                piece_id=pid, slot=slot)]}
        overlap = cells & occupied
        if overlap:
            return {"ok": False, "blockers": [blocker(
                "storage_overlap", f"已暂存片位置重叠 {sorted(map(list, overlap))}",
                cells=sorted(map(list, overlap)))]}
        occupied |= cells
        assignment[pid] = slot

    # Validate and reserve handler pins first.
    pinned_pids = [pid for pid in move_pieces if pid in pins]
    for pid in pinned_pids:
        rec = records.get(pid)
        if rec is None:
            return {"ok": False, "blockers": [blocker(
                "physical_record_unavailable", f"暂存选位引用了未登记实片 {pid}", piece_id=pid)]}
        candidates = storage_slot_candidates(rec.shape, storage_cells, pin=pins[pid])
        if not candidates:
            pin = pins[pid]
            probe = storage_slot_candidates(rec.shape, storage_cells)
            return {"ok": False, "blockers": [blocker(
                "storage_pin_unfit",
                f"经办人指定的暂存位置对实片 {pid} 的实际格形放不下（只能平移/直角旋转、正面朝上）",
                piece_id=pid, pin=pin,
                shape=rec.shape,
                pin_cells_would_be=pin_cells_for(rec.shape, pin),
                available_storage_cells=sorted(map(list, sorted(storage_cells))),
                legal_slot_count=len(probe),
                legal_slots=probe[:12],
            )]}
        slot = candidates[0]
        cells = cell_set(slot["cells"])
        if cells & occupied:
            return {"ok": False, "blockers": [blocker(
                "storage_pin_overlap", f"指定暂存位与已占用暂存格冲突：{pid}",
                piece_id=pid, pin=slot, conflict_cells=sorted(map(list, cells & occupied)))]}
        occupied |= cells
        assignment[pid] = slot
        pin_reports.append({"piece_id": pid, "slot": slot})

    # Backtracking over the remaining pieces with MRV-ish ordering.
    remaining = [pid for pid in move_pieces if pid not in assignment]
    domains: dict[str, list[dict[str, Any]]] = {}
    for pid in remaining:
        rec = records[pid]
        dom = [c for c in storage_slot_candidates(rec.shape, storage_cells)
               if not (cell_set(c["cells"]) & occupied)]
        domains[pid] = dom

    search_log: list[dict[str, Any]] = []

    def backtrack(unassigned: list[str], occ: set[tuple[int, int]],
                  chosen: dict[str, dict[str, Any]]) -> bool:
        if not unassigned:
            return True
        # MRV: piece with fewest currently legal slots.
        def legal(pid: str) -> list[dict[str, Any]]:
            return [c for c in domains[pid] if not (cell_set(c["cells"]) & occ)]
        pid = min(unassigned, key=lambda p: len(legal(p)))
        options = legal(pid)
        if not options:
            search_log.append({"piece_id": pid, "remaining": unassigned,
                               "occupied_cell_count": len(occ),
                               "domain_size": len(domains[pid])})
            return False
        for slot in sorted(options, key=lambda c: (c["transform"], c["anchor"][0], c["anchor"][1])):
            cells = cell_set(slot["cells"])
            chosen[pid] = slot
            if backtrack([p for p in unassigned if p != pid], occ | cells, chosen):
                return True
            chosen.pop(pid, None)
        return False

    chosen: dict[str, dict[str, Any]] = {}
    ok = backtrack(remaining, set(occupied), chosen)
    if not ok:
        # Build a checkable explanation focused on the wrong choice when pins
        # were present.
        diag_pieces = []
        for pid in remaining:
            rec = records[pid]
            all_slots = storage_slot_candidates(rec.shape, storage_cells)
            diag_pieces.append({
                "piece_id": pid, "shape": rec.shape,
                "legal_slot_count_in_empty_storage": len(all_slots),
                "legal_slots": all_slots[:8],
            })
        codes = ["storage_packing_deadlock"]
        message = ("暂存格按当前指定位置无法为全部需暂存实片安排互不重叠的平放位置；"
                   "静态目标布置即使成立，这个暂存选位也使换场无法继续")
        if pinned_pids:
            message = ("经办人选定的暂存位置（"
                       + ", ".join(f"{p}→{assignment[p]['transform']}@{assignment[p]['anchor']}"
                                  for p in pinned_pids)
                       + "）占住关键格后，其余拆片在 4×6 暂存格内找不到互不重叠的平放位置；"
                         "目标静态布置成立，但该暂存选位导致完整次序无解")
        return {"ok": False, "blockers": [blocker(
            codes[0], message,
            pinned=pin_reports,
            pinned_assignment={p: assignment[p] for p in pinned_pids},
            storage_cells=sorted(map(list, sorted(storage_cells))),
            remaining_pieces=diag_pieces,
            search_dead_ends=search_log[-5:],
            hint="改用系统联合编排的暂存位置，或调整经办人指定的暂存锚点/旋转",
        )]}

    assignment.update(chosen)
    return {"ok": True, "assignment": assignment, "blockers": [],
            "pinned": pin_reports}


def pin_cells_for(shape: list[tuple[int, int]], pin: dict[str, Any]) -> list[list[int]]:
    transform = str(pin.get("transform") or "identity")
    try:
        transformed = [TRANSFORM_FNS[transform](x, y) for x, y in shape]
        normalized, _, _ = normalize_cells(transformed)
        ax, ay = norm_cell(pin.get("anchor") or [0, 0])
        return [list(c) for c in sorted((x + ax, y + ay) for x, y in normalized)]
    except Exception:  # noqa: BLE001 - diagnostic only
        return []


# ---------------------------------------------------------------------------
# Sequence planning with hall reachability
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    key: str
    kind: str                 # remove_store / remove_out / lay_storage / lay_incoming / dispatch_out
    piece_id: str
    cells: tuple[tuple[int, int], ...]   # footprint relevant to reachability
    requires: tuple[str, ...] = ()


def _apply_hall(action: Action, hall: frozenset[tuple[int, int]]) -> frozenset[tuple[int, int]]:
    cells = set(action.cells)
    if action.kind.startswith("remove"):
        return frozenset(hall - cells)
    if action.kind.startswith("lay"):
        return frozenset(hall | cells)
    return hall  # dispatch_out has no hall footprint effect


def plan_sequence(
    classification: dict[str, list[str]],
    placements: dict[str, PlacedPiece],
    laid: dict[str, dict[str, Any]],
    storage_assignment: dict[str, dict[str, Any]],
    entrances: list[dict[str, Any]],
    required: set[tuple[int, int]],
    maintenance: set[tuple[int, int]],
) -> dict[str, Any]:
    """Search a complete one-piece-at-a-time order with reachability witnesses."""
    actions: dict[str, Action] = {}
    order_meta: dict[str, dict[str, Any]] = {}

    for pid in classification["moves"]:
        current_cells = tuple(sorted(cell_set(laid[pid].get("cells"))))
        rkey = f"R-STORE:{pid}"
        actions[rkey] = Action(rkey, "remove_store", pid, current_cells)
        order_meta[rkey] = {
            "kind": "remove_store", "piece_id": pid,
            "current_placement": laid[pid],
            "storage": storage_assignment[pid],
        }
        target = placements[pid]
        lkey = f"L-STORE:{pid}"
        actions[lkey] = Action(lkey, "lay_storage", pid, tuple(target.cells), requires=(rkey,))
        order_meta[lkey] = {
            "kind": "lay_storage", "piece_id": pid,
            "target_placement": target.to_dict(),
            "storage": storage_assignment[pid],
        }

    for pid in classification["relay"]:
        slot = storage_assignment.get(pid) or {}
        target = placements[pid]
        lkey = f"L-STORE:{pid}"
        actions[lkey] = Action(lkey, "lay_storage", pid, tuple(target.cells))
        order_meta[lkey] = {
            "kind": "lay_storage", "piece_id": pid,
            "target_placement": target.to_dict(),
            "storage": slot,
            "relay_from_storage": True,
        }

    for pid in classification["exits"]:
        current_cells = tuple(sorted(cell_set(laid[pid].get("cells"))))
        key = f"R-OUT:{pid}"
        actions[key] = Action(key, "remove_out", pid, current_cells)
        order_meta[key] = {"kind": "remove_out", "piece_id": pid,
                           "current_placement": laid[pid]}

    for pid in classification["incoming"]:
        target = placements[pid]
        key = f"L-IN:{pid}"
        actions[key] = Action(key, "lay_incoming", pid, tuple(target.cells))
        order_meta[key] = {"kind": "lay_incoming", "piece_id": pid,
                           "target_placement": target.to_dict()}

    for pid in classification["dispatch"]:
        key = f"D-OUT:{pid}"
        actions[key] = Action(key, "dispatch_out", pid, ())
        order_meta[key] = {"kind": "dispatch_out", "piece_id": pid,
                           "storage": storage_assignment.get(pid, {})}

    initial_hall = frozenset()
    for placement in laid.values():
        initial_hall |= cell_set(placement.get("cells"))
    # Sanity: every initial laid cell is inside the target required grid.
    total = len(actions)
    if total == 0:
        return {"ok": True, "steps": [], "warnings": ["没有需要办理的动作，目标与现状一致"]}

    memo_dead: set[tuple[frozenset[str], frozenset[tuple[int, int]]]] = set()
    dead_ends: list[dict[str, Any]] = []

    def feasible_actions(done: frozenset[str], hall: frozenset[tuple[int, int]]):
        result = []
        for key, action in actions.items():
            if key in done:
                continue
            if any(req not in done for req in action.requires):
                continue
            op_cells = set(action.cells)
            if action.kind.startswith("lay") and op_cells & hall:
                # Target spot is still occupied by a piece not yet removed.
                continue
            walkable = (required - maintenance) - hall - op_cells
            witness = reachability_witness(entrances, walkable, op_cells)
            if witness is None:
                result.append((action, None, walkable))
            else:
                result.append((action, witness, walkable))
        return result

    chosen: list[dict[str, Any]] = []

    def dfs(done: frozenset[str], hall: frozenset[tuple[int, int]]) -> bool:
        if len(done) == total:
            return True
        state_key = (done, hall)
        if state_key in memo_dead:
            return False
        candidates = feasible_actions(done, hall)
        executable = [(a, w) for a, w, _ in candidates if w is not None]
        if not executable:
            blocked = []
            for a, _w, walkable in candidates:
                blocked.append({
                    "action_key": a.key, "kind": a.kind, "piece_id": a.piece_id,
                    "reason": "no_walkable_approach",
                    "op_cells": [list(c) for c in a.cells],
                    "walkable_cell_count": len(walkable),
                })
            dead_ends.append({"done": sorted(done), "hall_cell_count": len(hall),
                              "blocked": blocked[:12]})
            memo_dead.add(state_key)
            return False
        # Deterministic, worker-friendly ordering: direct door ops first, then
        # shortest walk, removals before lays (they open bare floor), then id.
        def sort_key(item: tuple[Action, dict[str, Any]]):
            action, witness = item
            mode_rank = 0 if witness["mode"] == "door" else 1
            path_len = len(witness["path"])
            kind_rank = {"remove_store": 0, "remove_out": 0, "dispatch_out": 1,
                         "lay_storage": 2, "lay_incoming": 2}.get(action.kind, 3)
            return (mode_rank, path_len, kind_rank, action.piece_id, action.key)

        executable.sort(key=sort_key)
        for action, witness in executable:
            step = {
                "action_key": action.key,
                **order_meta[action.key],
                "access": witness,
            }
            chosen.append(step)
            if dfs(done | {action.key}, _apply_hall(action, hall)):
                return True
            chosen.pop()
        memo_dead.add(state_key)
        return False

    if not dfs(frozenset(), initial_hall):
        return {"ok": False, "blockers": [blocker(
            "sequence_deadlock",
            "在一次只处理一张片、通道只能沿裸露非检修格共边接近的条件下，找不到完整办理次序",
            dead_ends=dead_ends[-3:],
            initial_hall_cells=sorted(map(list, sorted(initial_hall))),
            entrances=[e["edge_key"] for e in entrances],
        )]}

    # Assign stable seq and step ids (ids are completed by the manager with the
    # order id/version; here seq is enough for blueprint ordering).
    for i, step in enumerate(chosen, start=1):
        step["seq"] = i
    return {"ok": True, "steps": chosen}


# ---------------------------------------------------------------------------
# Manager: persistence, publishing, confirmation, replan, ordinary-flow guards
# ---------------------------------------------------------------------------

class ChangeoverManager:
    def __init__(self, service: Any):
        self.svc = service

    # -- state snapshots -------------------------------------------------------
    def _active_order_row(self) -> Any:
        with self.svc.lock:
            return self.svc.conn.execute(
                "SELECT * FROM changeover_orders WHERE status IN ('published','in_progress') "
                "ORDER BY created_at LIMIT 1"
            ).fetchone()

    def active_order(self) -> dict[str, Any] | None:
        row = self._active_order_row()
        return dict(row) if row else None

    def guard_ordinary_lay(self, piece_id: str) -> None:
        row = self._active_order_row()
        if row is not None:
            raise ChangeoverError(409,
                                  f"换场工单 {row['order_id']} 办理中：普通铺设须按工单现行步骤确认，"
                                  "不能绕过顺序与占用",
                                  blocker("changeover_order_active", "同一安装台同时只办一份换场",
                                          order_id=row["order_id"],
                                          current_step=self._current_step_id(row["order_id"], row["plan_version"]),
                                          action="使用 POST /api/changeovers/{id}/steps/{step_id}/confirm"))

    def guard_ordinary_remove(self, piece_id: str) -> None:
        row = self._active_order_row()
        if row is not None:
            raise ChangeoverError(409,
                                  f"换场工单 {row['order_id']} 办理中：普通拆除须按工单现行步骤确认",
                                  blocker("changeover_order_active", "拆除顺序受工单约束",
                                          order_id=row["order_id"], piece_id=piece_id,
                                          current_step=self._current_step_id(row["order_id"], row["plan_version"]),
                                          action="使用工单步骤确认完成拆片/暂存/运出"))

    def guard_ordinary_return(self, piece_id: str) -> None:
        row = self._active_order_row()
        if row is not None:
            raise ChangeoverError(409,
                                  f"换场工单 {row['order_id']} 办理中：返库交接须等工单结束或按工单运出步骤登记",
                                  blocker("changeover_order_active", "普通返库受工单约束",
                                          order_id=row["order_id"], piece_id=piece_id))

    def _current_step_id(self, order_id: str, version: int) -> str | None:
        with self.svc.lock:
            row = self.svc.conn.execute(
                "SELECT step_id FROM changeover_steps WHERE order_id=? AND version=? "
                "AND status='pending' ORDER BY seq LIMIT 1",
                (order_id, version)).fetchone()
        return row["step_id"] if row else None

    def _snapshot_state(self) -> dict[str, Any]:
        with self.svc.lock:
            laid_rows = self.svc.conn.execute(
                "SELECT piece_id, placement_json FROM placement_states WHERE state='laid'"
            ).fetchall()
            receipt_rows = self.svc.conn.execute("SELECT piece_ids_json FROM receipts").fetchall()
            handed_rows = self.svc.conn.execute(
                "SELECT DISTINCT piece_id FROM claim_pieces WHERE binding_status='handed'").fetchall()
            storage_rows = self.svc.conn.execute(
                "SELECT piece_id, slot_json FROM changeover_storage WHERE status='occupied'").fetchall()
        laid = {r["piece_id"]: json.loads(r["placement_json"]) for r in laid_rows}
        handover: set[str] = set()
        for r in receipt_rows:
            try:
                handover.update(str(p) for p in json.loads(r["piece_ids_json"]))
            except json.JSONDecodeError:
                continue
        handover.update(r["piece_id"] for r in handed_rows)
        stored = {r["piece_id"]: json.loads(r["slot_json"]) for r in storage_rows}
        return {"laid": laid, "handover_pids": handover, "stored": stored}

    # -- planning a request into a full blueprint ------------------------------
    def build_plan(self, payload: dict[str, Any], *, replan: bool = False,
                   base_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run all checks and the joint search.  Pure-ish: no writes."""
        base = base_payload if replan and base_payload is not None else payload
        zone = payload.get("zone") if replan and payload.get("zone") else base.get("zone")
        if not isinstance(zone, dict):
            raise ChangeoverError(400, "换场请求缺少 zone（目标分区）",
                                  blocker("zone_required", "必须给出目标分区 bounds/外框/检修格/必接边"))
        # The target zone is validated through the same normaliser as zones API.
        from .geometry import rectangle_cells  # noqa: F401 (validates bounds shape)
        zone_required_cells(zone)  # raises on bad bounds / oversize

        target_reqs = payload.get("targets") if replan else payload.get("targets")
        if not isinstance(target_reqs, list) or not target_reqs:
            raise ChangeoverError(400, "换场请求缺少 targets（每张目标实片的落位和朝向）",
                                  blocker("targets_required", "至少给出一张目标实片"))

        entrances = parse_entrances(base.get("entry_edges"), zone["bounds"])
        storage_cells = parse_storage_spec(base.get("storage"))
        pins = base.get("storage_assignments") or payload.get("storage_assignments") or {}
        if not isinstance(pins, dict):
            raise ChangeoverError(400, "storage_assignments 必须是 {piece_id: {transform, anchor}} 对象")

        snap = self._snapshot_state()
        records, catalog_errors = build_physical_index(self.svc)
        defect_ids = self.svc._defect_ids()
        recall_excluded = self.svc._recall_excluded_pieces()

        checked = validate_target_arrangement(
            zone, target_reqs, records, snap["laid"], snap["stored"],
            snap["handover_pids"], defect_ids, recall_excluded)
        blockers = list(checked["blockers"])

        classification = checked["classification"]
        placements = checked["placements"]

        # Storage packing for pieces that will be put into storage now.
        storage_assignment: dict[str, dict[str, Any]] = {}
        packing_blockers: list[dict[str, Any]] = []
        if classification["moves"]:
            # In a replan, slots already occupied by still-stored relay pieces
            # are fixed and block new slots.
            fixed = {pid: snap["stored"][pid] for pid in classification["relay"]
                     if pid in snap["stored"]}
            pack = find_storage_packing(
                classification["moves"], records, storage_cells,
                pins=None if replan else pins, fixed_slots=fixed)
            if not pack["ok"]:
                packing_blockers.extend(pack["blockers"])
            else:
                storage_assignment.update(pack["assignment"])
        # Relay pieces keep their actual slots.
        for pid in classification["relay"]:
            if pid in snap["stored"]:
                storage_assignment[pid] = snap["stored"][pid]
        # Dispatch pieces occupy a slot that is about to be released.
        for pid in classification["dispatch"]:
            if pid in snap["stored"]:
                storage_assignment[pid] = snap["stored"][pid]

        blockers.extend(packing_blockers)

        sequence = {"ok": False, "steps": [], "blockers": []}
        if not blockers:
            required_set, maintenance_set = zone_required_cells(zone)
            sequence = plan_sequence(
                classification, placements, snap["laid"], storage_assignment,
                entrances, required_set, maintenance_set)
            if not sequence["ok"]:
                blockers.extend(sequence["blockers"])

        feasible = not blockers
        plan = {
            "feasible": feasible,
            "blockers": blockers,
            "warnings": checked["warnings"],
            "catalog_errors": catalog_errors,
            "zone": zone,
            "entrances": entrances,
            "storage": {
                "cells": sorted(map(list, sorted(storage_cells))),
                "cell_count": len(storage_cells),
                "pins": pins,
            },
            "records": {pid: {
                "maker_id": rec.maker_id, "template_id": rec.template_id,
                "shape": rec.shape, "allowed_transforms": rec.allowed_transforms,
                "condition": rec.condition, "source": rec.source,
            } for pid, rec in records.items() if pid in {t.get("piece_id") for t in target_reqs}
               or pid in snap["laid"]},
            "targets": {pid: {"transform": p.transform, "anchor": list(p.anchor),
                              "cells": [list(c) for c in p.cells],
                              "maker_id": p.maker_id, "template_id": p.template_id}
                        for pid, p in placements.items()},
            "classification": classification,
            "actionable_count": checked["actionable_count"],
            "storage_assignment": storage_assignment,
            "steps": sequence.get("steps", []),
        }
        return plan

    def preview(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        plan = self.build_plan(payload)
        return 200, {"ok": True, "feasible": plan["feasible"], "plan": plan}

    # -- creating / publishing an order ----------------------------------------
    def create_order(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        order_id = str(payload.get("order_id") or f"CO-{uuid.uuid4().hex[:12]}")
        operator = str(payload.get("operator") or "换场经办人")
        plan = self.build_plan(payload)
        if not plan["feasible"]:
            return 409, {"ok": False, "feasible": False, "order_id": order_id,
                         "error": "换场编排无解或条件不满足；现有铺设/暂存实绩未改动",
                         "blockers": plan["blockers"], "warnings": plan["warnings"],
                         "plan_preview": self._public_plan(plan)}

        with self.svc.lock:
            existing = self.svc.conn.execute(
                "SELECT order_id,payload_json FROM changeover_orders WHERE order_id=?",
                (order_id,)).fetchone()
            if existing:
                stored_payload = json.loads(existing["payload_json"])
                if json.dumps(stored_payload, sort_keys=True, ensure_ascii=False) == \
                        json.dumps(payload, sort_keys=True, ensure_ascii=False):
                    return 200, {"ok": True, "idempotent": True,
                                 "order": self.get_order_view(order_id)}
                raise ChangeoverError(409, f"工单 {order_id} 已存在且请求内容不同",
                                      blocker("order_id_conflict", "order_id 幂等键冲突",
                                              order_id=order_id))
            active = self._active_order_row()
            if active is not None:
                raise ChangeoverError(409,
                                      f"安装台已有办理中的换场工单 {active['order_id']}；同一安装台同时只办一份换场",
                                      blocker("active_changeover_exists", "先完成或取消当前工单",
                                              active_order_id=active["order_id"]))

            # Publish the target partition as the current installation zone so
            # the existing coverage/frame/seam machinery sees the new rules.
            zone = plan["zone"]
            zone_payload = dict(zone)
            zone_payload.setdefault("zone_id", f"changeover-{order_id}")
            zone_payload.setdefault("name", f"换场目标分区 {order_id}")
            try:
                registered_zone = self.svc.register_zone(zone_payload)
            except Exception as exc:  # noqa: BLE001
                raise ChangeoverError(400, f"目标分区登记失败: {exc}",
                                      blocker("zone_register_failed", str(exc))) from exc
            plan["zone"] = registered_zone

            now = _now()
            self.svc.conn.execute(
                "INSERT INTO changeover_orders(order_id,status,plan_version,payload_json,plan_json,"
                "operator,created_at,published_at,updated_at) VALUES(?,?,1,?,?,?,?,?,?)",
                (order_id, "published",
                 json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 json.dumps(self._public_plan(plan), ensure_ascii=False, sort_keys=True),
                 operator, now, now, now))
            self._insert_steps(order_id, 1, plan["steps"])
            self.svc.conn.execute(
                "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                ("changeover_published", json.dumps(
                    {"order_id": order_id, "step_count": len(plan["steps"]),
                     "classification": plan["classification"]}, ensure_ascii=False)))
            self.svc.conn.commit()
        return 201, {"ok": True, "order": self.get_order_view(order_id)}

    def _insert_steps(self, order_id: str, version: int, steps: list[dict[str, Any]]) -> None:
        for step in steps:
            seq = int(step["seq"])
            step_id = f"{order_id}-v{version}-S{seq:02d}"
            blueprint = dict(step)
            blueprint["step_id"] = step_id
            self.svc.conn.execute(
                "INSERT INTO changeover_steps(step_id,order_id,version,seq,kind,piece_id,status,"
                "planned_json,created_at,updated_at) VALUES(?,?,?,?,?,?, 'pending',?,?,?)",
                (step_id, order_id, version, seq, step["kind"], step["piece_id"],
                 json.dumps(blueprint, ensure_ascii=False, sort_keys=True), _now(), _now()))

    def _public_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Strip internal-only bits for storage in order.plan_json / API."""
        return {k: v for k, v in plan.items()}

    # -- queries ---------------------------------------------------------------
    def list_orders(self) -> list[dict[str, Any]]:
        with self.svc.lock:
            rows = self.svc.conn.execute(
                "SELECT order_id,status,plan_version,operator,created_at,published_at,"
                "completed_at FROM changeover_orders ORDER BY created_at").fetchall()
            result = []
            for row in rows:
                item = dict(row)
                counts = self.svc.conn.execute(
                    "SELECT status, COUNT(*) c FROM changeover_steps WHERE order_id=? GROUP BY status",
                    (row["order_id"],)).fetchall()
                item["step_counts"] = {r["status"]: r["c"] for r in counts}
                result.append(item)
        return result

    def get_order_view(self, order_id: str) -> dict[str, Any]:
        with self.svc.lock:
            row = self.svc.conn.execute(
                "SELECT * FROM changeover_orders WHERE order_id=?", (order_id,)).fetchone()
            if not row:
                raise ChangeoverError(404, f"换场工单 {order_id} 不存在",
                                      blocker("order_not_found", order_id=order_id))
            order = dict(row)
            payload = json.loads(order["payload_json"])
            plan = json.loads(order["plan_json"])
            step_rows = self.svc.conn.execute(
                "SELECT * FROM changeover_steps WHERE order_id=? ORDER BY version,seq",
                (order_id,)).fetchall()
            storage_rows = self.svc.conn.execute(
                "SELECT * FROM changeover_storage WHERE order_id=? ORDER BY piece_id",
                (order_id,)).fetchall()
            outbound_rows = self.svc.conn.execute(
                "SELECT * FROM changeover_outbound WHERE order_id=? ORDER BY recorded_at",
                (order_id,)).fetchall()
            completion = json.loads(order["completion_json"]) if order.get("completion_json") else None

        current_version = order["plan_version"]
        steps = []
        current_step_id = None
        done_current = 0
        total_current = 0
        for r in step_rows:
            planned = json.loads(r["planned_json"])
            view = {
                "step_id": r["step_id"], "version": r["version"], "seq": r["seq"],
                "kind": r["kind"], "piece_id": r["piece_id"], "status": r["status"],
                "planned": planned,
                "confirm_id": r["confirm_id"],
                "result": json.loads(r["result_json"]) if r["result_json"] else None,
                "operator": r["operator"], "confirmed_at": r["confirmed_at"],
            }
            steps.append(view)
            if r["version"] == current_version:
                total_current += 1
                if r["status"] == "done":
                    done_current += 1
                elif r["status"] == "pending" and current_step_id is None:
                    current_step_id = r["step_id"]
        return {
            "order_id": order["order_id"],
            "status": order["status"],
            "plan_version": current_version,
            "operator": order["operator"],
            "created_at": order["created_at"],
            "published_at": order["published_at"],
            "completed_at": order["completed_at"],
            "zone": plan.get("zone"),
            "entry_edges": plan.get("entrances"),
            "storage_spec": plan.get("storage"),
            "classification": plan.get("classification"),
            "targets": plan.get("targets"),
            "storage_assignment": plan.get("storage_assignment"),
            "warnings": plan.get("warnings", []),
            "progress": {
                "done_steps": done_current,
                "total_steps": total_current,
                "current_step_id": current_step_id,
                "complete": order["status"] == "completed",
            },
            "current_step": next((s for s in steps if s["step_id"] == current_step_id), None),
            "steps": steps,
            "storage": [
                {"piece_id": r["piece_id"], "status": r["status"],
                 "slot": json.loads(r["slot_json"]),
                 "placed_step_id": r["placed_step_id"],
                 "released_step_id": r["released_step_id"],
                 "placed_at": r["placed_at"], "released_at": r["released_at"]}
                for r in storage_rows],
            "outbound": [dict(r) for r in outbound_rows],
            "completion": completion,
            "request": payload,
        }

    # -- step confirmation (the single actual action point) --------------------
    def confirm_step(self, order_id: str, step_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        operator = str(payload.get("operator") or "安装台换场班组")
        occurred_at = str(payload.get("occurred_at") or _now())
        confirm_id = payload.get("confirm_id")
        kind = pid = None
        result: dict[str, Any] = {}
        with self.svc.lock:
            try:
                order_row = self.svc.conn.execute(
                    "SELECT * FROM changeover_orders WHERE order_id=?", (order_id,)).fetchone()
                if not order_row:
                    raise ChangeoverError(404, f"换场工单 {order_id} 不存在",
                                          blocker("order_not_found", order_id=order_id))
                if order_row["status"] == "cancelled":
                    raise ChangeoverError(409, f"工单 {order_id} 已取消",
                                          blocker("order_cancelled", order_id=order_id))
                step_row = self.svc.conn.execute(
                    "SELECT * FROM changeover_steps WHERE step_id=?", (step_id,)).fetchone()
                if not step_row or step_row["order_id"] != order_id:
                    raise ChangeoverError(404, f"步骤 {step_id} 不属于工单 {order_id}",
                                          blocker("step_not_found", step_id=step_id))

                # Duplicate / lost-reply confirmation of an already recorded step:
                # return the unique recorded result, never repeat the physical act.
                if step_row["status"] == "done":
                    if confirm_id and step_row["confirm_id"] and confirm_id != step_row["confirm_id"]:
                        raise ChangeoverError(409,
                                              f"步骤 {step_id} 已由确认 {step_row['confirm_id']} 完成；"
                                              "不同 confirm_id 不能重复办理",
                                              blocker("confirm_id_conflict", step_id=step_id,
                                                       existing_confirm_id=step_row["confirm_id"]))
                    view = self.get_order_view(order_id)
                    return 200, {"ok": True, "idempotent": True, "step_id": step_id,
                                 "result": json.loads(step_row["result_json"]) if step_row["result_json"] else None,
                                 "order": view}
                if step_row["status"] == "superseded" or step_row["version"] != order_row["plan_version"]:
                    current = self._current_step_id(order_id, order_row["plan_version"])
                    raise ChangeoverError(409,
                                          f"步骤 {step_id} 已被新编排取代；请按现行步骤 {current} 办理",
                                          blocker("step_superseded", step_id=step_id,
                                                  current_step_id=current, plan_version=order_row["plan_version"]))

                current_id = self._current_step_id(order_id, order_row["plan_version"])
                if current_id != step_id:
                    raise ChangeoverError(409,
                                          f"乱序确认被拒绝：现行步骤是 {current_id}，不能先办理 {step_id}",
                                          blocker("step_out_of_order",
                                                  f"现行步骤是 {current_id}，不能先办理 {step_id}",
                                                  current_step_id=current_id,
                                                  requested_step_id=step_id))

                planned = json.loads(step_row["planned_json"])
                kind = step_row["kind"]
                pid = step_row["piece_id"]

                if kind in ("lay_storage", "lay_incoming"):
                    hold = self._lay_runtime_hold(pid)
                    if hold:
                        raise ChangeoverError(409,
                                              f"铺设前核对发现实片 {pid} 被禁铺：{hold['message']}",
                                              hold)

                result = self._execute_action(order_id, step_row, planned, operator, occurred_at,
                                               str(confirm_id or f"CONF-{step_id}"))

                self.svc.conn.execute(
                    "UPDATE changeover_steps SET status='done', confirm_id=?, result_json=?, "
                    "operator=?, confirmed_at=?, updated_at=datetime('now') WHERE step_id=?",
                    (result["confirm_id"], json.dumps(result, ensure_ascii=False, sort_keys=True),
                     operator, occurred_at, step_id))

                remaining = self.svc.conn.execute(
                    "SELECT COUNT(*) c FROM changeover_steps WHERE order_id=? AND version=? AND status='pending'",
                    (order_id, order_row["plan_version"])).fetchone()["c"]
                if remaining == 0:
                    completion = self._verify_completion(order_row)
                    if not completion["ok"]:
                        raise ChangeoverError(409, "完工核对未通过，本次确认未入账，请核查实物后重试",
                                              completion)
                    self.svc.conn.execute(
                        "UPDATE changeover_orders SET status='completed', completed_at=?, "
                        "completion_json=?, updated_at=datetime('now') WHERE order_id=?",
                        (occurred_at, json.dumps(completion, ensure_ascii=False, sort_keys=True), order_id))
                    self.svc.conn.execute(
                        "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                        ("changeover_completed", json.dumps(
                            {"order_id": order_id, "completion": completion["checks"]}, ensure_ascii=False)))
                else:
                    self.svc.conn.execute(
                        "UPDATE changeover_orders SET status='in_progress', updated_at=datetime('now') "
                        "WHERE order_id=?", (order_id,))
                self.svc.conn.commit()
            except Exception:
                # Never leave a half-applied confirmation transaction open.
                self.svc.conn.rollback()
                raise

        view = self.get_order_view(order_id)
        return 200, {"ok": True, "idempotent": False, "step_id": step_id,
                     "kind": kind, "piece_id": pid, "result": result,
                     "next_step_id": view["progress"]["current_step_id"],
                     "progress": view["progress"], "order": view}

    def _lay_runtime_hold(self, pid: str) -> dict[str, Any] | None:
        if pid in self.svc._defect_ids():
            return blocker("piece_defective", f"实片 {pid} 已有缺损报告，禁铺", piece_id=pid,
                           rule="defective_no_lay")
        recall = self.svc._recall_excluded_pieces()
        if pid in recall:
            return blocker("recall_hold", f"实片 {pid} 被追缴案件暂停：{recall[pid]}",
                           piece_id=pid, reason=recall[pid], rule="recall_hold")
        if pid in self.svc._returned_piece_ids():
            return blocker("piece_returned_to_stock", f"实片 {pid} 已返库，不能再铺",
                           piece_id=pid, rule="piece_returned_to_stock")
        return None

    # -- actual ledger effects (same tables as ordinary lay/remove) -------------
    def _execute_action(self, order_id: str, step_row: Any, planned: dict[str, Any],
                        operator: str, occurred_at: str, confirm_id: str) -> dict[str, Any]:
        kind = planned["kind"]
        pid = planned["piece_id"]
        conn = self.svc.conn
        result: dict[str, Any] = {"confirm_id": confirm_id, "kind": kind, "piece_id": pid,
                                  "occurred_at": occurred_at, "operator": operator}

        if kind in ("remove_store", "remove_out"):
            row = conn.execute(
                "SELECT * FROM placement_states WHERE piece_id=? AND state='laid'", (pid,)).fetchone()
            if not row:
                raise ChangeoverError(409, f"步骤要求拆除 {pid}，但台账中没有该实片的已铺记录",
                                      blocker("not_actually_laid", piece_id=pid))
            laid_placement = json.loads(row["placement_json"])
            expected_cells = cell_set(planned.get("current_placement", {}).get("cells", []))
            if expected_cells and cell_set(laid_placement.get("cells")) != expected_cells:
                raise ChangeoverError(409,
                                      f"实片 {pid} 的实际铺设格与工单步骤记录不一致，停止以保留唯一实绩",
                                      blocker("actual_state_drift", piece_id=pid,
                                              planned_cells=sorted(map(list, expected_cells)),
                                              actual_cells=laid_placement.get("cells")))
            event_id = f"CO-REM-{uuid.uuid4().hex[:12]}"
            reason = (f"换场工单 {order_id} 步骤 {step_row['step_id']}：拆下并暂存"
                      if kind == "remove_store"
                      else f"换场工单 {order_id} 步骤 {step_row['step_id']}：退场拆下直接运出")
            conn.execute(
                "INSERT INTO removal_events(event_id,placement_id,piece_id,maker_id,operator,reason,"
                "occurred_at,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                (event_id, row["placement_id"], pid, row["maker_id"], operator, reason,
                 occurred_at, json.dumps({"changeover_order_id": order_id,
                                          "changeover_step_id": step_row["step_id"],
                                          "action": kind, "confirm_id": confirm_id}, ensure_ascii=False)))
            conn.execute(
                "UPDATE placement_states SET state='removed', removed_at=?, updated_at=datetime('now') "
                "WHERE piece_id=?", (occurred_at, pid))
            conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                        ("removed", json.dumps({"event_id": event_id, "piece_id": pid,
                                                "cells": laid_placement.get("cells"),
                                                "changeover_order_id": order_id,
                                                "changeover_step_id": step_row["step_id"]},
                                               ensure_ascii=False)))
            result["removal_event_id"] = event_id
            result["freed_cells"] = laid_placement.get("cells", [])

            outbound_id = None
            if kind == "remove_store":
                slot = planned["storage"]
                conn.execute(
                    "INSERT INTO changeover_storage(order_id,piece_id,slot_json,status,placed_step_id,"
                    "placed_at) VALUES(?,?,?, 'occupied',?,?) "
                    "ON CONFLICT(order_id,piece_id) DO UPDATE SET slot_json=excluded.slot_json,"
                    "status='occupied',placed_step_id=excluded.placed_step_id,released_step_id=NULL,"
                    "released_at=NULL,placed_at=excluded.placed_at",
                    (order_id, pid, json.dumps(slot, ensure_ascii=False, sort_keys=True),
                     step_row["step_id"], occurred_at))
                conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                             ("changeover_stored", json.dumps(
                                 {"order_id": order_id, "step_id": step_row["step_id"],
                                  "piece_id": pid, "slot": slot}, ensure_ascii=False)))
                result["storage_slot"] = slot
            else:
                outbound_id = f"CO-OUT-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO changeover_outbound(outbound_id,order_id,step_id,piece_id,reason,"
                    "operator,occurred_at) VALUES(?,?,?,?,?,?,?)",
                    (outbound_id, order_id, step_row["step_id"], pid,
                     "退场片拆下后直接运出", operator, occurred_at))
                conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                             ("changeover_outbound", json.dumps(
                                 {"outbound_id": outbound_id, "order_id": order_id,
                                  "step_id": step_row["step_id"], "piece_id": pid,
                                  "disposition": "exit_direct"}, ensure_ascii=False)))
                result["outbound_id"] = outbound_id
                result["disposition"] = "exit_direct"
            return result

        if kind in ("lay_storage", "lay_incoming"):
            target = dict(planned["target_placement"])
            target["placement_id"] = step_row["step_id"]
            target_json = json.dumps(target, ensure_ascii=False, sort_keys=True)
            row = conn.execute(
                "SELECT state FROM placement_states WHERE piece_id=?", (pid,)).fetchone()
            if row and row["state"] == "laid":
                raise ChangeoverError(409, f"步骤要求铺设 {pid}，但该实片当前已是已铺状态",
                                      blocker("already_laid", piece_id=pid))
            if kind == "lay_storage":
                slot_row = conn.execute(
                    "SELECT * FROM changeover_storage WHERE order_id=? AND piece_id=? AND status='occupied'",
                    (order_id, pid)).fetchone()
                if not slot_row:
                    raise ChangeoverError(409, f"暂存台账中没有 {pid} 的在位暂存记录，不能从暂存铺出",
                                          blocker("storage_missing", piece_id=pid))
                actual_slot = json.loads(slot_row["slot_json"])
                planned_slot = planned.get("storage", {})
                if actual_slot.get("cells") != planned_slot.get("cells"):
                    raise ChangeoverError(409, f"暂存片 {pid} 的实际位置与步骤不一致",
                                          blocker("storage_drift", piece_id=pid,
                                                  actual=actual_slot, planned=planned_slot))
            event_id = f"CO-LAY-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO lay_events(event_id,placement_id,piece_id,maker_id,plan_id,operator,"
                "cells_json,occurred_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, step_row["step_id"], pid, target.get("maker_id", ""),
                 f"CHANGEOVER:{order_id}", operator,
                 json.dumps(target["cells"], ensure_ascii=False), occurred_at,
                 json.dumps({"changeover_order_id": order_id,
                             "changeover_step_id": step_row["step_id"],
                             "action": kind, "confirm_id": confirm_id}, ensure_ascii=False)))
            conn.execute(
                "INSERT INTO placement_states(piece_id,maker_id,placement_id,plan_id,template_id,"
                "state,placement_json,laid_at,updated_at) VALUES(?,?,?,?,?, 'laid',?,?,datetime('now')) "
                "ON CONFLICT(piece_id) DO UPDATE SET maker_id=excluded.maker_id,"
                "placement_id=excluded.placement_id,plan_id=excluded.plan_id,"
                "template_id=excluded.template_id,state='laid',placement_json=excluded.placement_json,"
                "laid_at=excluded.laid_at,removed_at=NULL,updated_at=datetime('now')",
                (pid, target.get("maker_id", ""), step_row["step_id"], f"CHANGEOVER:{order_id}",
                 target.get("template_id"), target_json, occurred_at))
            conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                        ("laid", json.dumps({"event_id": event_id, "piece_id": pid,
                                             "placement_id": step_row["step_id"],
                                             "cells": target["cells"],
                                             "changeover_order_id": order_id,
                                             "changeover_step_id": step_row["step_id"]},
                                            ensure_ascii=False)))
            result["lay_event_id"] = event_id
            result["placement_id"] = step_row["step_id"]
            result["cells"] = target["cells"]
            if kind == "lay_storage":
                conn.execute(
                    "UPDATE changeover_storage SET status='released',released_step_id=?,"
                    "released_at=? WHERE order_id=? AND piece_id=? AND status='occupied'",
                    (step_row["step_id"], occurred_at, order_id, pid))
                conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                             ("changeover_storage_released", json.dumps(
                                 {"order_id": order_id, "step_id": step_row["step_id"],
                                  "piece_id": pid}, ensure_ascii=False)))
                result["storage_released"] = planned.get("storage")
            return result

        if kind == "dispatch_out":
            slot_row = conn.execute(
                "SELECT * FROM changeover_storage WHERE order_id=? AND piece_id=? AND status='occupied'",
                (order_id, pid)).fetchone()
            if not slot_row:
                raise ChangeoverError(409, f"步骤要求把暂存片 {pid} 登记运出，但暂存台账无在位记录",
                                      blocker("storage_missing", piece_id=pid))
            outbound_id = f"CO-OUT-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO changeover_outbound(outbound_id,order_id,step_id,piece_id,reason,"
                "operator,occurred_at) VALUES(?,?,?,?,?,?,?)",
                (outbound_id, order_id, step_row["step_id"], pid,
                 payload_reason(planned), operator, occurred_at))
            conn.execute(
                "UPDATE changeover_storage SET status='released',released_step_id=?,"
                "released_at=? WHERE order_id=? AND piece_id=?",
                (step_row["step_id"], occurred_at, order_id, pid))
            conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                        ("changeover_outbound", json.dumps(
                            {"outbound_id": outbound_id, "order_id": order_id,
                             "step_id": step_row["step_id"], "piece_id": pid,
                             "disposition": "stored_no_longer_needed"}, ensure_ascii=False)))
            result["outbound_id"] = outbound_id
            result["disposition"] = "stored_no_longer_needed"
            return result

        raise ChangeoverError(500, f"未知工单步骤类型 {kind}", blocker("unknown_step_kind", kind=kind))

    def _verify_completion(self, order_row: Any) -> dict[str, Any]:
        """Re-check the finished actual ledger against the latest target plan."""
        order_id = order_row["order_id"]
        plan = json.loads(order_row["plan_json"])
        zone = plan["zone"]
        with self.svc.lock:
            laid_rows = self.svc.conn.execute(
                "SELECT piece_id,placement_json FROM placement_states WHERE state='laid'").fetchall()
            occupied = self.svc.conn.execute(
                "SELECT piece_id FROM changeover_storage WHERE order_id=? AND status='occupied'",
                (order_id,)).fetchall()
        actual = {r["piece_id"]: json.loads(r["placement_json"]) for r in laid_rows}
        expected_pids = set(plan["targets"].keys())
        checks: dict[str, Any] = {}
        ok = True
        if set(actual) != expected_pids:
            ok = False
            checks["piece_set"] = {"expected": sorted(expected_pids), "actual": sorted(actual),
                                   "missing": sorted(expected_pids - set(actual)),
                                   "unexpected": sorted(set(actual) - expected_pids)}
        else:
            checks["piece_set"] = "ok"
        for pid, target in plan["targets"].items():
            ap = actual.get(pid)
            if not ap:
                continue
            if set(map(tuple, ap.get("cells", []))) != set(map(tuple, target["cells"])):
                ok = False
                checks.setdefault("pose_mismatch", []).append(
                    {"piece_id": pid, "planned": target["cells"], "actual": ap.get("cells")})
        if occupied:
            ok = False
            checks["storage_not_empty"] = [r["piece_id"] for r in occupied]
        # Re-run the zone rules on the real placements.
        placed = [placed_from_dict(p) for p in actual.values()]
        rule_blockers = verify_placement_rules(zone, placed)
        if rule_blockers:
            ok = False
            checks["rule_conflicts"] = rule_blockers
        return {"ok": ok, "checks": checks}

    # -- replan remaining work from current actuals ----------------------------
    def replan(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.svc.lock:
            order_row = self.svc.conn.execute(
                "SELECT * FROM changeover_orders WHERE order_id=?", (order_id,)).fetchone()
            if not order_row:
                raise ChangeoverError(404, f"换场工单 {order_id} 不存在",
                                      blocker("order_not_found", order_id=order_id))
            if order_row["status"] not in ACTIVE_STATUSES:
                raise ChangeoverError(409, f"工单 {order_id} 状态为 {order_row['status']}，不能改目标重排",
                                      blocker("order_not_active", status=order_row["status"]))
            base_payload = json.loads(order_row["payload_json"])
            new_payload = dict(base_payload)
            new_payload["targets"] = payload.get("targets")
            if payload.get("zone"):
                new_payload["zone"] = payload["zone"]
            new_payload["replan_note"] = str(payload.get("note") or payload.get("reason") or "")

            plan = self.build_plan(new_payload, replan=True, base_payload=base_payload)
            if not plan["feasible"]:
                return 409, {"ok": False, "feasible": False, "order_id": order_id,
                             "error": "改目标后的剩余工作无解；旧现行步骤继续有效，现有实绩未改动",
                             "blockers": plan["blockers"]}

            old_version = order_row["plan_version"]
            replaced = self.svc.conn.execute(
                "SELECT step_id FROM changeover_steps WHERE order_id=? AND version=? AND status='pending'",
                (order_id, old_version)).fetchall()
            self.svc.conn.execute(
                "UPDATE changeover_steps SET status='superseded', updated_at=datetime('now') "
                "WHERE order_id=? AND version=? AND status='pending'",
                (order_id, old_version))
            new_version = old_version + 1
            self._insert_steps(order_id, new_version, plan["steps"])
            merged_payload = dict(new_payload)
            self.svc.conn.execute(
                "UPDATE changeover_orders SET plan_version=?, payload_json=?, plan_json=?, "
                "updated_at=datetime('now') WHERE order_id=?",
                (new_version, json.dumps(merged_payload, ensure_ascii=False, sort_keys=True),
                 json.dumps(self._public_plan(plan), ensure_ascii=False, sort_keys=True), order_id))
            self.svc.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                                  ("changeover_replanned", json.dumps(
                                      {"order_id": order_id, "old_version": old_version,
                                       "new_version": new_version,
                                       "superseded_steps": [r["step_id"] for r in replaced],
                                       "new_step_count": len(plan["steps"])}, ensure_ascii=False)))
            self.svc.conn.commit()
        view = self.get_order_view(order_id)
        return 200, {"ok": True, "replanned": True, "order_id": order_id,
                     "new_version": new_version,
                     "superseded_step_ids": [r["step_id"] for r in replaced],
                     "order": view}

    def cancel(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.svc.lock:
            row = self.svc.conn.execute(
                "SELECT * FROM changeover_orders WHERE order_id=?", (order_id,)).fetchone()
            if not row:
                raise ChangeoverError(404, f"换场工单 {order_id} 不存在")
            if row["status"] in ("completed", "cancelled"):
                return 200, {"ok": True, "idempotent": True, "order": self.get_order_view(order_id)}
            self.svc.conn.execute(
                "UPDATE changeover_orders SET status='cancelled', updated_at=datetime('now') WHERE order_id=?",
                (order_id,))
            self.svc.conn.execute(
                "UPDATE changeover_steps SET status='superseded', updated_at=datetime('now') "
                "WHERE order_id=? AND status='pending'", (order_id,))
            self.svc.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                                  ("changeover_cancelled", json.dumps(
                                      {"order_id": order_id, "operator": payload.get("operator", "")},
                                      ensure_ascii=False)))
            self.svc.conn.commit()
        return 200, {"ok": True, "cancelled": True, "order": self.get_order_view(order_id)}


def payload_reason(planned: dict[str, Any]) -> str:
    return "已暂存片不再留用，单独登记运出（改目标/编排变更）"


def verify_placement_rules(zone: dict[str, Any], placed: list[PlacedPiece]) -> list[dict[str, Any]]:
    """Final coverage/frame/seam check over concrete laid placements."""
    blockers: list[dict[str, Any]] = []
    required, maintenance = zone_required_cells(zone)
    frame_req = normalize_edge_requirements(zone.get("outer_frame"))
    required_seams = normalize_required_seams(zone.get("mandatory_seams"))
    covered: set[tuple[int, int]] = set()
    edge_owners: dict[tuple[str, int, int], set[str]] = {}
    edge_colors: dict[tuple[str, int, int], str] = {}
    for p in placed:
        covered.update(p.cells)
        if set(p.cells) & maintenance:
            blockers.append(blocker("actual_covers_maintenance", f"{p.piece_id} 压检修格",
                                    piece_id=p.piece_id))
        for eid, color in p.segment_colors.items():
            edge_owners.setdefault(eid, set()).add(p.piece_id)
            if eid in edge_colors and edge_colors[eid] != color:
                blockers.append(blocker("actual_seam_mismatch", "实际共边颜色冲突",
                                        edge=edge_key_to_str(eid)))
            edge_colors[eid] = color
            if eid in frame_req and frame_req[eid] != color:
                blockers.append(blocker("actual_frame_mismatch", "实际外框颜色不符",
                                        edge=edge_key_to_str(eid), expected=frame_req[eid],
                                        actual=color, piece_id=p.piece_id))
    gaps = sorted(required - covered)
    if gaps:
        blockers.append(blocker("actual_coverage_gap", "完工布置未全覆盖", gaps=[list(c) for c in gaps]))
    for eid in required_seams:
        if len(edge_owners.get(eid, set())) != 2:
            blockers.append(blocker("actual_mandatory_seam", "必接边不在两片之间",
                                   edge=edge_key_to_str(eid),
                                   owners=sorted(edge_owners.get(eid, set()))))
    return blockers


def _now() -> str:
    from datetime import datetime
    return datetime.now().replace(microsecond=0).isoformat()
