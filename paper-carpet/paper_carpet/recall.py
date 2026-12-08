"""追缴（召回）追溯：从最初返库基准格出发，沿再制台账与再返库记录找问题材料去向。

追溯是纯读取：每个问题基准格要么仍在本站返库库存（追缴到格），要么已耗用
转入后继实片（整片追缴，含在制作站库存 / 已绑定 / 已移交 / 已铺的成品），
要么已报废（凭再制台账记录交代）。已转入后继的格不会再派给历史父片；再制片
再次返库时沿新的返库编号继续追。同一格的去向路径（trace）随案件保存，命中
实片的原因可逐格核对。仅同模板或与受影响片相邻的实片不会进入追溯结果。
"""

from __future__ import annotations

import sqlite3
from typing import Any

# Item kinds produced by the trace.
KIND_RETURN_CELL = "return_cell"
KIND_PIECE = "piece"
KIND_SCRAP = "scrap_record"

# Item statuses.
STATUS_PENDING = "pending"            # 待实际隔离
STATUS_ISOLATED = "isolated"          # 已登记隔离
STATUS_SCRAPPED = "scrapped_history"  # 历史报废，凭原记录交代
STATUS_MOVED = "moved"                # 材料已转入后继条目（历史去向，不是待办）

# Holder labels (持有端).
HOLDER_MAKER_INVENTORY = "maker_inventory"
HOLDER_MAKER_RETURN_STOCK = "maker_return_stock"
HOLDER_INSTALL = "install"
HOLDER_ISOLATED = "isolated"
HOLDER_NONE = "-"


class RecallTraceError(ValueError):
    """A problem cell cannot be traced (e.g. not part of the origin return)."""


def _fmt_cell(cell: tuple[int, int]) -> str:
    return f"({cell[0]},{cell[1]})"


def trace_problem_cells(
    conn: sqlite3.Connection,
    origin_return_id: str,
    cells: list[list[int]],
) -> dict[str, Any]:
    """Trace every problem base cell to its current whereabouts.

    Returns ``{"items": {item_key: item}, "traces": {"x,y": [steps]}}``.
    ``items`` are keyed by stable item keys (``return_cell:RET:x,y``,
    ``piece:PID``, ``scrap:return:RET:x,y`` / ``scrap:piece:PID:x,y``).
    """
    return_row = conn.execute(
        "SELECT return_id, piece_id, physical_snapshot_json FROM return_stock WHERE return_id=?",
        (origin_return_id,),
    ).fetchone()
    if return_row is None:
        raise RecallTraceError(f"return stock {origin_return_id} not found")

    items: dict[str, dict[str, Any]] = {}
    traces: dict[str, list[dict[str, Any]]] = {}
    for raw in cells:
        cell = (int(raw[0]), int(raw[1]))
        path: list[dict[str, Any]] = []
        origin = (origin_return_id, cell)
        _follow_return_cell(conn, origin_return_id, cell, origin, items, path, set())
        traces[f"{cell[0]},{cell[1]}"] = path
    return {"items": items, "traces": traces}


def _merge_item(
    items: dict[str, dict[str, Any]],
    item_key: str,
    *,
    kind: str,
    status: str,
    holder: str,
    origin: tuple[str, tuple[int, int]],
    hit_reason: str,
    piece_id: str | None = None,
    return_id: str | None = None,
    cell: tuple[int, int] | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    source = {"return_id": origin[0], "cell": [origin[1][0], origin[1][1]]}
    existing = items.get(item_key)
    if existing is None:
        items[item_key] = {
            "item_key": item_key,
            "kind": kind,
            "status": status,
            "holder": holder,
            "piece_id": piece_id,
            "return_id": return_id,
            "cell": list(cell) if cell is not None else None,
            "source_cells": [source],
            "hit_reason": hit_reason,
            "detail": detail or {},
        }
        return
    if source not in existing["source_cells"]:
        existing["source_cells"].append(source)
    if hit_reason not in existing["hit_reason"]:
        existing["hit_reason"] = f"{existing['hit_reason']}；{hit_reason}"


def _follow_return_cell(
    conn: sqlite3.Connection,
    return_id: str,
    cell: tuple[int, int],
    origin: tuple[str, tuple[int, int]],
    items: dict[str, dict[str, Any]],
    path: list[dict[str, Any]],
    visited: set[tuple[Any, ...]],
) -> None:
    key = ("return_cell", return_id, cell)
    if key in visited:
        raise RecallTraceError(f"trace loop at return {return_id} cell {cell}")
    visited.add(key)
    row = conn.execute(
        "SELECT state FROM return_cells WHERE return_id=? AND cell_x=? AND cell_y=?",
        (return_id, cell[0], cell[1]),
    ).fetchone()
    if row is None:
        raise RecallTraceError(
            f"cell {_fmt_cell(cell)} is not part of return stock {return_id}")
    state = str(row["state"])
    path.append({"step": "return_cell", "return_id": return_id,
                 "cell": [cell[0], cell[1]], "state": state})

    if state in {"available", "isolated"}:
        item_key = f"return_cell:{return_id}:{cell[0]},{cell[1]}"
        _merge_item(
            items, item_key,
            kind=KIND_RETURN_CELL,
            status=STATUS_PENDING if state == "available" else STATUS_ISOLATED,
            holder=HOLDER_MAKER_RETURN_STOCK if state == "available" else HOLDER_ISOLATED,
            origin=origin,
            hit_reason=(
                f"问题基准格 {_fmt_cell(origin[1])} 仍在返库 {return_id} 的可裁库存中，"
                "追缴到格" if state == "available" else
                f"问题基准格 {_fmt_cell(origin[1])} 所在返库格 {return_id} "
                f"{_fmt_cell(cell)} 已登记隔离"),
            return_id=return_id,
            cell=cell,
        )
        return

    if state == "scrapped":
        cons = conn.execute(
            "SELECT job_id, recorded_at FROM remake_consumptions "
            "WHERE return_id=? AND cell_x=? AND cell_y=? AND disposition='scrapped'",
            (return_id, cell[0], cell[1]),
        ).fetchone()
        job_id = cons["job_id"] if cons else None
        path.append({"step": "scrapped", "job_id": job_id,
                     "recorded_at": cons["recorded_at"] if cons else None})
        _merge_item(
            items, f"scrap:return:{return_id}:{cell[0]},{cell[1]}",
            kind=KIND_SCRAP,
            status=STATUS_SCRAPPED,
            holder=HOLDER_NONE,
            origin=origin,
            hit_reason=(
                f"问题基准格 {_fmt_cell(origin[1])} 已在再制 {job_id} 中报废，"
                "凭原台账记录交代"),
            return_id=return_id,
            cell=cell,
            detail={"job_id": job_id,
                    "recorded_at": cons["recorded_at"] if cons else None},
        )
        return

    # state == "consumed": follow the successor piece, never the historical parent.
    cons = conn.execute(
        "SELECT job_id, output_piece_id, output_cell_x, output_cell_y "
        "FROM remake_consumptions "
        "WHERE return_id=? AND cell_x=? AND cell_y=? AND disposition='consumed'",
        (return_id, cell[0], cell[1]),
    ).fetchone()
    if cons is None:
        raise RecallTraceError(
            f"return {return_id} cell {_fmt_cell(cell)} is consumed but has no ledger row")
    path.append({
        "step": "remake_consume",
        "job_id": cons["job_id"],
        "output_piece_id": cons["output_piece_id"],
        "output_cell": [cons["output_cell_x"], cons["output_cell_y"]],
    })
    _follow_piece(conn, str(cons["output_piece_id"]),
                  (int(cons["output_cell_x"]), int(cons["output_cell_y"])),
                  origin, items, path, visited)


def _follow_piece(
    conn: sqlite3.Connection,
    piece_id: str,
    cell: tuple[int, int],
    origin: tuple[str, tuple[int, int]],
    items: dict[str, dict[str, Any]],
    path: list[dict[str, Any]],
    visited: set[tuple[Any, ...]],
) -> None:
    key = ("piece", piece_id, cell)
    if key in visited:
        raise RecallTraceError(f"trace loop at piece {piece_id} cell {cell}")
    visited.add(key)
    piece = conn.execute(
        "SELECT piece_id, status, bound_claim_id, bound_target FROM pieces WHERE piece_id=?",
        (piece_id,),
    ).fetchone()
    if piece is None:
        raise RecallTraceError(f"piece {piece_id} not found while tracing")
    status = str(piece["status"])
    path.append({"step": "piece", "piece_id": piece_id,
                 "cell": [cell[0], cell[1]], "status": status})

    if status in {"registered", "remade", "bound", "handed_over", "isolated"}:
        holder = {
            "registered": HOLDER_MAKER_INVENTORY,
            "remade": HOLDER_MAKER_INVENTORY,
            "bound": HOLDER_MAKER_INVENTORY,
            "handed_over": HOLDER_INSTALL,
            "isolated": HOLDER_ISOLATED,
        }[status]
        item_status = STATUS_ISOLATED if status == "isolated" else STATUS_PENDING
        detail: dict[str, Any] = {}
        if piece["bound_claim_id"]:
            detail["bound_claim_id"] = piece["bound_claim_id"]
            detail["bound_target"] = piece["bound_target"]
        holder_text = {
            HOLDER_MAKER_INVENTORY: "制作站库存",
            HOLDER_INSTALL: "安装台/领取人",
            HOLDER_ISOLATED: "已隔离",
        }[holder]
        _merge_item(
            items, f"piece:{piece_id}",
            kind=KIND_PIECE,
            status=item_status,
            holder=holder,
            origin=origin,
            hit_reason=(
                f"问题基准格 {_fmt_cell(origin[1])} 经再制转入实片 {piece_id} "
                f"（片内格 {_fmt_cell(cell)}），含问题格的成品整片追缴"
                f"（持有端：{holder_text}）"),
            piece_id=piece_id,
            detail=detail,
        )
        return

    if status == "returned":
        ret = conn.execute(
            "SELECT return_id FROM return_stock WHERE piece_id=? ORDER BY received_at DESC LIMIT 1",
            (piece_id,),
        ).fetchone()
        if ret is None:
            raise RecallTraceError(
                f"piece {piece_id} is returned but has no return stock record")
        path.append({"step": "piece_return", "return_id": ret["return_id"]})
        # The re-returned snapshot keeps the piece's normalised coordinates.
        _follow_return_cell(conn, str(ret["return_id"]), cell, origin, items, path, visited)
        return

    if status == "consumed":
        cons = conn.execute(
            "SELECT job_id, output_piece_id, output_cell_x, output_cell_y "
            "FROM remake_consumptions "
            "WHERE input_piece_id=? AND cell_x=? AND cell_y=? AND disposition='consumed'",
            (piece_id, cell[0], cell[1]),
        ).fetchone()
        if cons is None:
            raise RecallTraceError(
                f"piece {piece_id} cell {_fmt_cell(cell)} is consumed but has no ledger row")
        path.append({
            "step": "remake_consume",
            "job_id": cons["job_id"],
            "output_piece_id": cons["output_piece_id"],
            "output_cell": [cons["output_cell_x"], cons["output_cell_y"]],
        })
        _follow_piece(conn, str(cons["output_piece_id"]),
                      (int(cons["output_cell_x"]), int(cons["output_cell_y"])),
                      origin, items, path, visited)
        return

    if status == "scrapped":
        cons = conn.execute(
            "SELECT job_id, recorded_at FROM remake_consumptions "
            "WHERE input_piece_id=? AND cell_x=? AND cell_y=? AND disposition='scrapped'",
            (piece_id, cell[0], cell[1]),
        ).fetchone()
        job_id = cons["job_id"] if cons else None
        path.append({"step": "scrapped", "job_id": job_id,
                     "recorded_at": cons["recorded_at"] if cons else None})
        _merge_item(
            items, f"scrap:piece:{piece_id}:{cell[0]},{cell[1]}",
            kind=KIND_SCRAP,
            status=STATUS_SCRAPPED,
            holder=HOLDER_NONE,
            origin=origin,
            hit_reason=(
                f"问题基准格 {_fmt_cell(origin[1])} 所在实片 {piece_id} 已在再制 "
                f"{job_id} 中报废，凭原台账记录交代"),
            piece_id=piece_id,
            cell=cell,
            detail={"job_id": job_id,
                    "recorded_at": cons["recorded_at"] if cons else None},
        )
        return

    raise RecallTraceError(f"piece {piece_id} has unsupported status {status} for tracing")
