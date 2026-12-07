"""Independent maker-station HTTP process with its own SQLite database."""

from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .db import SCHEMA_MAKER, open_db
from .geometry import validate_template
from .http_common import HttpError, http_request, serve
from .remanufacture import (
    RemakeError,
    canonical_request_hash,
    normalize_snapshot,
    self_provenance,
    snapshot_matches,
    validate_remake_job,
)


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


class MakerService:
    def __init__(self, db_path: str, studio_id: str, name: str, install_url: str | None = None):
        self.db_path = str(db_path)
        self.studio_id = studio_id
        self.name = name
        self.install_url = install_url.rstrip("/") if install_url else None
        self.lock = threading.RLock()
        self.conn = open_db(self.db_path, SCHEMA_MAKER)
        self._ensure_studio()

    def close(self) -> None:
        self.conn.close()

    def _ensure_studio(self) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO studio(id,name) VALUES(?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                (self.studio_id, self.name),
            )
            self.conn.commit()

    def handle(self, method: str, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        parsed = urlparse(path)
        route = parsed.path.rstrip("/") or "/"
        parts = [p for p in route.split("/") if p]

        if route == "/health" or route == "/api/health":
            return 200, {"ok": True, "role": "maker", "studio_id": self.studio_id,
                         "name": self.name, "db": self.db_path, "time": now_iso()}
        if route == "/api/studio":
            return 200, {"ok": True, "studio": {"id": self.studio_id, "name": self.name,
                                                "install_url": self.install_url}}
        if route == "/api/templates" and method == "GET":
            return 200, {"ok": True, "templates": self.list_templates()}
        if route == "/api/templates" and method == "POST":
            return 201, {"ok": True, "template": self.register_template(payload)}
        if route == "/api/catalog" and method == "GET":
            return 200, self.catalog()
        if route == "/api/pieces" and method == "GET":
            return 200, {"ok": True, "pieces": self.list_pieces()}
        if route == "/api/pieces" and method == "POST":
            return 201, {"ok": True, "piece": self.register_piece(payload)}
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "pieces" and method == "GET":
            return 200, {"ok": True, "piece": self.get_piece(parts[2])}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "pieces" and parts[3] == "defect" and method == "POST":
            return 200, {"ok": True, "piece": self.mark_defect(parts[2], payload)}
        if route == "/api/claims/bind" and method == "POST":
            return 200, {"ok": True, "claim_receipt": self.bind_claim(payload)}
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "claims" and method == "GET":
            return 200, {"ok": True, "claim": self.get_claim(parts[2])}
        if route == "/api/handoffs" and method == "GET":
            return 200, {"ok": True, "handoffs": self.list_handoffs()}
        if route == "/api/handoffs" and method == "POST":
            return 201, self.record_handoff(payload)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "handoffs" and parts[3] == "sync" and method == "POST":
            return self.sync_handoff(parts[2])
        if route == "/api/sync/flush" and method == "POST":
            return self.sync_all()
        if route == "/api/returns" and method == "GET":
            return 200, {"ok": True, "returns": self.list_returns()}
        if route == "/api/returns" and method == "POST":
            return 201, self.accept_return(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "returns" and method == "GET":
            return 200, {"ok": True, "return": self.get_return(parts[2])}
        if route == "/api/remakes" and method == "GET":
            return 200, {"ok": True, "jobs": self.list_remakes()}
        if route == "/api/remakes" and method == "POST":
            return 201, self.register_remake(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "remakes" and method == "GET":
            return 200, {"ok": True, "job": self.get_remake(parts[2])}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "pieces" and parts[3] == "provenance" and method == "GET":
            return 200, {"ok": True, "provenance": self.piece_provenance(parts[2])}
        return 404, {"ok": False, "error": f"unknown maker route: {method} {route}"}

    # ---- templates and pieces -------------------------------------------------
    def register_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        template = validate_template(payload)
        template["studio_id"] = self.studio_id
        stored = json.dumps(template, ensure_ascii=False, sort_keys=True)
        with self.lock:
            self.conn.execute(
                "INSERT INTO templates(id, studio_id, code, name, template_json) "
                "VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "code=excluded.code,name=excluded.name,template_json=excluded.template_json,updated_at=datetime('now')",
                (template["id"], self.studio_id, template["code"], template["name"], stored),
            )
            self.conn.commit()
        return template

    def list_templates(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT template_json FROM templates WHERE studio_id=? ORDER BY id", (self.studio_id,)
            ).fetchall()
        return [json.loads(r["template_json"]) for r in rows]

    def _template_map(self) -> dict[str, dict[str, Any]]:
        return {t["id"]: t for t in self.list_templates()}

    def register_piece(self, payload: dict[str, Any]) -> dict[str, Any]:
        piece_id = str(payload.get("piece_id") or f"{self.studio_id}-P-{uuid.uuid4().hex[:8]}")
        template_id = str(payload["template_id"])
        serial = str(payload.get("serial") or piece_id)
        with self.lock:
            template_row = self.conn.execute(
                "SELECT template_json FROM templates WHERE id=? AND studio_id=?",
                (template_id, self.studio_id),
            ).fetchone()
            if not template_row:
                raise HttpError(404, f"template {template_id} not registered at {self.studio_id}")
            try:
                self.conn.execute(
                    "INSERT INTO pieces(piece_id, studio_id, template_id, serial, condition) "
                    "VALUES(?,?,?,?,?)",
                    (piece_id, self.studio_id, template_id, serial,
                     str(payload.get("condition", "ok"))),
                )
                self.conn.commit()
            except sqlite3.IntegrityError as exc:
                self.conn.rollback()
                raise HttpError(409, f"piece or serial already exists: {piece_id}/{serial}") from exc
        return self.get_piece(piece_id)

    def get_piece(self, piece_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT * FROM pieces WHERE piece_id=? AND studio_id=?",
                                    (piece_id, self.studio_id)).fetchone()
        if not row:
            raise HttpError(404, f"piece {piece_id} not found at {self.studio_id}")
        piece = dict(row)
        template = self.conn.execute(
            "SELECT template_json FROM templates WHERE id=?", (piece["template_id"],)
        ).fetchone()
        piece["template"] = json.loads(template["template_json"]) if template else None
        return piece

    # Pieces in these states have physically left the claimable inventory
    # (handed back and consumed/scrapped in remanufacture, or returned pending
    # remanufacture).  They must never reappear as claimable catalogue pieces.
    NON_CATALOGUE_STATES = {"returned", "consumed", "scrapped"}

    def list_pieces(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        templates = self._template_map()
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM pieces WHERE studio_id=? ORDER BY piece_id", (self.studio_id,)
            ).fetchall()
        pieces = []
        for row in rows:
            piece = dict(row)
            if not include_inactive and piece["status"] in self.NON_CATALOGUE_STATES:
                continue
            piece["template"] = templates.get(piece["template_id"])
            pieces.append(piece)
        return pieces

    def catalog(self) -> dict[str, Any]:
        templates = self.list_templates()
        active_pieces = self.list_pieces()
        return {
            "ok": True,
            "studio": {"id": self.studio_id, "name": self.name, "base_url": None},
            "templates": templates,
            "pieces": active_pieces,
            "return_stock": self.list_returns(),
        }

    def mark_defect(self, piece_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        reason = str(payload.get("reason") or "发现毯片缺损")
        operator = str(payload.get("operator") or "工作室质检")
        with self.lock:
            cur = self.conn.execute(
                "UPDATE pieces SET condition='defective', defect_reason=?, defect_at=?, "
                "updated_at=datetime('now') WHERE piece_id=? AND studio_id=?",
                (reason, now_iso(), piece_id, self.studio_id),
            )
            if cur.rowcount == 0:
                self.conn.rollback()
                raise HttpError(404, f"piece {piece_id} not found")
            self.conn.commit()
        piece = self.get_piece(piece_id)
        piece["defect_operator"] = operator
        return piece

    # ---- claim binding and offline handoff ----------------------------------
    def bind_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        claim_id = str(payload["claim_id"])
        target = str(payload["target"])
        piece_ids = [str(x) for x in payload.get("piece_ids", [])]
        if not piece_ids:
            raise ValueError("piece_ids must not be empty")
        token = str(payload.get("receipt_token") or secrets.token_hex(12))
        receipt_id = str(payload.get("claim_receipt_id") or f"CLAIM-RC-{self.studio_id}-{claim_id}")

        with self.lock:
            placeholders = ",".join("?" for _ in piece_ids)
            rows = self.conn.execute(
                f"SELECT * FROM pieces WHERE studio_id=? AND piece_id IN ({placeholders})",
                [self.studio_id, *piece_ids],
            ).fetchall()
            found = {r["piece_id"]: r for r in rows}
            missing = [pid for pid in piece_ids if pid not in found]
            if missing:
                raise HttpError(404, f"pieces not found at maker {self.studio_id}: {missing}")

            existing_claim = self.conn.execute(
                "SELECT * FROM claims WHERE studio_id=? AND claim_id=?",
                (self.studio_id, claim_id),
            ).fetchone()
            existing_pieces = json.loads(existing_claim["piece_ids_json"]) if existing_claim else []
            merged_pieces = list(dict.fromkeys([*existing_pieces, *piece_ids]))
            if existing_claim and existing_claim["target"] != target:
                raise HttpError(409, f"claim {claim_id} already bound to target {existing_claim['target']}")
            if existing_claim and existing_claim["receipt_token"]:
                token = existing_claim["receipt_token"]

            for pid in piece_ids:
                piece = found[pid]
                if piece["status"] in self.NON_CATALOGUE_STATES:
                    raise HttpError(
                        409,
                        f"piece {pid} is {piece['status']}; returned/consumed material cannot be "
                        "claimed again under any plan",
                        {"piece_id": pid, "status": piece["status"]},
                    )
                if piece["bound_claim_id"] and piece["bound_claim_id"] != claim_id:
                    raise HttpError(
                        409,
                        f"piece {pid} is already bound to claim {piece['bound_claim_id']} "
                        f"for target {piece['bound_target']}; one physical piece cannot serve two targets",
                        {"piece_id": pid, "current_claim_id": piece["bound_claim_id"],
                         "current_target": piece["bound_target"]},
                    )
                if piece["status"] == "handed_over" and piece["bound_claim_id"] != claim_id:
                    raise HttpError(409, f"piece {pid} has already been handed over under another claim")

            self.conn.execute(
                "INSERT INTO claims(claim_id, studio_id, target, receipt_token, piece_ids_json, status) "
                "VALUES(?,?,?,?,?, 'bound') ON CONFLICT(studio_id, claim_id) DO UPDATE SET "
                "target=excluded.target, receipt_token=excluded.receipt_token, "
                "piece_ids_json=excluded.piece_ids_json, updated_at=datetime('now')",
                (claim_id, self.studio_id, target, token, json.dumps(merged_pieces, ensure_ascii=False)),
            )
            for pid in piece_ids:
                self.conn.execute(
                    "UPDATE pieces SET status='bound', bound_claim_id=?, bound_target=?, "
                    "receipt_token=?, updated_at=datetime('now') WHERE piece_id=? AND studio_id=?",
                    (claim_id, target, token, pid, self.studio_id),
                )
            self.conn.commit()

        return {
            "receipt_id": receipt_id,
            "claim_id": claim_id,
            "maker_id": self.studio_id,
            "maker_name": self.name,
            "target": target,
            "piece_ids": merged_pieces,
            "receipt_token": token,
            "issued_at": now_iso(),
            "schema": "paper-carpet-claim-receipt/v1",
        }

    def get_claim(self, claim_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM claims WHERE studio_id=? AND claim_id=?", (self.studio_id, claim_id)
            ).fetchone()
        if not row:
            raise HttpError(404, f"claim {claim_id} not found at {self.studio_id}")
        result = dict(row)
        result["piece_ids"] = json.loads(result.pop("piece_ids_json"))
        return result

    def record_handoff(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Accept either a bare receipt or {"receipt": {...}} / {"claim_receipt": {...}}.
        receipt_input = payload.get("receipt") or payload.get("claim_receipt") or payload
        claim_id = str(receipt_input.get("claim_id") or payload.get("claim_id") or "")
        target = str(receipt_input.get("target") or payload.get("target") or "")
        token = str(receipt_input.get("receipt_token") or payload.get("receipt_token") or "")
        piece_ids = [str(x) for x in (receipt_input.get("piece_ids") or payload.get("piece_ids") or [])]
        if not claim_id or not target or not piece_ids:
            raise ValueError("handoff requires claim_id, target and piece_ids")

        handoff_id = str(payload.get("handoff_id") or receipt_input.get("handoff_id")
                         or f"H-{uuid.uuid4().hex[:12]}")
        receipt_id = str(payload.get("receipt_id") or receipt_input.get("receipt_id")
                          or f"HR-{uuid.uuid4().hex[:12]}")

        with self.lock:
            existing = self.conn.execute(
                "SELECT payload_json, handoff_id, receipt_id FROM handoffs WHERE receipt_id=? OR handoff_id=?",
                (receipt_id, handoff_id),
            ).fetchone()
            if existing:
                stored = json.loads(existing["payload_json"])
                stored["idempotent"] = True
                stored["recorded"] = True
                return {"ok": True, "idempotent": True, "handoff_receipt": stored}

            claim = self.conn.execute(
                "SELECT * FROM claims WHERE studio_id=? AND claim_id=?", (self.studio_id, claim_id)
            ).fetchone()
            if not claim:
                # A paper receipt may arrive at a disconnected console before the
                # claim row was synced.  The receipt itself is the binding proof;
                # record it locally but never overwrite a different active claim.
                claim_piece_set = set(piece_ids)
                rows = self.conn.execute(
                    f"SELECT * FROM pieces WHERE studio_id=? AND piece_id IN "
                    f"({','.join('?' for _ in piece_ids)})",
                    [self.studio_id, *piece_ids],
                ).fetchall()
                if len(rows) != len(piece_ids):
                    raise HttpError(404, "one or more handoff pieces are not registered")
                for row in rows:
                    if row["bound_claim_id"] and row["bound_claim_id"] != claim_id:
                        raise HttpError(409, "piece already belongs to another claim target")
                self.conn.execute(
                    "INSERT INTO claims(claim_id, studio_id, target, receipt_token, piece_ids_json, status) "
                    "VALUES(?,?,?,?,?, 'handed')",
                    (claim_id, self.studio_id, target, token or uuid.uuid4().hex,
                     json.dumps(piece_ids, ensure_ascii=False)),
                )
            else:
                if token and claim["receipt_token"] and token != claim["receipt_token"]:
                    raise HttpError(403, "领用回执 token 与本站登记的领取单不一致")
                claim_pieces = set(json.loads(claim["piece_ids_json"]))
                unknown = [pid for pid in piece_ids if pid not in claim_pieces]
                if unknown:
                    raise HttpError(409, f"handoff pieces not on claim {claim_id}: {unknown}")
                rows = self.conn.execute(
                    f"SELECT * FROM pieces WHERE studio_id=? AND piece_id IN "
                    f"({','.join('?' for _ in piece_ids)})",
                    [self.studio_id, *piece_ids],
                ).fetchall()
                for row in rows:
                    if row["bound_claim_id"] != claim_id:
                        raise HttpError(409, f"piece {row['piece_id']} is not bound to claim {claim_id}")

            occurred_at = str(payload.get("occurred_at") or receipt_input.get("occurred_at") or now_iso())
            recorded_at = now_iso()
            handoff_receipt = {
                "schema": "paper-carpet-handoff-receipt/v1",
                "handoff_id": handoff_id,
                "receipt_id": receipt_id,
                "claim_id": claim_id,
                "maker_id": self.studio_id,
                "maker_name": self.name,
                "target": target,
                "piece_ids": piece_ids,
                "receipt_token": token or (claim["receipt_token"] if claim else ""),
                "occurred_at": occurred_at,
                "recorded_at": recorded_at,
                "source": str(payload.get("source") or receipt_input.get("source") or "maker_console"),
            }
            self.conn.execute(
                "INSERT INTO handoffs(handoff_id, receipt_id, claim_id, target, maker_id, "
                "piece_ids_json, receipt_token, event_id, occurred_at, recorded_at, source, payload_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (handoff_id, receipt_id, claim_id, target, self.studio_id,
                 json.dumps(piece_ids, ensure_ascii=False), handoff_receipt["receipt_token"],
                 str(payload.get("event_id") or handoff_id), occurred_at, recorded_at,
                 handoff_receipt["source"], json.dumps(handoff_receipt, ensure_ascii=False)),
            )
            for pid in piece_ids:
                self.conn.execute(
                    "UPDATE pieces SET status='handed_over', updated_at=datetime('now') "
                    "WHERE piece_id=? AND studio_id=?",
                    (pid, self.studio_id),
                )
            self.conn.execute(
                "UPDATE claims SET status='handed', updated_at=datetime('now') "
                "WHERE studio_id=? AND claim_id=?", (self.studio_id, claim_id)
            )
            self.conn.commit()
            handoff_receipt["idempotent"] = False
            return {"ok": True, "idempotent": False, "handoff_receipt": handoff_receipt}

    def list_handoffs(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT payload_json, sync_status, synced_at, last_sync_error FROM handoffs "
                "WHERE maker_id=? ORDER BY recorded_at", (self.studio_id,)
            ).fetchall()
        result = []
        for row in rows:
            item = json.loads(row["payload_json"])
            item["sync_status"] = row["sync_status"]
            item["synced_at"] = row["synced_at"]
            item["last_sync_error"] = row["last_sync_error"]
            result.append(item)
        return result

    def _post_receipt_to_install(self, receipt: dict[str, Any]) -> None:
        if not self.install_url:
            raise HttpError(400, "maker was started without --install-url; cannot resend receipt")
        status, body = http_request(
            "POST", f"{self.install_url}/api/receipts/ingest", receipt, timeout=8
        )
        if status != 200 or not isinstance(body, dict) or not body.get("ok"):
            raise HttpError(status, f"install rejected receipt: {body}", body)

    def sync_handoff(self, handoff_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if not row:
                raise HttpError(404, f"handoff {handoff_id} not found")
            receipt = json.loads(row["payload_json"])
            try:
                self._post_receipt_to_install(receipt)
            except HttpError as exc:
                self.conn.execute(
                    "UPDATE handoffs SET sync_status='pending', last_sync_error=? WHERE handoff_id=?",
                    (str(exc), handoff_id),
                )
                self.conn.commit()
                return 502, {"ok": False, "synced": False, "handoff_id": handoff_id,
                             "error": str(exc), "receipt": receipt}
            self.conn.execute(
                "UPDATE handoffs SET sync_status='sent', synced_at=datetime('now'), last_sync_error=NULL "
                "WHERE handoff_id=?", (handoff_id,)
            )
            self.conn.commit()
        return 200, {"ok": True, "synced": True, "handoff_id": handoff_id, "receipt_id": row["receipt_id"]}

    def sync_all(self) -> dict[str, Any]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT handoff_id FROM handoffs WHERE sync_status != 'sent' ORDER BY recorded_at"
            ).fetchall()
            ids = [r["handoff_id"] for r in rows]
        sent, failed = [], []
        for hid in ids:
            status, body = self.sync_handoff(hid)
            if status == 200 and body.get("synced"):
                sent.append(hid)
            else:
                failed.append({"handoff_id": hid, "error": body.get("error")})
        return 200 if not failed else 502, {"ok": not failed, "sent": sent, "failed": failed,
                                            "pending_count": len(failed)}

    # ---- physical piece return-to-stock --------------------------------------
    def accept_return(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Accept one actually-removed physical piece handed back by the install table."""
        return_id = str(payload.get("return_id") or "")
        removal_event_id = str(payload.get("removal_event_id") or "")
        piece_id = str(payload.get("piece_id") or "")
        maker_id = str(payload.get("maker_id") or self.studio_id)
        if not return_id or not removal_event_id or not piece_id:
            raise ValueError("return handoff requires return_id, removal_event_id and piece_id")
        if maker_id != self.studio_id:
            raise HttpError(
                409, f"piece {piece_id} belongs to maker {maker_id}, not {self.studio_id}",
                {"expected_maker": self.studio_id, "actual_maker": maker_id},
            )
        snapshot = normalize_snapshot(payload.get("physical_snapshot") or {})
        if not snapshot["cells"] or not snapshot["edge_colors"]:
            raise ValueError("physical_snapshot requires cells and edge_colors")
        occurred_at = str(payload.get("occurred_at") or now_iso())

        with self.lock:
            # Idempotency: same removal only ever enters stock once.
            existing = self.conn.execute(
                "SELECT * FROM return_stock WHERE removal_event_id=? OR return_id=?",
                (removal_event_id, return_id),
            ).fetchone()
            if existing:
                if existing["removal_event_id"] != removal_event_id or existing["piece_id"] != piece_id:
                    raise HttpError(
                        409,
                        f"return_id {return_id} already identifies a different handoff",
                        {"existing_removal": existing["removal_event_id"],
                         "existing_piece": existing["piece_id"]},
                    )
                receipt = json.loads(existing["return_receipt_json"])
                receipt["idempotent"] = True
                return {"ok": True, "idempotent": True, "return_receipt": receipt}

            piece_row = self.conn.execute(
                "SELECT * FROM pieces WHERE piece_id=? AND studio_id=?",
                (piece_id, self.studio_id),
            ).fetchone()
            if not piece_row:
                raise HttpError(404, f"piece {piece_id} is not registered at maker {self.studio_id}")

            # The physical snapshot must match the piece this station really has.
            origin_kind = piece_row["piece_kind"] if "piece_kind" in piece_row.keys() else "original"
            if origin_kind == "remade" and piece_row["physical_snapshot_json"]:
                reference = normalize_snapshot(json.loads(piece_row["physical_snapshot_json"]))
            else:
                template_row = self.conn.execute(
                    "SELECT template_json FROM templates WHERE id=?", (piece_row["template_id"],)
                ).fetchone()
                if not template_row:
                    raise HttpError(409, f"template {piece_row['template_id']} missing; cannot verify piece")
                tpl = json.loads(template_row["template_json"])
                reference = normalize_snapshot({
                    "cells": tpl["shape"],
                    "edge_colors": tpl["edge_colors"],
                    "allowed_transforms": tpl["allowed_transforms"],
                })
            if not snapshot_matches(snapshot, reference):
                raise HttpError(
                    409,
                    f"returned physical snapshot of {piece_id} does not match the shape/edge colours "
                    "this station recorded before it left; handoff rejected",
                    {"piece_id": piece_id, "code": "physical_snapshot_mismatch"},
                )

            # A remade piece keeps the orientations it left with; an original piece
            # may be re-laid after remanufacture only via right-angle rotations.
            if origin_kind == "remade":
                snapshot["allowed_transforms"] = reference["allowed_transforms"]
            else:
                snapshot["allowed_transforms"] = ["identity", "rotate90", "rotate180", "rotate270"]

            record = {
                "return_id": return_id,
                "removal_event_id": removal_event_id,
                "studio_id": self.studio_id,
                "piece_id": piece_id,
                "maker_id": self.studio_id,
                "origin_kind": origin_kind,
            }
            if origin_kind == "remade":
                # A remade piece keeps the full source chain it left with; the
                # return only appends a new step, it never resets the origin.
                provenance = self._remade_return_provenance(
                    record, snapshot, removal_event_id)
            else:
                provenance = self_provenance({
                    **record,
                    "physical_snapshot_json": json.dumps(snapshot, ensure_ascii=False),
                })
            receipt = {
                "schema": "paper-carpet-return-receipt/v1",
                "return_id": return_id,
                "removal_event_id": removal_event_id,
                "maker_id": self.studio_id,
                "maker_name": self.name,
                "piece_id": piece_id,
                "origin_kind": origin_kind,
                "physical_snapshot": snapshot,
                "cell_count": len(snapshot["cells"]),
                "occurred_at": occurred_at,
                "received_at": now_iso(),
                "idempotent": False,
            }
            self.conn.execute(
                "INSERT INTO return_stock(return_id, removal_event_id, studio_id, piece_id, maker_id, "
                "origin_kind, physical_snapshot_json, provenance_json, return_receipt_json, status, occurred_at) "
                "VALUES(?,?,?,?,?,?,?,?,?, 'in_stock', ?)",
                (return_id, removal_event_id, self.studio_id, piece_id, self.studio_id, origin_kind,
                 json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                 json.dumps(provenance, ensure_ascii=False, sort_keys=True),
                 json.dumps(receipt, ensure_ascii=False, sort_keys=True), occurred_at),
            )
            for cell in snapshot["cells"]:
                self.conn.execute(
                    "INSERT INTO return_cells(return_id, cell_x, cell_y, state) VALUES(?,?,?, 'available')",
                    (return_id, cell[0], cell[1]),
                )
            self.conn.execute(
                "UPDATE pieces SET status='returned', updated_at=datetime('now') "
                "WHERE piece_id=? AND studio_id=?",
                (piece_id, self.studio_id),
            )
            self.conn.commit()
        return {"ok": True, "idempotent": False, "return_receipt": receipt}

    def _remade_return_provenance(self, record: dict[str, Any], snapshot: dict[str, Any],
                                  removal_event_id: str) -> dict[str, Any]:
        """Extend a remade piece's existing chain instead of resetting its origin."""
        prior_rows = self.conn.execute(
            "SELECT * FROM piece_provenance WHERE piece_id=? "
            "ORDER BY output_cell_y, output_cell_x", (record["piece_id"],)
        ).fetchall()
        prior_by_cell = {(r["output_cell_x"], r["output_cell_y"]): r for r in prior_rows}
        cells: dict[str, Any] = {}
        for cell in snapshot["cells"]:
            key = (cell[0], cell[1])
            prior = prior_by_cell.get(key)
            if prior is None:
                # Defensive fallback: treat this piece itself as the origin.
                base_chain = [{
                    "step": "initial_return",
                    "return_id": record["return_id"],
                    "piece_id": record["piece_id"],
                    "cell": list(cell),
                    "removal_event_id": removal_event_id,
                }]
                cells[str(list(cell))] = {
                    "origin_return_id": record["return_id"],
                    "origin_piece_id": record["piece_id"],
                    "origin_cell": list(cell),
                    "chain": base_chain,
                }
                continue
            chain = json.loads(prior["chain_json"])
            chain.append({
                "step": "remade_return",
                "return_id": record["return_id"],
                "piece_id": record["piece_id"],
                "cell": list(cell),
                "removal_event_id": removal_event_id,
            })
            cells[str(list(cell))] = {
                "origin_return_id": prior["origin_return_id"],
                "origin_piece_id": prior["origin_piece_id"],
                "origin_cell": [prior["origin_cell_x"], prior["origin_cell_y"]],
                "chain": chain,
            }
        return {"return_id": record["return_id"], "piece_id": record["piece_id"],
                "cells": cells}

    def _get_return_row(self, return_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM return_stock WHERE return_id=? AND studio_id=?",
            (return_id, self.studio_id),
        ).fetchone()

    def get_return(self, return_id: str) -> dict[str, Any]:
        with self.lock:
            row = self._get_return_row(return_id)
            if not row:
                raise HttpError(404, f"return stock {return_id} not found")
            cell_rows = self.conn.execute(
                "SELECT cell_x, cell_y, state, remake_job_id FROM return_cells WHERE return_id=?",
                (return_id,),
            ).fetchall()
        result = dict(row)
        result["physical_snapshot"] = json.loads(result.pop("physical_snapshot_json"))
        result["provenance"] = json.loads(result.pop("provenance_json"))
        result["cells"] = [
            {"cell": [r["cell_x"], r["cell_y"]], "state": r["state"],
             "remake_job_id": r["remake_job_id"]}
            for r in cell_rows
        ]
        result["available_cells"] = [[r["cell_x"], r["cell_y"]] for r in cell_rows
                                     if r["state"] == "available"]
        return result

    def list_returns(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT return_id, removal_event_id, piece_id, origin_kind, status, occurred_at "
                "FROM return_stock WHERE studio_id=? ORDER BY received_at", (self.studio_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- remanufacture registration ------------------------------------------
    def _remake_get_return(self, return_id: str) -> dict[str, Any]:
        row = self._get_return_row(return_id)
        if row is None:
            raise KeyError(return_id)
        cell_rows = self.conn.execute(
            "SELECT cell_x, cell_y, state FROM return_cells WHERE return_id=?", (return_id,)
        ).fetchall()
        record = dict(row)
        record["available_cells"] = [[r["cell_x"], r["cell_y"]] for r in cell_rows
                                     if r["state"] == "available"]
        record["cell_states"] = {f"{r['cell_x']},{r['cell_y']}": r["state"] for r in cell_rows}
        return record

    def _remake_get_piece(self, piece_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM pieces WHERE piece_id=? AND studio_id=?", (piece_id, self.studio_id)
        ).fetchone()
        if row is None:
            raise KeyError(piece_id)
        return dict(row)

    def register_remake(self, payload: dict[str, Any]) -> dict[str, Any]:
        job_id = str(payload.get("job_id") or "")
        if not job_id:
            raise ValueError("remake requires job_id")
        request_hash = canonical_request_hash(payload)
        with self.lock:
            existing = self.conn.execute(
                "SELECT * FROM remake_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise HttpError(
                        409,
                        f"remake job {job_id} was already registered with different content; "
                        "same id cannot change content",
                        {"job_id": job_id, "code": "idempotency_conflict"},
                    )
                result = json.loads(existing["result_json"])
                result["idempotent"] = True
                return {"ok": True, "idempotent": True, "job": result}

            try:
                plan = validate_remake_job(
                    payload,
                    get_return=self._remake_get_return,
                    get_piece=self._remake_get_piece,
                )
                self._persist_remake(job_id, payload, plan)
            except RemakeError as exc:
                self.conn.rollback()
                raise HttpError(exc.status, str(exc), {"code": exc.code, "detail": exc.detail}) from exc
            except Exception:
                self.conn.rollback()
                raise
            result = self.get_remake(job_id)
            result["idempotent"] = False
        return {"ok": True, "idempotent": False, "job": result}

    def _persist_remake(self, job_id: str, payload: dict[str, Any], plan: dict[str, Any]) -> None:
        occurred_at = str(payload.get("occurred_at") or now_iso())
        # Provenance chains for whole remade-piece inputs come from piece_provenance.
        whole_chains: dict[str, dict[tuple[int, int], dict[str, Any]]] = {}
        for piece_id in plan["whole_input_pieces"]:
            rows = self.conn.execute(
                "SELECT * FROM piece_provenance WHERE piece_id=?", (piece_id,)
            ).fetchall()
            whole_chains[piece_id] = {
                (r["output_cell_x"], r["output_cell_y"]): {
                    "origin_return_id": r["origin_return_id"],
                    "origin_piece_id": r["origin_piece_id"],
                    "origin_cell": [r["origin_cell_x"], r["origin_cell_y"]],
                    "chain": json.loads(r["chain_json"]),
                }
                for r in rows
            }

        output_ids: list[str] = []
        for output in plan["outputs"]:
            piece_id = output["piece_id"]
            template = output["template"]
            stored_template = dict(template)
            stored_template["studio_id"] = self.studio_id
            stored_template["origin"] = "remake"
            # Conflict if the new id already exists (must be newly numbered pieces).
            clash = self.conn.execute(
                "SELECT 1 FROM pieces WHERE piece_id=? AND studio_id=?", (piece_id, self.studio_id)
            ).fetchone()
            if clash:
                raise RemakeError(f"output piece_id {piece_id} already exists",
                                  status=409, code="piece_id_exists")
            tpl_clash = self.conn.execute(
                "SELECT 1 FROM templates WHERE id=? AND studio_id=?",
                (template["id"], self.studio_id),
            ).fetchone()
            if tpl_clash:
                raise RemakeError(f"remade template id {template['id']} already exists",
                                  status=409, code="template_id_exists")
            snapshot = normalize_snapshot({
                "cells": output["cells"],
                "edge_colors": output["edge_colors"],
                "allowed_transforms": output["allowed_transforms"],
            })
            self.conn.execute(
                "INSERT INTO templates(id, studio_id, code, name, template_json) VALUES(?,?,?,?,?)",
                (template["id"], self.studio_id, template["code"], template["name"],
                 json.dumps(stored_template, ensure_ascii=False, sort_keys=True)),
            )
            self.conn.execute(
                "INSERT INTO pieces(piece_id, studio_id, template_id, serial, status, condition, "
                "piece_kind, physical_snapshot_json) VALUES(?,?,?,?, 'remade', 'ok', 'remade', ?)",
                (piece_id, self.studio_id, template["id"], piece_id,
                 json.dumps(snapshot, ensure_ascii=False, sort_keys=True)),
            )
            output_ids.append(piece_id)

            # Provenance rows for THIS output only, built from its consumption
            # ledger.  Iterating all plan outputs here would duplicate rows when a
            # single job produces several new pieces.
            for cons in output["consumptions"]:
                out_cell = cons["output_cell"]
                if cons["kind"] == "whole_piece_cell":
                    source_piece = cons["whole_source_piece_id"]
                    origin = whole_chains[source_piece][tuple(cons["cell"])]
                    chain = [*origin["chain"], {
                        "job_id": job_id,
                        "from_piece_id": source_piece,
                        "from_cell": cons["cell"],
                        "output_piece_id": piece_id,
                        "output_cell": out_cell,
                        "kind": "whole_piece_remanufacture",
                    }]
                    origin_return_id = origin["origin_return_id"]
                    origin_piece_id = origin["origin_piece_id"]
                    origin_cell = origin["origin_cell"]
                else:
                    origin_provenance = json.loads(
                        self._get_return_row(cons["return_id"])["provenance_json"]
                    )["cells"][str(list(cons["cell"]))]
                    chain = [*origin_provenance["chain"], {
                        "job_id": job_id,
                        "from_return_id": cons["return_id"],
                        "from_piece_id": cons["input_piece_id"],
                        "from_cell": cons["cell"],
                        "transform": cons["transform"],
                        "output_piece_id": piece_id,
                        "output_cell": out_cell,
                    }]
                    origin_return_id = cons["origin_return_id"]
                    origin_piece_id = cons["origin_piece_id"]
                    origin_cell = cons["origin_cell"]
                self.conn.execute(
                    "INSERT INTO piece_provenance(piece_id, output_cell_x, output_cell_y, "
                    "origin_return_id, origin_piece_id, origin_cell_x, origin_cell_y, "
                    "remake_job_id, chain_json) VALUES(?,?,?,?,?,?,?,?,?)",
                    (piece_id, out_cell[0], out_cell[1], origin_return_id, origin_piece_id,
                     origin_cell[0], origin_cell[1], job_id,
                     json.dumps(chain, ensure_ascii=False, sort_keys=True)),
                )

        # Consumption / scrap ledger and return cell state transitions.
        for cons in plan["consumptions"]:
            if cons["kind"] == "return_cell":
                self._consume_return_cell(cons, job_id)
                self.conn.execute(
                    "INSERT INTO remake_consumptions(job_id, return_id, input_piece_id, cell_x, cell_y, "
                    "disposition, output_piece_id, output_cell_x, output_cell_y, origin_return_id, "
                    "origin_piece_id, origin_cell_x, origin_cell_y) "
                    "VALUES(?,?,?,?,?, 'consumed',?,?,?,?,?,?,?)",
                    (job_id, cons["return_id"], cons["input_piece_id"], cons["cell"][0], cons["cell"][1],
                     cons["output_piece_id"], cons["output_cell"][0], cons["output_cell"][1],
                     cons["origin_return_id"], cons["origin_piece_id"],
                     cons["origin_cell"][0], cons["origin_cell"][1]),
                )
            else:
                origin = whole_chains[cons["whole_source_piece_id"]][tuple(cons["cell"])]
                self.conn.execute(
                    "INSERT INTO remake_consumptions(job_id, return_id, input_piece_id, cell_x, cell_y, "
                    "disposition, output_piece_id, output_cell_x, output_cell_y, origin_return_id, "
                    "origin_piece_id, origin_cell_x, origin_cell_y) "
                    "VALUES(?,?,?,?,?, 'consumed',?,?,?,?,?,?,?)",
                    (job_id, None, cons["input_piece_id"], cons["cell"][0], cons["cell"][1],
                     cons["output_piece_id"], cons["output_cell"][0], cons["output_cell"][1],
                     origin["origin_return_id"], origin["origin_piece_id"],
                     origin["origin_cell"][0], origin["origin_cell"][1]),
                )
        for return_id, cells in plan["scrap_cells"].items():
            record = self._remake_get_return(return_id)
            provenance_cells = json.loads(
                self._get_return_row(return_id)["provenance_json"]
            )["cells"]
            for cell in cells:
                self._scrap_return_cell(return_id, cell, job_id)
                origin = provenance_cells[str(list(cell))]
                self.conn.execute(
                    "INSERT INTO remake_consumptions(job_id, return_id, input_piece_id, cell_x, cell_y, "
                    "disposition, origin_return_id, origin_piece_id, origin_cell_x, origin_cell_y) "
                    "VALUES(?,?,?,?, 'scrapped',?,?,?,?)",
                    (job_id, return_id, record["piece_id"], cell[0], cell[1],
                     origin["origin_return_id"], origin["origin_piece_id"],
                     origin["origin_cell"][0], origin["origin_cell"][1]),
                )

        # Scrapped cells of whole remade-piece inputs keep their origin chain.
        for piece_id, cells in plan.get("whole_scrap_cells", {}).items():
            for cell in cells:
                origin = whole_chains[piece_id][tuple(cell)]
                self.conn.execute(
                    "INSERT INTO remake_consumptions(job_id, return_id, input_piece_id, cell_x, cell_y, "
                    "disposition, origin_return_id, origin_piece_id, origin_cell_x, origin_cell_y) "
                    "VALUES(?,?,?,?, 'scrapped',?,?,?,?)",
                    (job_id, None, piece_id, cell[0], cell[1],
                     origin["origin_return_id"], origin["origin_piece_id"],
                     origin["origin_cell"][0], origin["origin_cell"][1]),
                )

        # Whole input pieces have left the inventory (consumed or fully scrapped).
        for piece_id in plan["whole_input_pieces"]:
            scrapped_all = (
                set(map(tuple, plan.get("whole_scrap_cells", {}).get(piece_id, [])))
                == {tuple(c) for c in
                    json.loads(self._remake_get_piece(piece_id)["physical_snapshot_json"])["cells"]}
            )
            new_status = "scrapped" if scrapped_all else "consumed"
            self.conn.execute(
                "UPDATE pieces SET status=?, updated_at=datetime('now') "
                "WHERE piece_id=? AND studio_id=?",
                (new_status, piece_id, self.studio_id),
            )

        # Recompute return_stock roll-up state.
        for return_id in {**{rid: 1 for rid in plan["planned_cells"]},
                          **{rid: 1 for rid in plan["scrap_cells"]}}:
            self._roll_up_return_status(return_id)

        result = {
            "job_id": job_id,
            "studio_id": self.studio_id,
            "direct_recycle": bool(plan["direct_recycle"]),
            "whole_input_pieces": plan["whole_input_pieces"],
            "whole_scrap_cells": plan.get("whole_scrap_cells", {}),
            "output_piece_ids": output_ids,
            "outputs": [{
                "piece_id": o["piece_id"],
                "template_id": o["template_id"],
                "cells": o["cells"],
                "edge_colors": o["edge_colors"],
                "allowed_transforms": o["allowed_transforms"],
                "boundary_origin": o["boundary_origin"],
                "splices": o["splices"],
            } for o in plan["outputs"]],
            "scrap_cells": plan["scrap_cells"],
            "request_hash": plan["request_hash"],
            "occurred_at": occurred_at,
        }
        self.conn.execute(
            "INSERT INTO remake_jobs(job_id, studio_id, request_hash, request_json, result_json, "
            "output_piece_ids_json, direct_recycle, occurred_at) VALUES(?,?,?,?,?,?,?,?)",
            (job_id, self.studio_id, plan["request_hash"],
             json.dumps(payload, ensure_ascii=False, sort_keys=True),
             json.dumps(result, ensure_ascii=False, sort_keys=True),
             json.dumps(output_ids, ensure_ascii=False), 1 if plan["direct_recycle"] else 0,
             occurred_at),
        )
        self.conn.commit()

    def _consume_return_cell(self, cons: dict[str, Any], job_id: str) -> None:
        cur = self.conn.execute(
            "UPDATE return_cells SET state='consumed', remake_job_id=?, updated_at=datetime('now') "
            "WHERE return_id=? AND cell_x=? AND cell_y=? AND state='available'",
            (job_id, cons["return_id"], cons["cell"][0], cons["cell"][1]),
        )
        if cur.rowcount != 1:
            raise RemakeError(
                f"cell {cons['cell']} of return {cons['return_id']} cannot be consumed twice",
                status=409, code="cell_double_use")

    def _scrap_return_cell(self, return_id: str, cell: tuple[int, int], job_id: str) -> None:
        cur = self.conn.execute(
            "UPDATE return_cells SET state='scrapped', remake_job_id=?, updated_at=datetime('now') "
            "WHERE return_id=? AND cell_x=? AND cell_y=? AND state='available'",
            (job_id, return_id, cell[0], cell[1]),
        )
        if cur.rowcount != 1:
            raise RemakeError(f"cell {list(cell)} of {return_id} cannot be scrapped twice",
                              status=409, code="cell_double_use")

    def _roll_up_return_status(self, return_id: str) -> None:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM return_cells WHERE return_id=? GROUP BY state",
            (return_id,),
        ).fetchall()
        counts = {r["state"]: r["n"] for r in rows}
        if counts.get("available", 0) == 0:
            status = "scrapped" if counts.get("consumed", 0) == 0 else "consumed"
        elif counts.get("consumed", 0) or counts.get("scrapped", 0):
            status = "partial"
        else:
            status = "in_stock"
        self.conn.execute(
            "UPDATE return_stock SET status=? WHERE return_id=?", (status, return_id)
        )

    def get_remake(self, job_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM remake_jobs WHERE job_id=? AND studio_id=?", (job_id, self.studio_id)
        ).fetchone()
        if not row:
            raise HttpError(404, f"remake job {job_id} not found")
        result = json.loads(row["result_json"])
        result["recorded_at"] = row["recorded_at"]
        return result

    def list_remakes(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT job_id, result_json, recorded_at FROM remake_jobs WHERE studio_id=? "
            "ORDER BY recorded_at, job_id",
            (self.studio_id,),
        ).fetchall()
        return [dict(job_id=r["job_id"], recorded_at=r["recorded_at"],
                     **{k: v for k, v in json.loads(r["result_json"]).items()
                        if k in {"output_piece_ids", "direct_recycle", "occurred_at"}})
                for r in rows]

    def piece_provenance(self, piece_id: str) -> dict[str, Any]:
        piece = self.get_piece(piece_id)
        rows = self.conn.execute(
            "SELECT * FROM piece_provenance WHERE piece_id=? ORDER BY output_cell_y, output_cell_x",
            (piece_id,),
        ).fetchall()
        if not rows:
            raise HttpError(404, f"no provenance recorded for piece {piece_id}")
        cells = []
        for r in rows:
            cells.append({
                "output_cell": [r["output_cell_x"], r["output_cell_y"]],
                "origin_return_id": r["origin_return_id"],
                "origin_piece_id": r["origin_piece_id"],
                "origin_cell": [r["origin_cell_x"], r["origin_cell_y"]],
                "remake_job_id": r["remake_job_id"],
                "chain": json.loads(r["chain_json"]),
            })
        return {
            "piece_id": piece_id,
            "piece_kind": piece.get("piece_kind", "original"),
            "cells": cells,
        }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Paper carpet maker station")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--studio-id", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--install-url", default=None)
    args = parser.parse_args(argv)

    service = MakerService(args.db, args.studio_id, args.name, args.install_url)
    server = serve(lambda: service, args.host, args.port)
    print(f"maker station {args.studio_id} ({args.name}) on http://{args.host}:{args.port} "
          f"db={Path(args.db).resolve()} install={args.install_url or 'unconfigured'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
