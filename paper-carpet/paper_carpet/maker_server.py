"""Independent maker-station HTTP process with its own SQLite database."""

from __future__ import annotations

import argparse
import hashlib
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
from .recall import (
    KIND_PIECE,
    KIND_RETURN_CELL,
    KIND_SCRAP,
    STATUS_ISOLATED,
    STATUS_MOVED,
    STATUS_PENDING,
    STATUS_SCRAPPED,
    RecallTraceError,
    trace_problem_cells,
)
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
        # ---- recall cases (追缴办理) ----
        if route == "/api/recalls" and method == "GET":
            return 200, {"ok": True, "cases": self.list_recall_cases()}
        if route == "/api/recalls" and method == "POST":
            return 201, self.open_recall_case(payload)
        if route == "/api/recalls/isolation-ingest" and method == "POST":
            return 200, self.ingest_install_isolation(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "recalls" and method == "GET":
            return 200, {"ok": True, "case": self.get_recall_case(parts[2])}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "sync" and method == "POST":
            return self.sync_recall_case(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "isolations" and method == "POST":
            return 201, self.register_maker_isolation(parts[2], payload)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "install-ack" and method == "POST":
            return 200, self.receive_install_ack(parts[2], payload)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "close" and method == "POST":
            return self.close_recall_case(parts[2], payload)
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
    # (handed back and consumed/scrapped in remanufacture, returned pending
    # remanufacture, or isolated by a recall case).  They must never reappear
    # as claimable catalogue pieces.
    NON_CATALOGUE_STATES = {"returned", "consumed", "scrapped", "isolated"}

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
                hold_case = self._recall_piece_hold(pid)
                if hold_case:
                    raise HttpError(
                        409,
                        f"piece {pid} 涉及追缴案件 {hold_case}，开案期间停止领单绑定",
                        {"code": "recall_hold", "case_id": hold_case, "piece_id": pid},
                    )
                if piece["status"] in self.NON_CATALOGUE_STATES:
                    raise HttpError(
                        409,
                        f"piece {pid} is {piece['status']}; returned/consumed/isolated material "
                        "cannot be claimed again under any plan",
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

            # 开案期间停止所涉实片的新移交（旧移交回执的补传不受影响）。
            for pid in piece_ids:
                hold_case = self._recall_piece_hold(pid)
                if hold_case:
                    raise HttpError(
                        409,
                        f"piece {pid} 涉及追缴案件 {hold_case}，开案期间停止新移交",
                        {"code": "recall_hold", "case_id": hold_case, "piece_id": pid},
                    )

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
            if piece_row["status"] == "isolated":
                raise HttpError(
                    409,
                    f"piece {piece_id} 已登记追缴隔离，隔离材料永久退出普通返库",
                    {"code": "recall_isolated", "piece_id": piece_id},
                )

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
        # 返库实际收下后，按实际收到的返库格刷新所有未结追缴案件的去向。
        recall_updates = self._refresh_open_recall_cases(trigger="return_accepted")
        response = {"ok": True, "idempotent": False, "return_receipt": receipt}
        if recall_updates:
            response["recall_updates"] = recall_updates
        return response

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

            # 开案期间拦住再制对所涉实片或返库格的普通耗用和报废。
            recall_conflict = self._recall_remake_hold(payload)
            if recall_conflict:
                raise HttpError(409, recall_conflict["message"],
                                {"code": "recall_hold", **recall_conflict})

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
                    "VALUES(?,?,?,?,?, 'scrapped',?,?,?,?)",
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
                    "VALUES(?,?,?,?,?, 'scrapped',?,?,?,?)",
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
            if counts.get("consumed", 0):
                status = "consumed"
            elif counts.get("isolated", 0):
                status = "isolated"
            else:
                status = "scrapped"
        elif counts.get("consumed", 0) or counts.get("scrapped", 0) or counts.get("isolated", 0):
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

    # ---- recall cases (追缴办理) ---------------------------------------------
    def _recall_event(self, case_id: str, kind: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO recall_events(case_id, kind, detail_json) VALUES(?,?,?)",
            (case_id, kind, json.dumps(detail, ensure_ascii=False)),
        )

    def _get_recall_row(self, case_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM recall_cases WHERE case_id=? AND studio_id=?",
            (case_id, self.studio_id),
        ).fetchone()
        if not row:
            raise HttpError(404, f"recall case {case_id} not found at maker {self.studio_id}")
        return row

    def _recall_piece_hold(self, piece_id: str) -> str | None:
        """Open recall case currently holding this piece, if any."""
        row = self.conn.execute(
            "SELECT i.case_id AS case_id FROM recall_items i "
            "JOIN recall_cases c ON c.case_id = i.case_id "
            "WHERE i.kind='piece' AND i.piece_id=? AND i.status IN ('pending','isolated') "
            "AND c.status='open' LIMIT 1",
            (piece_id,),
        ).fetchone()
        return row["case_id"] if row else None

    def _recall_cell_hold(self, return_id: str, cell: tuple[int, int]) -> str | None:
        row = self.conn.execute(
            "SELECT i.case_id AS case_id FROM recall_items i "
            "JOIN recall_cases c ON c.case_id = i.case_id "
            "WHERE i.kind='return_cell' AND i.return_id=? AND i.cell_x=? AND i.cell_y=? "
            "AND i.status IN ('pending','isolated') AND c.status='open' LIMIT 1",
            (return_id, cell[0], cell[1]),
        ).fetchone()
        return row["case_id"] if row else None

    def _recall_remake_hold(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Recall conflict for a remake request, checked before any validation."""

        def piece_conflict(piece_id: str, role: str) -> dict[str, Any] | None:
            case_id = self._recall_piece_hold(piece_id)
            if case_id:
                return {"message": f"再制{role}整片 {piece_id} 涉及追缴案件 {case_id}，"
                                   "开案期间禁止普通耗用和报废",
                        "case_id": case_id, "piece_id": piece_id}
            return None

        def cell_conflict(return_id: str, raw_cell: Any, role: str) -> dict[str, Any] | None:
            cell = (int(raw_cell[0]), int(raw_cell[1]))
            case_id = self._recall_cell_hold(return_id, cell)
            if case_id:
                return {"message": f"再制{role}返库格 {return_id} {list(cell)} 涉及追缴案件 "
                                   f"{case_id}，开案期间禁止普通耗用和报废",
                        "case_id": case_id, "return_id": return_id, "cell": list(cell)}
            return None

        for raw_input in payload.get("inputs") or []:
            kind = str(raw_input.get("kind") or "block")
            if kind == "whole_piece":
                conflict = piece_conflict(str(raw_input.get("piece_id") or ""), "输入")
                if conflict:
                    return conflict
                continue
            return_id = str(raw_input.get("return_id") or "")
            for raw_cell in raw_input.get("cells") or []:
                conflict = cell_conflict(return_id, raw_cell, "输入")
                if conflict:
                    return conflict
        for scrap in payload.get("scrap_cells") or []:
            if scrap.get("piece_id") and not scrap.get("return_id"):
                conflict = piece_conflict(str(scrap["piece_id"]), "报废")
                if conflict:
                    return conflict
                continue
            return_id = str(scrap.get("return_id") or "")
            for raw_cell in scrap.get("cells") or []:
                conflict = cell_conflict(return_id, raw_cell, "报废")
                if conflict:
                    return conflict
        return None

    @staticmethod
    def _recall_request_hash(return_id: str, cells: list[list[int]], reason: str) -> str:
        blob = json.dumps({"return_id": return_id, "cells": sorted(cells), "reason": reason},
                          ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def open_recall_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        """开案：以案件号 + 本站一笔最初返库编号 + 基准格坐标登记追缴。"""
        case_id = str(payload.get("case_id") or "")
        return_id = str(payload.get("return_id") or "")
        reason = str(payload.get("reason") or "")
        operator = str(payload.get("operator") or "制作站追缴经办")
        occurred_at = str(payload.get("occurred_at") or now_iso())
        try:
            cells = [[int(c[0]), int(c[1])] for c in payload.get("cells") or []]
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"cells must be a list of [x, y]: {exc}") from exc
        if not case_id or not return_id or not cells:
            raise ValueError("recall case requires case_id, return_id and cells")
        request_hash = self._recall_request_hash(return_id, cells, reason)

        with self.lock:
            existing = self.conn.execute(
                "SELECT * FROM recall_cases WHERE case_id=? AND studio_id=?",
                (case_id, self.studio_id),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise HttpError(
                        409,
                        f"recall case {case_id} was already opened with different content; "
                        "same case id cannot change scope",
                        {"code": "idempotency_conflict", "case_id": case_id},
                    )
                return {"ok": True, "idempotent": True, "case": self.get_recall_case(case_id)}
            stock = self._get_return_row(return_id)
            if not stock:
                raise HttpError(404, f"return stock {return_id} not found at maker {self.studio_id}")
            try:
                trace_problem_cells(self.conn, return_id, cells)
            except RecallTraceError as exc:
                raise HttpError(400, str(exc), {"code": "recall_trace_invalid"}) from exc
            self.conn.execute(
                "INSERT INTO recall_cases(case_id, studio_id, origin_return_id, cells_json, reason, "
                "status, case_version, payload_hash, trace_json, install_case_status, sync_status, "
                "request_hash, opened_by, opened_at) "
                "VALUES(?,?,?,?,?, 'open', 1, '', '{}', 'unconfirmed', 'pending', ?, ?, ?)",
                (case_id, self.studio_id, return_id,
                 json.dumps(cells, ensure_ascii=False), reason,
                 request_hash, operator, occurred_at),
            )
            self._recall_event(case_id, "opened", {
                "return_id": return_id, "cells": cells, "reason": reason, "operator": operator})
            self._refresh_recall_case(case_id)
            self.conn.commit()
        sync = self._try_sync_recall_case(case_id)
        return {"ok": True, "idempotent": False, "case": self.get_recall_case(case_id),
                "sync": sync}

    def list_recall_cases(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM recall_cases WHERE studio_id=? ORDER BY created_at",
                (self.studio_id,),
            ).fetchall()
            result = []
            for row in rows:
                counts = self.conn.execute(
                    "SELECT status, COUNT(*) AS n FROM recall_items WHERE case_id=? GROUP BY status",
                    (row["case_id"],),
                ).fetchall()
                result.append({
                    "case_id": row["case_id"],
                    "origin_return_id": row["origin_return_id"],
                    "cells": json.loads(row["cells_json"]),
                    "reason": row["reason"],
                    "status": row["status"],
                    "case_version": row["case_version"],
                    "install_case_status": row["install_case_status"],
                    "sync_status": row["sync_status"],
                    "item_counts": {r["status"]: r["n"] for r in counts},
                    "opened_at": row["opened_at"],
                    "closed_at": row["closed_at"],
                })
        return result

    def _refresh_recall_case(self, case_id: str) -> None:
        """Re-derive item whereabouts from the live ledgers.  Caller holds the lock."""
        case = self._get_recall_row(case_id)
        cells = json.loads(case["cells_json"])
        derivation = trace_problem_cells(self.conn, case["origin_return_id"], cells)
        derived = derivation["items"]
        isolated_keys = {r["item_key"] for r in self.conn.execute(
            "SELECT item_key FROM recall_isolations WHERE case_id=?", (case_id,)).fetchall()}
        existing = {r["item_key"]: r for r in self.conn.execute(
            "SELECT * FROM recall_items WHERE case_id=?", (case_id,)).fetchall()}
        for key, item in derived.items():
            status = STATUS_ISOLATED if key in isolated_keys else item["status"]
            cell = item.get("cell") or [None, None]
            self.conn.execute(
                "INSERT INTO recall_items(case_id, item_key, kind, status, holder, piece_id, "
                "return_id, cell_x, cell_y, source_cells_json, hit_reason, detail_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(case_id, item_key) DO UPDATE SET kind=excluded.kind, "
                "status=excluded.status, holder=excluded.holder, piece_id=excluded.piece_id, "
                "return_id=excluded.return_id, cell_x=excluded.cell_x, cell_y=excluded.cell_y, "
                "source_cells_json=excluded.source_cells_json, hit_reason=excluded.hit_reason, "
                "detail_json=excluded.detail_json, updated_at=datetime('now')",
                (case_id, key, item["kind"], status, item.get("holder"),
                 item.get("piece_id"), item.get("return_id"), cell[0], cell[1],
                 json.dumps(item.get("source_cells", []), ensure_ascii=False),
                 str(item.get("hit_reason", "")),
                 json.dumps(item.get("detail") or {}, ensure_ascii=False)),
            )
        for key, row in existing.items():
            if key not in derived and row["status"] != STATUS_MOVED:
                detail = json.loads(row["detail_json"] or "{}")
                detail["moved_note"] = "材料已转入后继条目，原条目不再是待办"
                self.conn.execute(
                    "UPDATE recall_items SET status=?, detail_json=?, updated_at=datetime('now') "
                    "WHERE case_id=? AND item_key=?",
                    (STATUS_MOVED, json.dumps(detail, ensure_ascii=False), case_id, key),
                )
        sections = self._recall_payload_sections(case_id)
        payload_hash = hashlib.sha256(
            json.dumps(sections, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        trace_json = json.dumps(derivation["traces"], ensure_ascii=False, sort_keys=True)
        if case["payload_hash"] and case["payload_hash"] != payload_hash \
                and case["status"] == "open":
            self.conn.execute(
                "UPDATE recall_cases SET payload_hash=?, case_version=case_version+1, "
                "sync_status='pending', trace_json=? WHERE case_id=?",
                (payload_hash, trace_json, case_id),
            )
            self._recall_event(case_id, "items_updated", {
                "case_version": case["case_version"] + 1,
                "affected_pieces": [p["piece_id"] for p in sections["affected_pieces"]],
            })
        else:
            self.conn.execute(
                "UPDATE recall_cases SET payload_hash=?, trace_json=? WHERE case_id=?",
                (payload_hash, trace_json, case_id),
            )

    def _refresh_open_recall_cases(self, *, trigger: str) -> list[dict[str, Any]]:
        """Refresh every open case after material movement; never fails the trigger."""
        updates: list[dict[str, Any]] = []
        with self.lock:
            rows = self.conn.execute(
                "SELECT case_id, case_version FROM recall_cases WHERE status='open'"
            ).fetchall()
            for row in rows:
                try:
                    self._refresh_recall_case(row["case_id"])
                    current = self._get_recall_row(row["case_id"])
                    todos = self.conn.execute(
                        "SELECT item_key FROM recall_items WHERE case_id=? AND status='pending' "
                        "ORDER BY item_key", (row["case_id"],),
                    ).fetchall()
                    updates.append({
                        "case_id": row["case_id"],
                        "case_version": current["case_version"],
                        "version_bumped": current["case_version"] != row["case_version"],
                        "pending_items": [t["item_key"] for t in todos],
                        "trigger": trigger,
                    })
                except Exception as exc:  # noqa: BLE001 - logged, never blocks the trigger
                    self._recall_event(row["case_id"], "refresh_error", {"error": str(exc)})
            self.conn.commit()
        return updates

    def _recall_payload_sections(self, case_id: str) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT * FROM recall_items WHERE case_id=? ORDER BY item_key", (case_id,)
        ).fetchall()
        affected_pieces: list[dict[str, Any]] = []
        affected_returns: dict[str, list[list[int]]] = {}
        isolated_pieces: list[str] = []
        isolated_returns: dict[str, list[list[int]]] = {}
        scrap_records: list[dict[str, Any]] = []
        for row in rows:
            kind, status = row["kind"], row["status"]
            if kind == KIND_PIECE and status == STATUS_PENDING:
                affected_pieces.append({
                    "piece_id": row["piece_id"],
                    "holder": row["holder"],
                    "source_cells": json.loads(row["source_cells_json"]),
                    "hit_reason": row["hit_reason"],
                })
            elif kind == KIND_PIECE and status == STATUS_ISOLATED:
                isolated_pieces.append(row["piece_id"])
            elif kind == KIND_RETURN_CELL and status == STATUS_PENDING:
                affected_returns.setdefault(row["return_id"], []).append(
                    [row["cell_x"], row["cell_y"]])
            elif kind == KIND_RETURN_CELL and status == STATUS_ISOLATED:
                isolated_returns.setdefault(row["return_id"], []).append(
                    [row["cell_x"], row["cell_y"]])
            elif kind == KIND_SCRAP:
                detail = json.loads(row["detail_json"] or "{}")
                scrap_records.append({
                    "return_id": row["return_id"],
                    "piece_id": row["piece_id"],
                    "cell": [row["cell_x"], row["cell_y"]],
                    "job_id": detail.get("job_id"),
                })
        return {
            "affected_pieces": sorted(affected_pieces, key=lambda p: p["piece_id"]),
            "affected_returns": [
                {"return_id": rid, "cells": sorted(cells)}
                for rid, cells in sorted(affected_returns.items())
            ],
            "isolated_piece_ids": sorted(isolated_pieces),
            "isolated_returns": [
                {"return_id": rid, "cells": sorted(cells)}
                for rid, cells in sorted(isolated_returns.items())
            ],
            "scrap_records": sorted(
                scrap_records,
                key=lambda s: (str(s.get("return_id")), str(s.get("piece_id")), s["cell"])),
        }

    def _recall_notification(self, case: sqlite3.Row) -> dict[str, Any]:
        sections = self._recall_payload_sections(case["case_id"])
        return {
            "schema": "paper-carpet-recall-case/v1",
            "case_id": case["case_id"],
            "maker_id": self.studio_id,
            "maker_name": self.name,
            "reason": case["reason"],
            "origin": {"return_id": case["origin_return_id"],
                       "cells": json.loads(case["cells_json"])},
            "case_version": case["case_version"],
            "case_status": case["status"],
            "opened_at": case["opened_at"],
            "sent_at": now_iso(),
            **sections,
        }

    def _try_sync_recall_case(self, case_id: str) -> dict[str, Any]:
        """Best-effort push of the case notification to the installation table."""
        with self.lock:
            case = self._get_recall_row(case_id)
            payload = self._recall_notification(case)
        if not self.install_url:
            with self.lock:
                self.conn.execute(
                    "UPDATE recall_cases SET sync_status='pending', last_sync_error=? "
                    "WHERE case_id=?",
                    ("maker started without --install-url", case_id),
                )
                self.conn.commit()
            return {"synced": False, "error": "maker started without --install-url"}
        try:
            status, body = http_request(
                "POST", f"{self.install_url}/api/recalls/ingest", payload, timeout=8)
            if status != 200 or not isinstance(body, dict) or not body.get("ok"):
                raise HttpError(status, f"install rejected recall case: {body}", body)
        except HttpError as exc:
            with self.lock:
                self.conn.execute(
                    "UPDATE recall_cases SET sync_status='pending', last_sync_error=? "
                    "WHERE case_id=?",
                    (str(exc), case_id),
                )
                self._recall_event(case_id, "sync_failed", {"error": str(exc)})
                self.conn.commit()
            return {"synced": False, "error": str(exc)}
        with self.lock:
            self.conn.execute(
                "UPDATE recall_cases SET sync_status='sent', synced_at=datetime('now'), "
                "last_sync_error=NULL WHERE case_id=?",
                (case_id,),
            )
            if body.get("install_status") == "confirmed":
                current = self._get_recall_row(case_id)
                if current["install_case_status"] != "confirmed":
                    self.conn.execute(
                        "UPDATE recall_cases SET install_case_status='confirmed', "
                        "install_confirmed_at=? WHERE case_id=?",
                        (str(body.get("confirmed_at") or now_iso()), case_id),
                    )
                    self._recall_event(case_id, "install_confirmed", {
                        "confirmed_at": body.get("confirmed_at"), "via": "sync_response"})
            self._recall_event(case_id, "sync_sent", {"case_version": payload["case_version"]})
            self.conn.commit()
        return {"synced": True, "case_version": payload["case_version"], "install": body}

    def sync_recall_case(self, case_id: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self._get_recall_row(case_id)
        result = self._try_sync_recall_case(case_id)
        if not result.get("synced"):
            return 502, {"ok": False, "synced": False, "case_id": case_id,
                         "error": result.get("error"),
                         "note": "安装台不可达；案件保留在本站，恢复后可重新同步"}
        return 200, {"ok": True, **result}

    def _isolation_view(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        return item

    def register_maker_isolation(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """登记隔离：经办人在本站持有端核实实物后确认（返库格或本站实片）。"""
        isolation_id = str(payload.get("isolation_id") or "")
        if not isolation_id:
            raise ValueError("isolation requires isolation_id")
        operator = str(payload.get("operator") or "制作站追缴经办")
        note = str(payload.get("note") or "")
        occurred_at = str(payload.get("occurred_at") or now_iso())
        item_spec = payload.get("item") or {}
        kind = str(item_spec.get("kind") or "")

        with self.lock:
            case = self._get_recall_row(case_id)
            if case["status"] == "closed":
                raise HttpError(409, f"案件 {case_id} 已结案，不能再登记隔离",
                                {"code": "case_closed", "case_id": case_id})
            if kind == KIND_PIECE:
                piece_id = str(item_spec.get("piece_id") or "")
                if not piece_id:
                    raise ValueError("piece isolation requires item.piece_id")
                item_key = f"piece:{piece_id}"
                return_id, cell = None, None
            elif kind == KIND_RETURN_CELL:
                return_id = str(item_spec.get("return_id") or "")
                raw_cell = item_spec.get("cell") or []
                if not return_id or len(raw_cell) != 2:
                    raise ValueError("return_cell isolation requires item.return_id and item.cell")
                cell = (int(raw_cell[0]), int(raw_cell[1]))
                item_key = f"return_cell:{return_id}:{cell[0]},{cell[1]}"
                piece_id = None
            else:
                raise ValueError("item.kind must be 'piece' or 'return_cell'")

            existing = self.conn.execute(
                "SELECT * FROM recall_isolations WHERE isolation_id=?", (isolation_id,)
            ).fetchone()
            if existing:
                same_item = (
                    existing["case_id"] == case_id
                    and existing["kind"] == kind
                    and (existing["piece_id"] or None) == (piece_id or None)
                    and (existing["return_id"] or None) == (return_id or None)
                    and existing["cell_x"] == (cell[0] if cell else None)
                    and existing["cell_y"] == (cell[1] if cell else None)
                )
                if not same_item:
                    raise HttpError(
                        409,
                        f"isolation {isolation_id} 已登记为另一条目，同一隔离号不能改派",
                        {"code": "idempotency_conflict",
                         "existing_item_key": existing["item_key"]})
                return {"ok": True, "idempotent": True,
                        "isolation": self._isolation_view(existing)}
            self._refresh_recall_case(case_id)

            item = self.conn.execute(
                "SELECT * FROM recall_items WHERE case_id=? AND item_key=?",
                (case_id, item_key),
            ).fetchone()
            if not item:
                raise HttpError(404, f"案件 {case_id} 中不存在追缴条目 {item_key}",
                                {"code": "recall_item_unknown", "item_key": item_key})
            if item["status"] == STATUS_ISOLATED:
                raise HttpError(409, f"条目 {item_key} 已登记隔离，不能重复隔离",
                                {"code": "already_isolated", "item_key": item_key})
            if item["status"] != STATUS_PENDING:
                raise HttpError(409, f"条目 {item_key} 状态为 {item['status']}，不能登记隔离",
                                {"code": "item_not_pending", "item_key": item_key,
                                 "status": item["status"]})

            if kind == KIND_PIECE:
                piece = self.conn.execute(
                    "SELECT status FROM pieces WHERE piece_id=? AND studio_id=?",
                    (piece_id, self.studio_id),
                ).fetchone()
                if not piece:
                    raise HttpError(404, f"piece {piece_id} not found")
                if piece["status"] == "handed_over":
                    raise HttpError(
                        409,
                        f"实片 {piece_id} 已移交，本站不持有实物；请在持有端核实登记隔离",
                        {"code": "not_held_here", "piece_id": piece_id})
                if piece["status"] not in {"registered", "remade", "bound"}:
                    raise HttpError(
                        409,
                        f"实片 {piece_id} 当前状态 {piece['status']}，本站无法核实实物",
                        {"code": "not_held_here", "piece_id": piece_id,
                         "status": piece["status"]})
                self.conn.execute(
                    "UPDATE pieces SET status='isolated', updated_at=datetime('now') "
                    "WHERE piece_id=? AND studio_id=?",
                    (piece_id, self.studio_id),
                )
            else:
                cell_row = self.conn.execute(
                    "SELECT state FROM return_cells WHERE return_id=? AND cell_x=? AND cell_y=?",
                    (return_id, cell[0], cell[1]),
                ).fetchone()
                if not cell_row or cell_row["state"] != "available":
                    raise HttpError(
                        409,
                        f"返库格 {return_id} {list(cell)} 不在可裁库存中，不能登记隔离",
                        {"code": "cell_not_available", "return_id": return_id,
                         "cell": list(cell)})
                self.conn.execute(
                    "UPDATE return_cells SET state='isolated', updated_at=datetime('now') "
                    "WHERE return_id=? AND cell_x=? AND cell_y=?",
                    (return_id, cell[0], cell[1]),
                )
                self._roll_up_return_status(return_id)

            self.conn.execute(
                "INSERT INTO recall_isolations(isolation_id, case_id, item_key, kind, piece_id, "
                "return_id, cell_x, cell_y, operator, note, source, occurred_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?, 'maker', ?)",
                (isolation_id, case_id, item_key, kind, piece_id, return_id,
                 (cell or (None, None))[0] if cell else None,
                 (cell or (None, None))[1] if cell else None,
                 operator, note, occurred_at),
            )
            self._recall_event(case_id, "item_isolated", {
                "item_key": item_key, "isolation_id": isolation_id,
                "operator": operator, "source": "maker"})
            self._refresh_recall_case(case_id)
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM recall_isolations WHERE isolation_id=?", (isolation_id,)
            ).fetchone()
        return {"ok": True, "idempotent": False, "isolation": self._isolation_view(row),
                "case": self.get_recall_case(case_id)}

    def ingest_install_isolation(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收安装台登记的实物隔离（持有端在安装台的整片）。"""
        isolation_id = str(payload.get("isolation_id") or "")
        case_id = str(payload.get("case_id") or "")
        piece_id = str(payload.get("piece_id") or "")
        maker_id = str(payload.get("maker_id") or self.studio_id)
        if not isolation_id or not case_id or not piece_id:
            raise ValueError("install isolation requires isolation_id, case_id and piece_id")
        if maker_id != self.studio_id:
            raise HttpError(409, f"recall case maker {maker_id} is not this station",
                            {"code": "wrong_maker"})
        with self.lock:
            case = self._get_recall_row(case_id)
            existing = self.conn.execute(
                "SELECT * FROM recall_isolations WHERE isolation_id=?", (isolation_id,)
            ).fetchone()
            if existing:
                if existing["case_id"] != case_id or existing["piece_id"] != piece_id:
                    raise HttpError(409, f"isolation {isolation_id} 内容与登记不符",
                                    {"code": "idempotency_conflict"})
                return {"ok": True, "idempotent": True, "case_id": case_id,
                        "item_key": existing["item_key"]}
            self._refresh_recall_case(case_id)
            item_key = f"piece:{piece_id}"
            item = self.conn.execute(
                "SELECT * FROM recall_items WHERE case_id=? AND item_key=?",
                (case_id, item_key),
            ).fetchone()
            if not item:
                raise HttpError(404, f"案件 {case_id} 中不存在实片 {piece_id} 的追缴条目",
                                {"code": "recall_item_unknown", "item_key": item_key})
            if item["status"] == STATUS_ISOLATED:
                raise HttpError(409, f"条目 {item_key} 已登记隔离",
                                {"code": "already_isolated", "item_key": item_key})
            if item["status"] != STATUS_PENDING:
                raise HttpError(
                    409,
                    f"条目 {item_key} 状态为 {item['status']}；材料去向已变化，"
                    "安装台的隔离登记与本站台账不一致",
                    {"code": "item_not_pending", "item_key": item_key,
                     "status": item["status"]})
            self.conn.execute(
                "UPDATE pieces SET status='isolated', updated_at=datetime('now') "
                "WHERE piece_id=? AND studio_id=?",
                (piece_id, self.studio_id),
            )
            self.conn.execute(
                "INSERT INTO recall_isolations(isolation_id, case_id, item_key, kind, piece_id, "
                "operator, note, source, occurred_at) VALUES(?,?,?,?,?,?,?, 'install', ?)",
                (isolation_id, case_id, item_key, KIND_PIECE, piece_id,
                 str(payload.get("operator") or "安装台追缴经办"),
                 str(payload.get("note") or ""),
                 str(payload.get("occurred_at") or now_iso())),
            )
            self._recall_event(case_id, "item_isolated", {
                "item_key": item_key, "isolation_id": isolation_id, "source": "install"})
            self._refresh_recall_case(case_id)
            self.conn.commit()
        return {"ok": True, "idempotent": False, "case_id": case_id, "item_key": item_key}

    def receive_install_ack(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """接收安装台的覆盖确认回执（可重送，幂等）。"""
        if str(payload.get("status") or "") != "confirmed":
            raise ValueError("install ack requires status='confirmed'")
        with self.lock:
            case = self._get_recall_row(case_id)
            if case["install_case_status"] == "confirmed":
                return {"ok": True, "idempotent": True, "case_id": case_id,
                        "install_case_status": "confirmed",
                        "install_confirmed_at": case["install_confirmed_at"]}
            confirmed_at = str(payload.get("confirmed_at") or now_iso())
            self.conn.execute(
                "UPDATE recall_cases SET install_case_status='confirmed', "
                "install_confirmed_at=? WHERE case_id=?",
                (confirmed_at, case_id),
            )
            self._recall_event(case_id, "install_confirmed", {
                "confirmed_at": confirmed_at,
                "operator": payload.get("operator"), "via": "install_ack"})
            self.conn.commit()
        return {"ok": True, "idempotent": False, "case_id": case_id,
                "install_case_status": "confirmed", "install_confirmed_at": confirmed_at}

    def _recall_blockers(self, case: sqlite3.Row) -> list[dict[str, Any]]:
        blockers: list[dict[str, Any]] = []
        if case["install_case_status"] != "confirmed":
            blockers.append({
                "code": "install_not_confirmed",
                "message": "安装台尚未确认覆盖；即使本站账面已无待办也不能结案",
            })
        rows = self.conn.execute(
            "SELECT item_key, kind, holder, piece_id, return_id, cell_x, cell_y, hit_reason "
            "FROM recall_items WHERE case_id=? AND status='pending' ORDER BY item_key",
            (case["case_id"],),
        ).fetchall()
        for row in rows:
            blockers.append({
                "code": "isolation_pending",
                "item_key": row["item_key"],
                "kind": row["kind"],
                "holder": row["holder"],
                "piece_id": row["piece_id"],
                "return_id": row["return_id"],
                "cell": [row["cell_x"], row["cell_y"]] if row["cell_x"] is not None else None,
                "message": f"条目 {row['item_key']} 待实际隔离（持有端：{row['holder']}）",
            })
        return blockers

    def close_recall_case(self, case_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """结案：安装台确认覆盖、交接均已查清、问题材料均有隔离或历史报废凭据。"""
        with self.lock:
            case = self._get_recall_row(case_id)
            if case["status"] == "closed":
                return 200, {"ok": True, "idempotent": True,
                             "case": self.get_recall_case(case_id)}
            self._refresh_recall_case(case_id)
            case = self._get_recall_row(case_id)
            blockers = self._recall_blockers(case)
            if blockers:
                self.conn.commit()
                return 409, {"ok": False, "code": "recall_not_closable",
                             "blockers": blockers, "case": self.get_recall_case(case_id)}
            closed_at = str(payload.get("closed_at") or now_iso())
            self.conn.execute(
                "UPDATE recall_cases SET status='closed', closed_at=? WHERE case_id=?",
                (closed_at, case_id),
            )
            self._recall_event(case_id, "closed", {
                "closed_at": closed_at, "operator": payload.get("operator")})
            self.conn.commit()
        return 200, {"ok": True, "idempotent": False,
                     "case": self.get_recall_case(case_id)}

    def get_recall_case(self, case_id: str) -> dict[str, Any]:
        """案件视图：实际隔离待办、持有端/待核交接、实绩凭据、逐格去向。"""
        with self.lock:
            case = self._get_recall_row(case_id)
            if case["status"] == "open":
                self._refresh_recall_case(case_id)
                self.conn.commit()
                case = self._get_recall_row(case_id)
            item_rows = self.conn.execute(
                "SELECT * FROM recall_items WHERE case_id=? ORDER BY item_key",
                (case_id,),
            ).fetchall()
            isolation_rows = self.conn.execute(
                "SELECT * FROM recall_isolations WHERE case_id=? ORDER BY recorded_at",
                (case_id,),
            ).fetchall()
            event_rows = self.conn.execute(
                "SELECT kind, detail_json, created_at FROM recall_events WHERE case_id=? "
                "ORDER BY id", (case_id,),
            ).fetchall()

            items: list[dict[str, Any]] = []
            for row in item_rows:
                item = dict(row)
                item["cell"] = [row["cell_x"], row["cell_y"]] if row["cell_x"] is not None else None
                item.pop("cell_x", None)
                item.pop("cell_y", None)
                item["source_cells"] = json.loads(item.pop("source_cells_json") or "[]")
                item["detail"] = json.loads(item.pop("detail_json") or "{}")
                items.append(item)
            isolations = [dict(r) for r in isolation_rows]
            iso_by_item = {r["item_key"]: r for r in isolation_rows}

            todos: list[dict[str, Any]] = []
            handovers_pending: list[dict[str, Any]] = []
            for item in items:
                if item["status"] != STATUS_PENDING:
                    continue
                holder = item.get("holder")
                action = ("isolate_at_maker" if holder in {"maker_inventory", "maker_return_stock"}
                          else "verify_and_isolate_at_install")
                todo = {
                    "item_key": item["item_key"],
                    "kind": item["kind"],
                    "piece_id": item.get("piece_id"),
                    "return_id": item.get("return_id"),
                    "cell": item.get("cell"),
                    "holder": holder,
                    "action": action,
                    "hit_reason": item["hit_reason"],
                }
                todos.append(todo)
                if holder == "install":
                    handovers_pending.append({
                        "piece_id": item.get("piece_id"),
                        "item_key": item["item_key"],
                        "bound_claim_id": (item.get("detail") or {}).get("bound_claim_id"),
                        "note": "实片在持有端（安装台/领取人）；交接未查清时任何一端都不能当成已隔离",
                    })

            scrap_credentials = []
            for item in items:
                if item["kind"] == KIND_SCRAP:
                    scrap_credentials.append({
                        "item_key": item["item_key"],
                        "return_id": item.get("return_id"),
                        "piece_id": item.get("piece_id"),
                        "cell": item.get("cell"),
                        "job_id": (item.get("detail") or {}).get("job_id"),
                        "recorded_at": (item.get("detail") or {}).get("recorded_at"),
                        "hit_reason": item["hit_reason"],
                    })
            involved_return_ids = sorted({i["return_id"] for i in items if i.get("return_id")})
            involved_piece_ids = sorted({i["piece_id"] for i in items if i.get("piece_id")})
            returns_received: list[dict[str, Any]] = []
            if involved_return_ids or involved_piece_ids:
                conds, args = [], []
                if involved_return_ids:
                    conds.append(f"return_id IN ({','.join('?' for _ in involved_return_ids)})")
                    args.extend(involved_return_ids)
                if involved_piece_ids:
                    conds.append(f"piece_id IN ({','.join('?' for _ in involved_piece_ids)})")
                    args.extend(involved_piece_ids)
                for row in self.conn.execute(
                        f"SELECT return_id, piece_id, status, removal_event_id, received_at "
                        f"FROM return_stock WHERE {' OR '.join(conds)}", args).fetchall():
                    returns_received.append(dict(row))

            blockers = self._recall_blockers(case) if case["status"] == "open" else []
            coverage_note = ("安装台已确认覆盖" if case["install_case_status"] == "confirmed"
                             else "安装台尚未确认覆盖（覆盖未确认）")
            return {
                "case_id": case["case_id"],
                "studio_id": case["studio_id"],
                "status": case["status"],
                "reason": case["reason"],
                "origin": {"return_id": case["origin_return_id"],
                           "cells": json.loads(case["cells_json"])},
                "case_version": case["case_version"],
                "coverage": {
                    "install_status": case["install_case_status"],
                    "confirmed_at": case["install_confirmed_at"],
                    "note": coverage_note,
                },
                "sync": {
                    "status": case["sync_status"],
                    "case_version": case["case_version"],
                    "synced_at": case["synced_at"],
                    "last_sync_error": case["last_sync_error"],
                },
                "todos": todos,
                "handovers_pending": handovers_pending,
                "items": items,
                "credentials": {
                    "isolations": isolations,
                    "scrap_records": scrap_credentials,
                    "returns_received": returns_received,
                },
                "trace": json.loads(case["trace_json"] or "{}"),
                "closable": {"ok": not blockers, "blockers": blockers},
                "opened_at": case["opened_at"],
                "closed_at": case["closed_at"],
                "events": [{"kind": r["kind"], "at": r["created_at"],
                            "detail": json.loads(r["detail_json"])} for r in event_rows],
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
