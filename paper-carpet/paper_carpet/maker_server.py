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

    def list_pieces(self) -> list[dict[str, Any]]:
        templates = self._template_map()
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM pieces WHERE studio_id=? ORDER BY piece_id", (self.studio_id,)
            ).fetchall()
        pieces = []
        for row in rows:
            piece = dict(row)
            piece["template"] = templates.get(piece["template_id"])
            pieces.append(piece)
        return pieces

    def catalog(self) -> dict[str, Any]:
        templates = self.list_templates()
        return {
            "ok": True,
            "studio": {"id": self.studio_id, "name": self.name, "base_url": None},
            "templates": templates,
            "pieces": self.list_pieces(),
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
