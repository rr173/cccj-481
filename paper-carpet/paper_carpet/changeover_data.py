"""Deterministic HTTP scenario fixtures for the changeover work-order demo.

The puzzle is a 5×3 hall.  The old exhibition is fully tiled by five physical
pieces with a removal chain anchored at two south boundary doors.  The new
target rearranges the four retained pieces (one 2×2 square stays put) and
brings in one new straight-triomino with a verifiable handover.

Edge colours are authored by a union-find over *canonical template edges*:
every unit edge that meets another piece in either assembly forces the two
canonical edge colours to be equal; boundary edges take the component colour
and the zone frame is registered from exactly those colours.  Thus the same
registered physical templates validate in both the old solver setup and the
explicit new target, regardless of the right-angle rotations used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .geometry import (
    TRANSFORM_SIDES,
    TRANSFORM_FNS,
    edge_descriptor,
    edge_id,
    normalize_cells,
    norm_cell,
)

# Shapes are the canonical template shapes (normalised to min 0).
L_SHAPE = [[0, 0], [1, 0], [0, 1]]          # L triomino
DOM_SHAPE = [[0, 0], [1, 0]]                # horizontal domino
SQ_SHAPE = [[0, 0], [1, 0], [0, 1], [1, 1]]  # 2×2 square
I3_SHAPE = [[0, 0], [1, 0], [2, 0]]         # straight triomino

HALL_BOUNDS = {"min_x": 0, "min_y": 0, "max_x": 4, "max_y": 2}

# Two registered boundary unit edges on the south frame.
ENTRY_EDGES = [
    {"cell": [0, 0], "side": "S", "label": "西南门 D1（正对 CO-M1 门口边）"},
    {"cell": [4, 0], "side": "S", "label": "东南门 D2（正对 CO-M3 门口边）"},
]

# Back-room usable integer cells: a tight 2×4 bench inside the 4×6 grid.
STORAGE_CELLS = [[x, y] for x in range(2) for y in range(4)]
STORAGE_SPEC = {"cells": STORAGE_CELLS}

# The handler's *wrong* manual storage choice for CO-M1: individually a legal
# flat L slot at anchor (0,2) identity, but it leaves the 2×4 bench without a
# disjoint placement for the second L and the domino -> packing deadlock.
WRONG_STORAGE_PIN = {
    "CO-M1": {"transform": "identity", "anchor": [0, 2]},
}

PALETTE = [
    "co-indigo", "co-teal", "co-rose", "co-amber", "co-cyan", "co-lime",
    "co-violet", "co-cobalt", "co-blue", "co-fuchsia", "co-slate",
    "co-emerald", "co-orchid", "co-mint", "co-gold", "co-coral",
]


@dataclass(frozen=True)
class AssemblyPlacement:
    piece_id: str
    shape: list[list[int]]
    transform: str
    anchor: tuple[int, int]


@dataclass
class DemoFixture:
    order_id: str = "CO-DEMO-01"
    old_zone_id: str = "co-old-hall"
    new_zone_id: str = "co-new-hall"
    initial: list[AssemblyPlacement] = field(default_factory=list)
    target: list[AssemblyPlacement] = field(default_factory=list)
    templates: dict[str, dict[str, Any]] = field(default_factory=dict)
    maker_of: dict[str, str] = field(default_factory=dict)
    pieces_by_maker: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    old_zone: dict[str, Any] = field(default_factory=dict)
    new_zone: dict[str, Any] = field(default_factory=dict)
    entry_edges: list[dict[str, Any]] = field(default_factory=list)
    storage_spec: dict[str, Any] = field(default_factory=dict)
    wrong_pin: dict[str, dict[str, Any]] = field(default_factory=dict)
    initial_piece_ids: list[str] = field(default_factory=list)
    new_piece_id: str = "CO-N1"

    def changeover_payload(self, *, storage_assignments: dict[str, Any] | None = None,
                           order_id: str | None = None) -> dict[str, Any]:
        return {
            "order_id": order_id or self.order_id,
            "operator": "换场经办-林砚",
            "zone": self.new_zone,
            "targets": [
                {"piece_id": p.piece_id, "transform": p.transform,
                 "anchor": list(p.anchor)} for p in self.target
            ],
            "entry_edges": [{"cell": e["cell"], "side": e["side"]} for e in self.entry_edges],
            "storage": self.storage_spec,
            **({"storage_assignments": storage_assignments}
               if storage_assignments is not None else {}),
            "note": "两场展览换场：旧展纸毯拆下，新展按指定落位与朝向铺设",
        }


class _DSU:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _canonical_outer_nodes(shape: list[list[int]]) -> list[tuple[tuple[int, int], str]]:
    cells = {norm_cell(c) for c in shape}
    nodes: list[tuple[tuple[int, int], str]] = []
    for cell in sorted(cells):
        x, y = cell
        for side in ("N", "E", "S", "W"):
            dx, dy = {"N": (0, 1), "E": (1, 0), "S": (0, -1), "W": (-1, 0)}[side]
            if (x + dx, y + dy) not in cells:
                nodes.append((cell, side))
    return nodes


def _global_eid(shape: list[list[int]], cell0: tuple[int, int], side0: str,
                transform: str, anchor: tuple[int, int]) -> tuple[str, int, int]:
    tx, ty = TRANSFORM_FNS[transform](*cell0)
    transformed = [TRANSFORM_FNS[transform](*c) for c in shape]
    _normalized, min_x, min_y = normalize_cells(transformed)
    gx = tx - min_x + anchor[0]
    gy = ty - min_y + anchor[1]
    gside = TRANSFORM_SIDES[transform][side0]
    return edge_id((gx, gy), gside)


def build_demo() -> DemoFixture:
    # ---- Assemblies ---------------------------------------------------------
    initial = [
        AssemblyPlacement("CO-K1", SQ_SHAPE, "identity", (3, 1)),    # kept NE 2×2
        AssemblyPlacement("CO-M1", L_SHAPE, "identity", (0, 0)),     # SW door piece
        AssemblyPlacement("CO-M2", L_SHAPE, "rotate180", (1, 0)),    # centre-south L
        AssemblyPlacement("CO-M3", DOM_SHAPE, "identity", (3, 0)),     # SE domino / D2 door
        AssemblyPlacement("CO-X1", I3_SHAPE, "identity", (0, 2)),      # north bar -> exit
    ]
    target = [
        AssemblyPlacement("CO-K1", SQ_SHAPE, "identity", (3, 1)),     # identical pose -> keep
        AssemblyPlacement("CO-M1", L_SHAPE, "rotate90", (0, 1)),      # NW L
        AssemblyPlacement("CO-M2", L_SHAPE, "rotate270", (0, 0)),      # SW L (new pose)
        AssemblyPlacement("CO-M3", DOM_SHAPE, "rotate90", (2, 1)),    # vertical mid-top domino
        AssemblyPlacement("CO-N1", I3_SHAPE, "identity", (2, 0)),     # new south-right bar
    ]
    shape_of = {p.piece_id: p.shape for p in initial + target}
    # Allowed orientations: exactly the ones each physical piece is used in.
    allowed: dict[str, list[str]] = {
        "CO-K1": ["identity"],
        "CO-M1": ["identity", "rotate90"],
        "CO-M2": ["rotate180", "rotate270"],
        "CO-M3": ["identity", "rotate90"],
        "CO-X1": ["identity"],
        "CO-N1": ["identity"],
    }
    maker_of = {
        "CO-K1": "A", "CO-M1": "A", "CO-M3": "A", "CO-N1": "A",
        "CO-M2": "B", "CO-X1": "B",
    }

    dsu = _DSU()

    def register_assembly(placements: list[AssemblyPlacement]) -> dict[
        tuple[str, int, int], list[tuple[str, tuple[int, int], str]]]:
        """Union canonical edges that meet in this assembly; return eid→nodes."""
        eid_to_nodes: dict[tuple[str, int, int], list[tuple[str, tuple[int, int], str]]] = {}
        for ap in placements:
            for cell0, side0 in _canonical_outer_nodes(ap.shape):
                node = (ap.piece_id, cell0, side0)
                dsu.find(node)
                eid = _global_eid(ap.shape, cell0, side0, ap.transform, ap.anchor)
                eid_to_nodes.setdefault(eid, []).append(node)
        for nodes in eid_to_nodes.values():
            for n in nodes[1:]:
                dsu.union(nodes[0], n)
        return eid_to_nodes

    initial_eid_nodes = register_assembly(initial)
    target_eid_nodes = register_assembly(target)

    # Colour each DSU component deterministically.
    roots: dict[Any, int] = {}
    node_color: dict[tuple[str, tuple[int, int], str], str] = {}
    for node in list(dsu.parent.keys()):
        root = dsu.find(node)
        if root not in roots:
            roots[root] = len(roots)
        node_color[node] = PALETTE[roots[root] % len(PALETTE)]

    # ---- Templates with canonical edge colours ------------------------------
    templates: dict[str, dict[str, Any]] = {}
    names = {
        "CO-K1": "换场Demo A站 2×2 方片 CO-K1",
        "CO-M1": "换场Demo A站 L 裁片 CO-M1",
        "CO-M3": "换场Demo A站 双格裁片 CO-M3",
        "CO-N1": "换场Demo A站 三格直条新片 CO-N1",
        "CO-M2": "换场Demo B站 L 裁片 CO-M2",
        "CO-X1": "换场Demo B站 三格直条退场片 CO-X1",
    }
    for pid, shape in shape_of.items():
        edge_colors = []
        for cell0, side0 in _canonical_outer_nodes(shape):
            edge_colors.append({
                "cell": [cell0[0], cell0[1]], "side": side0,
                "color": node_color[(pid, cell0, side0)],
            })
        templates[pid] = {
            "id": f"T-{pid}",
            "code": f"T-{pid}",
            "name": names[pid],
            "shape": [list(c) for c in shape],
            "edge_colors": edge_colors,
            "allowed_transforms": allowed[pid],
            "version": 1,
        }

    def zone_for(zone_id: str, name: str,
                 eid_nodes: dict[tuple[str, int, int], list[tuple[str, tuple[int, int], str]]],
                 seam_eids: list[tuple[str, int, int]]) -> dict[str, Any]:
        frame_edges: list[dict[str, str]] = []
        x0, x1 = HALL_BOUNDS["min_x"], HALL_BOUNDS["max_x"]
        y0, y1 = HALL_BOUNDS["min_y"], HALL_BOUNDS["max_y"]
        boundary: set[tuple[str, int, int]] = set()
        for x in range(x0, x1 + 1):
            boundary.add(edge_id((x, y0), "S"))
            boundary.add(edge_id((x, y1), "N"))
        for y in range(y0, y1 + 1):
            boundary.add(edge_id((x0, y), "W"))
            boundary.add(edge_id((x1, y), "E"))
        for eid in sorted(boundary):
            nodes = eid_nodes.get(eid)
            if not nodes:
                continue
            color = node_color[nodes[0]]
            desc = edge_descriptor(eid)
            frame_edges.append({"cell": desc["cell"], "side": desc["side"], "color": color})
        seams = []
        for eid in seam_eids:
            desc = edge_descriptor(eid)
            seams.append({"cell": desc["cell"], "side": desc["side"]})
        return {
            "zone_id": zone_id,
            "name": name,
            "bounds": dict(HALL_BOUNDS),
            "frame_cells": [[x, y] for x in range(x0, x1 + 1) for y in (y0, y1)]
                           + [[x0, y] for y in range(y0 + 1, y1)]
                           + [[x1, y] for y in range(y0 + 1, y1)],
            "outer_frame": {"edges": frame_edges},
            "maintenance_cells": [],
            "mandatory_seams": seams,
        }

    # Pick a few internal shared edges per assembly as mandatory seams.
    def shared_eids(placements: list[AssemblyPlacement], want: int) -> list[tuple[str, int, int]]:
        seen: dict[tuple[str, int, int], set[str]] = {}
        for ap in placements:
            from .geometry import expand_placement
            placed = expand_placement(
                placement_id=f"seed-{ap.piece_id}",
                piece={"piece_id": ap.piece_id}, template=templates[ap.piece_id],
                transform=ap.transform, anchor=ap.anchor)
            for eid in placed.segment_colors:
                seen.setdefault(eid, set()).add(ap.piece_id)
        internal = [eid for eid, pids in seen.items() if len(pids) == 2]
        return internal[:want]

    old_seams = shared_eids(initial, 4)
    new_seams = shared_eids(target, 4)
    old_zone = zone_for("co-old-hall", "旧展换场前分区（5×3）", initial_eid_nodes, old_seams)
    new_zone = zone_for("co-new-hall", "新展目标分区（5×3）", target_eid_nodes, new_seams)

    pieces_by_maker: dict[str, list[dict[str, str]]] = {"A": [], "B": []}
    for pid in ["CO-K1", "CO-M1", "CO-M3", "CO-N1", "CO-M2", "CO-X1"]:
        pieces_by_maker[maker_of[pid]].append(
            {"piece_id": pid, "template_id": f"T-{pid}", "serial": pid})

    return DemoFixture(
        order_id="CO-DEMO-01",
        old_zone_id="co-old-hall",
        new_zone_id="co-new-hall",
        initial=initial,
        target=target,
        templates=templates,
        maker_of=maker_of,
        pieces_by_maker=pieces_by_maker,
        old_zone=old_zone,
        new_zone=new_zone,
        entry_edges=ENTRY_EDGES,
        storage_spec=STORAGE_SPEC,
        wrong_pin=WRONG_STORAGE_PIN,
        initial_piece_ids=[p.piece_id for p in initial],
        new_piece_id="CO-N1",
    )


def initial_placement_expectations(fx: DemoFixture) -> dict[str, dict[str, Any]]:
    """piece_id -> {transform, anchor, cells} for the designed old layout."""
    from .geometry import expand_placement
    out: dict[str, dict[str, Any]] = {}
    for ap in fx.initial:
        placed = expand_placement(
            placement_id=f"expect-{ap.piece_id}", piece={"piece_id": ap.piece_id},
            template=fx.templates[ap.piece_id], transform=ap.transform, anchor=ap.anchor)
        out[ap.piece_id] = {"transform": ap.transform, "anchor": list(ap.anchor),
                            "cells": [list(c) for c in placed.cells]}
    return out
