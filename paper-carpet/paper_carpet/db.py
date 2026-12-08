"""SQLite schema and connection helpers.

Each process owns one database file.  Maker A, maker B and the installation
table therefore have independent persistence and can be restarted without
losing their own records.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA_MAKER = """
CREATE TABLE IF NOT EXISTS studio (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS templates (
    id TEXT PRIMARY KEY,
    studio_id TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    template_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pieces (
    piece_id TEXT PRIMARY KEY,
    studio_id TEXT NOT NULL,
    template_id TEXT NOT NULL,
    serial TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'registered' CHECK (status IN ('registered', 'bound', 'handed_over',
        'returned', 'remade', 'consumed', 'scrapped', 'isolated')),
    condition TEXT NOT NULL DEFAULT 'ok' CHECK (condition IN ('ok', 'defective')),
    bound_claim_id TEXT,
    bound_target TEXT,
    receipt_token TEXT,
    defect_reason TEXT,
    defect_at TEXT,
    piece_kind TEXT NOT NULL DEFAULT 'original',
    origin_return_id TEXT,
    physical_snapshot_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_pieces_claim ON pieces(bound_claim_id);
CREATE INDEX IF NOT EXISTS idx_pieces_template ON pieces(template_id);

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT NOT NULL,
    studio_id TEXT NOT NULL,
    target TEXT NOT NULL,
    receipt_token TEXT NOT NULL,
    piece_ids_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'bound',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (studio_id, claim_id)
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL UNIQUE,
    claim_id TEXT NOT NULL,
    target TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    piece_ids_json TEXT NOT NULL,
    receipt_token TEXT,
    event_id TEXT,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    source TEXT NOT NULL DEFAULT 'maker_console',
    payload_json TEXT NOT NULL,
    sync_status TEXT NOT NULL DEFAULT 'pending',
    synced_at TEXT,
    last_sync_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_handoffs_claim ON handoffs(claim_id);

-- 退场实片返库：每片对应一次真实拆除，同一拆除只入库一次。
CREATE TABLE IF NOT EXISTS return_stock (
    return_id TEXT PRIMARY KEY,
    removal_event_id TEXT NOT NULL UNIQUE,
    studio_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    origin_kind TEXT NOT NULL CHECK (origin_kind IN ('original', 'remade')),
    physical_snapshot_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    return_receipt_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'in_stock'
        CHECK (status IN ('in_stock', 'consumed', 'scrapped', 'partial', 'isolated')),
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_return_stock_piece ON return_stock(piece_id);
CREATE INDEX IF NOT EXISTS idx_return_stock_removal ON return_stock(removal_event_id);

-- 返库片按“原返库编号 + 基准格位”记账，每格只能耗用或报废一次。
-- 追缴隔离的格永久退出可裁库存（isolated）。
CREATE TABLE IF NOT EXISTS return_cells (
    return_id TEXT NOT NULL,
    cell_x INTEGER NOT NULL,
    cell_y INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('available', 'consumed', 'scrapped', 'isolated')),
    remake_job_id TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (return_id, cell_x, cell_y)
);
CREATE INDEX IF NOT EXISTS idx_return_cells_state ON return_cells(state);

-- 一次实际再制登记：同号同内容幂等，同号改内容冲突，整体事务。
CREATE TABLE IF NOT EXISTS remake_jobs (
    job_id TEXT PRIMARY KEY,
    studio_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    request_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    output_piece_ids_json TEXT NOT NULL,
    direct_recycle INTEGER NOT NULL DEFAULT 0,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 再制实际耗用/报废台账（重启后可核对）。
CREATE TABLE IF NOT EXISTS remake_consumptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    return_id TEXT,
    input_piece_id TEXT,
    cell_x INTEGER NOT NULL,
    cell_y INTEGER NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('consumed', 'scrapped')),
    output_piece_id TEXT,
    output_cell_x INTEGER,
    output_cell_y INTEGER,
    origin_return_id TEXT,
    origin_piece_id TEXT,
    origin_cell_x INTEGER,
    origin_cell_y INTEGER,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_consumption_job ON remake_consumptions(job_id);
CREATE INDEX IF NOT EXISTS idx_consumption_return_cell
    ON remake_consumptions(return_id, cell_x, cell_y);

-- 再制新片逐格来源链：经过多次裁分、旋转、拼接也能追溯到最初返库片。
CREATE TABLE IF NOT EXISTS piece_provenance (
    piece_id TEXT NOT NULL,
    output_cell_x INTEGER NOT NULL,
    output_cell_y INTEGER NOT NULL,
    origin_return_id TEXT NOT NULL,
    origin_piece_id TEXT NOT NULL,
    origin_cell_x INTEGER NOT NULL,
    origin_cell_y INTEGER NOT NULL,
    remake_job_id TEXT NOT NULL,
    chain_json TEXT NOT NULL,
    PRIMARY KEY (piece_id, output_cell_x, output_cell_y)
);
CREATE INDEX IF NOT EXISTS idx_provenance_origin ON piece_provenance(origin_piece_id);

-- 追缴案件：以本站一笔最初返库编号 + 基准格坐标开案。
CREATE TABLE IF NOT EXISTS recall_cases (
    case_id TEXT PRIMARY KEY,
    studio_id TEXT NOT NULL,
    origin_return_id TEXT NOT NULL,
    cells_json TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    case_version INTEGER NOT NULL DEFAULT 1,
    payload_hash TEXT NOT NULL DEFAULT '',
    trace_json TEXT NOT NULL DEFAULT '{}',
    install_case_status TEXT NOT NULL DEFAULT 'unconfirmed'
        CHECK (install_case_status IN ('unconfirmed', 'confirmed')),
    install_confirmed_at TEXT,
    sync_status TEXT NOT NULL DEFAULT 'pending',
    synced_at TEXT,
    last_sync_error TEXT,
    request_hash TEXT NOT NULL,
    opened_by TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 追缴条目：问题材料当前去向（返库格 / 整片 / 历史报废凭据），随台账刷新。
CREATE TABLE IF NOT EXISTS recall_items (
    case_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    holder TEXT,
    piece_id TEXT,
    return_id TEXT,
    cell_x INTEGER,
    cell_y INTEGER,
    source_cells_json TEXT NOT NULL DEFAULT '[]',
    hit_reason TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (case_id, item_key)
);
CREATE INDEX IF NOT EXISTS idx_recall_items_piece ON recall_items(piece_id);

-- 隔离登记凭据：按 isolation_id 幂等，重送不覆盖已确认凭据。
CREATE TABLE IF NOT EXISTS recall_isolations (
    isolation_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    piece_id TEXT,
    return_id TEXT,
    cell_x INTEGER,
    cell_y INTEGER,
    operator TEXT,
    note TEXT,
    source TEXT NOT NULL DEFAULT 'maker',
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (case_id, item_key)
);

-- 案件生命周期事件台账（重启后可核对）。
CREATE TABLE IF NOT EXISTS recall_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_recall_events_case ON recall_events(case_id);
"""

# Pieces table evolved to carry remade pieces and their physical provenance.
# 'isolated' marks recall-isolated material that permanently left normal flows.
PIECES_NEW_STATUS = "('registered', 'bound', 'handed_over', 'returned', 'remade', 'consumed', 'scrapped', 'isolated')"
PIECES_ADDED_COLUMNS = {
    "piece_kind": "TEXT NOT NULL DEFAULT 'original'",
    "origin_return_id": "TEXT",
    "physical_snapshot_json": "TEXT",
}


def _migrate_maker_pieces(conn: sqlite3.Connection) -> None:
    """Add remanufacture columns and widen the status CHECK on pre-existing DBs."""
    info = conn.execute("PRAGMA table_info(pieces)").fetchall()
    if not info:
        return
    existing = {row["name"] for row in info}
    needs_rebuild = False
    add_columns: list[tuple[str, str]] = []
    for name, decl in PIECES_ADDED_COLUMNS.items():
        if name not in existing:
            add_columns.append((name, decl))
    check_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='pieces'"
    ).fetchone()
    if check_row and "'isolated'" not in (check_row["sql"] or ""):
        needs_rebuild = True
    for name, decl in add_columns:
        conn.execute(f"ALTER TABLE pieces ADD COLUMN {name} {decl}")
    if not needs_rebuild:
        return
    conn.executescript(
        """
        ALTER TABLE pieces RENAME TO pieces_legacy;
        CREATE TABLE pieces (
            piece_id TEXT PRIMARY KEY,
            studio_id TEXT NOT NULL,
            template_id TEXT NOT NULL,
            serial TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'registered' CHECK (status IN """ + PIECES_NEW_STATUS + """),
            condition TEXT NOT NULL DEFAULT 'ok' CHECK (condition IN ('ok', 'defective')),
            bound_claim_id TEXT,
            bound_target TEXT,
            receipt_token TEXT,
            defect_reason TEXT,
            defect_at TEXT,
            piece_kind TEXT NOT NULL DEFAULT 'original',
            origin_return_id TEXT,
            physical_snapshot_json TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO pieces(piece_id, studio_id, template_id, serial, status, condition,
                           bound_claim_id, bound_target, receipt_token, defect_reason, defect_at,
                           piece_kind, origin_return_id, physical_snapshot_json, created_at, updated_at)
        SELECT piece_id, studio_id, template_id, serial, status, condition,
               bound_claim_id, bound_target, receipt_token, defect_reason, defect_at,
               'original', NULL, NULL, created_at, updated_at
        FROM pieces_legacy;
        DROP TABLE pieces_legacy;
        CREATE INDEX IF NOT EXISTS idx_pieces_claim ON pieces(bound_claim_id);
        CREATE INDEX IF NOT EXISTS idx_pieces_template ON pieces(template_id);
        """
    )

def _migrate_check_constraint(conn: sqlite3.Connection, table: str, marker: str,
                              create_sql: str, copy_columns: str,
                              index_sql: str = "") -> None:
    """Rebuild ``table`` when its CHECK constraint predates ``marker``."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not row or marker in (row["sql"] or ""):
        return
    conn.executescript(
        f"""
        ALTER TABLE {table} RENAME TO {table}_legacy;
        {create_sql}
        INSERT INTO {table}({copy_columns}) SELECT {copy_columns} FROM {table}_legacy;
        DROP TABLE {table}_legacy;
        {index_sql}
        """
    )


def _migrate_maker_return_cells(conn: sqlite3.Connection) -> None:
    _migrate_check_constraint(
        conn, "return_cells", "'isolated'",
        """
        CREATE TABLE return_cells (
            return_id TEXT NOT NULL,
            cell_x INTEGER NOT NULL,
            cell_y INTEGER NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('available', 'consumed', 'scrapped', 'isolated')),
            remake_job_id TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (return_id, cell_x, cell_y)
        );
        """,
        "return_id, cell_x, cell_y, state, remake_job_id, updated_at",
        "CREATE INDEX IF NOT EXISTS idx_return_cells_state ON return_cells(state);",
    )


def _migrate_maker_return_stock(conn: sqlite3.Connection) -> None:
    _migrate_check_constraint(
        conn, "return_stock", "'isolated'",
        """
        CREATE TABLE return_stock (
            return_id TEXT PRIMARY KEY,
            removal_event_id TEXT NOT NULL UNIQUE,
            studio_id TEXT NOT NULL,
            piece_id TEXT NOT NULL,
            maker_id TEXT NOT NULL,
            origin_kind TEXT NOT NULL CHECK (origin_kind IN ('original', 'remade')),
            physical_snapshot_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL,
            return_receipt_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'in_stock'
                CHECK (status IN ('in_stock', 'consumed', 'scrapped', 'partial', 'isolated')),
            occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """,
        "return_id, removal_event_id, studio_id, piece_id, maker_id, origin_kind, "
        "physical_snapshot_json, provenance_json, return_receipt_json, status, "
        "occurred_at, received_at",
        """
        CREATE INDEX IF NOT EXISTS idx_return_stock_piece ON return_stock(piece_id);
        CREATE INDEX IF NOT EXISTS idx_return_stock_removal ON return_stock(removal_event_id);
        """,
    )

SCHEMA_INSTALL = """
CREATE TABLE IF NOT EXISTS zones (
    zone_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    zone_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS makers (
    maker_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    receipt_token TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    plan_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS claim_pieces (
    claim_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    maker_claim_id TEXT NOT NULL,
    target TEXT NOT NULL,
    binding_status TEXT NOT NULL DEFAULT 'bound',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (claim_id, maker_id, piece_id)
);
CREATE INDEX IF NOT EXISTS idx_claim_pieces_piece ON claim_pieces(maker_id, piece_id);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    handoff_id TEXT,
    claim_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    target TEXT NOT NULL,
    piece_ids_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    ingested_at TEXT NOT NULL DEFAULT (datetime('now')),
    source TEXT NOT NULL DEFAULT 'http'
);
CREATE INDEX IF NOT EXISTS idx_receipts_claim ON receipts(claim_id);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    zone_id TEXT NOT NULL,
    zone_version INTEGER NOT NULL,
    claim_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    complete INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_plans_zone ON plans(zone_id, created_at);

CREATE TABLE IF NOT EXISTS placement_states (
    piece_id TEXT PRIMARY KEY,
    maker_id TEXT NOT NULL,
    placement_id TEXT NOT NULL,
    plan_id TEXT,
    template_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('laid', 'removed')),
    placement_json TEXT NOT NULL,
    laid_at TEXT,
    removed_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS lay_events (
    event_id TEXT PRIMARY KEY,
    placement_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    plan_id TEXT,
    operator TEXT NOT NULL,
    cells_json TEXT NOT NULL,
    occurred_at TEXT,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lay_piece ON lay_events(piece_id);

CREATE TABLE IF NOT EXISTS removal_events (
    event_id TEXT PRIMARY KEY,
    placement_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    reason TEXT,
    occurred_at TEXT,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_removal_piece ON removal_events(piece_id);

CREATE TABLE IF NOT EXISTS defect_reports (
    defect_id TEXT PRIMARY KEY,
    maker_id TEXT,
    piece_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    operator TEXT NOT NULL,
    reported_at TEXT NOT NULL DEFAULT (datetime('now')),
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_defect_piece ON defect_reports(piece_id);

CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS catalog_cache (
    maker_id TEXT PRIMARY KEY,
    catalog_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 安装台发起的实片返库交接：按制作站 + 实片标识对应一次真实拆除。
-- 同一拆除（removal_event_id）只允许一次成功返库。
CREATE TABLE IF NOT EXISTS return_handoffs (
    return_id TEXT PRIMARY KEY,
    removal_event_id TEXT NOT NULL UNIQUE,
    maker_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    target_maker_id TEXT NOT NULL,
    physical_snapshot_json TEXT NOT NULL,
    return_receipt_json TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected')),
    operator TEXT,
    reason TEXT,
    occurred_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_return_handoffs_piece ON return_handoffs(piece_id);
CREATE INDEX IF NOT EXISTS idx_return_handoffs_maker ON return_handoffs(target_maker_id);

-- 安装台收到的追缴案件：按配置的制作站接收，确认后覆盖才算被承认。
CREATE TABLE IF NOT EXISTS install_recall_cases (
    case_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    case_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received' CHECK (status IN ('received', 'confirmed')),
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    confirmed_at TEXT,
    confirm_operator TEXT,
    ack_status TEXT NOT NULL DEFAULT 'pending',
    acked_at TEXT,
    last_ack_error TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (maker_id, case_id)
);

-- 安装台登记的实物隔离：核实后登记，同步到制作站可断线续办。
CREATE TABLE IF NOT EXISTS install_recall_isolations (
    isolation_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    operator TEXT,
    note TEXT,
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    sync_status TEXT NOT NULL DEFAULT 'pending',
    synced_at TEXT,
    last_sync_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_install_recall_iso_case ON install_recall_isolations(case_id);

-- 换场工单：同一安装台同时只有一份 active 工单；重启后按本表续办。
CREATE TABLE IF NOT EXISTS changeover_orders (
    order_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'published'
        CHECK (status IN ('published', 'in_progress', 'completed', 'cancelled')),
    plan_version INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    completion_json TEXT,
    operator TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    published_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 工单步骤：每次改目标重排生成新 version，旧未做步骤置 superseded；
-- 进度只由当前 version 的第一个 pending 步骤向前推进。
CREATE TABLE IF NOT EXISTS changeover_steps (
    step_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL
        CHECK (kind IN ('remove_store', 'remove_out', 'lay_storage',
                        'lay_incoming', 'dispatch_out')),
    piece_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'done', 'superseded')),
    planned_json TEXT NOT NULL,
    confirm_id TEXT,
    result_json TEXT,
    operator TEXT,
    confirmed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (order_id, version, seq)
);
CREATE INDEX IF NOT EXISTS idx_co_steps_order ON changeover_steps(order_id, version, seq);
CREATE INDEX IF NOT EXISTS idx_co_steps_status ON changeover_steps(order_id, status);

-- 工单暂存台账：每个实片在一个工单内的固定平放格位，取走前保留原位置。
CREATE TABLE IF NOT EXISTS changeover_storage (
    order_id TEXT NOT NULL,
    piece_id TEXT NOT NULL,
    slot_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'occupied' CHECK (status IN ('occupied', 'released')),
    placed_step_id TEXT NOT NULL,
    released_step_id TEXT,
    placed_at TEXT NOT NULL DEFAULT (datetime('now')),
    released_at TEXT,
    PRIMARY KEY (order_id, piece_id)
);
CREATE INDEX IF NOT EXISTS idx_co_storage_order ON changeover_storage(order_id, status);

-- 换场运出台账：退场片直接运出与已暂存片不再留用的单独登记。
CREATE TABLE IF NOT EXISTS changeover_outbound (
    outbound_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    step_id TEXT NOT NULL UNIQUE,
    piece_id TEXT NOT NULL,
    reason TEXT,
    operator TEXT,
    occurred_at TEXT,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_co_outbound_order ON changeover_outbound(order_id);
"""


def open_db(path: str | Path, schema: str) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(schema)
    if schema is SCHEMA_MAKER:
        _migrate_maker_pieces(conn)
        _migrate_maker_return_cells(conn)
        _migrate_maker_return_stock(conn)
    conn.commit()
    return conn


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
