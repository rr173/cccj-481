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
    status TEXT NOT NULL DEFAULT 'registered' CHECK (status IN ('registered', 'bound', 'handed_over')),
    condition TEXT NOT NULL DEFAULT 'ok' CHECK (condition IN ('ok', 'defective')),
    bound_claim_id TEXT,
    bound_target TEXT,
    receipt_token TEXT,
    defect_reason TEXT,
    defect_at TEXT,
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
"""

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
    conn.commit()
    return conn


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
