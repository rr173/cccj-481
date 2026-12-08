"""Independent installation-table HTTP process with its own SQLite database."""

from __future__ import annotations

import argparse
import json
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .db import SCHEMA_INSTALL, open_db
from .changeover import ChangeoverManager, ChangeoverError
from .http_common import HttpError, http_request, serve
from .remanufacture import normalize_snapshot, placement_physical_snapshot, reconstruct_full_snapshot
from .solver import solve_configuration


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


class InstallService:
    def __init__(self, db_path: str, maker_args: list[str] | None = None):
        self.db_path = str(db_path)
        self.lock = threading.RLock()
        self.conn = open_db(self.db_path, SCHEMA_INSTALL)
        self.changeovers = ChangeoverManager(self)
        for item in maker_args or []:
            if "=" not in item:
                raise ValueError(f"--maker must look like id=http://host:port, got {item!r}")
            maker_id, base_url = item.split("=", 1)
            self.upsert_maker(maker_id.strip(), f"制作站 {maker_id.strip()}", base_url.strip())

    def close(self) -> None:
        self.conn.close()

    def handle(self, method: str, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        route = urlparse(path).path.rstrip("/") or "/"
        parts = [p for p in route.split("/") if p]

        if route in {"/health", "/api/health"}:
            return 200, {"ok": True, "role": "install", "db": self.db_path, "time": now_iso()}
        if route == "/api/state" and method == "GET":
            return 200, {"ok": True, "state": self.state_overview()}
        if route == "/api/makers" and method == "GET":
            return 200, {"ok": True, "makers": self.list_makers()}
        if route == "/api/makers" and method == "POST":
            maker = self.upsert_maker(
                str(payload["maker_id"]), str(payload.get("name", payload["maker_id"])),
                str(payload["base_url"]),
            )
            return 201, {"ok": True, "maker": maker}
        if route == "/api/zones" and method == "GET":
            zone = self.get_current_zone()
            return 200, {"ok": True, "zone": zone}
        if route == "/api/zones/current" and method == "GET":
            return 200, {"ok": True, "zone": self.get_current_zone()}
        if route == "/api/zones" and method in {"POST", "PUT"}:
            return 200, {"ok": True, "zone": self.register_zone(payload)}
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "zones" and method == "GET":
            return 200, {"ok": True, "zone": self.get_zone(parts[2])}
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "zones" and method in {"PUT", "POST"}:
            payload["zone_id"] = parts[2]
            return 200, {"ok": True, "zone": self.register_zone(payload)}
        if route == "/api/catalog" and method == "GET":
            catalogs, errors = self.fetch_catalogs()
            return 200, {"ok": not errors, "catalogs": catalogs, "errors": errors}
        if route == "/api/plans/solve" and method == "POST":
            return 200, self.solve(payload)
        if route == "/api/claims" and method == "GET":
            return 200, {"ok": True, "claims": self.list_claims()}
        if route == "/api/claims" and method == "POST":
            return 201, self.create_claim(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "claims" and method == "GET":
            return 200, {"ok": True, "claim": self.get_claim(parts[2])}
        if route == "/api/receipts/ingest" and method == "POST":
            return 200, self.ingest_receipt(payload)
        if route == "/api/install/lay" and method == "POST":
            return 201, self.record_lay(payload)
        if route == "/api/install/remove" and method == "POST":
            return 200, self.record_removal(payload)
        if route == "/api/install/defects" and method == "POST":
            return 201, self.report_defect(payload)
        if route == "/api/install/events" and method == "GET":
            return 200, {"ok": True, "events": self.list_events()}
        if route == "/api/returns" and method == "GET":
            return 200, {"ok": True, "returns": self.list_returns()}
        if route == "/api/returns" and method == "POST":
            return self.create_return(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "returns" and method == "GET":
            return 200, {"ok": True, "return": self.get_return(parts[2])}
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "returns" and parts[3] == "sync" and method == "POST":
            return self.sync_return(parts[2])
        if route == "/api/returns/flush" and method == "POST":
            return self.flush_returns()
        # ---- recall cases (追缴办理) ----
        if route == "/api/recalls/ingest" and method == "POST":
            return 200, self.ingest_recall_case(payload)
        if route == "/api/recalls" and method == "GET":
            return 200, {"ok": True, "cases": self.list_recall_cases()}
        if route == "/api/recalls/flush" and method == "POST":
            return 200, self.flush_recall_sync()
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "recalls" and method == "GET":
            return 200, {"ok": True, "case": self.get_recall_case(parts[2])}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "confirm" and method == "POST":
            return 200, self.confirm_recall_case(parts[2], payload)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "recalls" and parts[3] == "isolations" and method == "POST":
            return 201, self.register_install_isolation(parts[2], payload)
        # ---- changeover work orders (换场工单) ----
        if route == "/api/changeovers/plan" and method == "POST":
            return self.changeovers.preview(payload)
        if route == "/api/changeovers" and method == "GET":
            return 200, {"ok": True, "orders": self.changeovers.list_orders()}
        if route == "/api/changeovers" and method == "POST":
            return self.changeovers.create_order(payload)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "changeovers" and method == "GET":
            return 200, {"ok": True, "order": self.changeovers.get_order_view(parts[2])}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "changeovers" and parts[3] == "replan" and method == "POST":
            return self.changeovers.replan(parts[2], payload)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "changeovers" and parts[3] == "cancel" and method == "POST":
            return self.changeovers.cancel(parts[2], payload)
        if (len(parts) == 6 and parts[0] == "api" and parts[1] == "changeovers"
                and parts[3] == "steps" and parts[5] == "confirm" and method == "POST"):
            return self.changeovers.confirm_step(parts[2], parts[4], payload)
        return 404, {"ok": False, "error": f"unknown install route: {method} {route}"}

    # ---- makers and zones ----------------------------------------------------
    def list_makers(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM makers ORDER BY maker_id").fetchall()
        return [dict(r) for r in rows]

    def upsert_maker(self, maker_id: str, name: str, base_url: str) -> dict[str, Any]:
        base_url = base_url.rstrip("/")
        with self.lock:
            self.conn.execute(
                "INSERT INTO makers(maker_id,name,base_url) VALUES(?,?,?) "
                "ON CONFLICT(maker_id) DO UPDATE SET name=excluded.name,base_url=excluded.base_url",
                (maker_id, name, base_url),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM makers WHERE maker_id=?", (maker_id,)).fetchone()
        return dict(row)

    def register_zone(self, payload: dict[str, Any]) -> dict[str, Any]:
        zone_id = str(payload.get("zone_id") or "main-hall")
        required_fields = ["bounds", "outer_frame", "maintenance_cells", "mandatory_seams"]
        for field in required_fields:
            if field not in payload:
                raise ValueError(f"zone registration missing {field}")
        with self.lock:
            old = self.conn.execute("SELECT version FROM zones WHERE zone_id=?", (zone_id,)).fetchone()
            version = int(old["version"]) + 1 if old else int(payload.get("version", 1))
            zone = dict(payload)
            zone["zone_id"] = zone_id
            zone["version"] = version
            # Validate immediately so a bad registration is not persisted.
            from .geometry import rectangle_cells, normalize_edge_requirements, normalize_required_seams
            rectangle_cells(zone["bounds"])
            normalize_edge_requirements(zone.get("outer_frame"))
            normalize_required_seams(zone.get("mandatory_seams"))
            self.conn.execute(
                "INSERT INTO zones(zone_id,name,version,zone_json) VALUES(?,?,?,?) "
                "ON CONFLICT(zone_id) DO UPDATE SET name=excluded.name,version=excluded.version,"
                "zone_json=excluded.zone_json,updated_at=datetime('now')",
                (zone_id, str(payload.get("name", zone_id)), version,
                 json.dumps(zone, ensure_ascii=False, sort_keys=True)),
            )
            self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                              ("zone_updated", json.dumps({"zone_id": zone_id, "version": version}, ensure_ascii=False)))
            self.conn.commit()
        return zone

    def get_zone(self, zone_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT zone_json FROM zones WHERE zone_id=?", (zone_id,)).fetchone()
        if not row:
            raise HttpError(404, f"zone {zone_id} not registered")
        return json.loads(row["zone_json"])

    def get_current_zone(self) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute(
                "SELECT zone_json FROM zones ORDER BY updated_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if not row:
            raise HttpError(404, "no installation zone registered")
        return json.loads(row["zone_json"])

    # ---- maker catalogs -------------------------------------------------------
    def fetch_one_catalog(self, maker: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, str | None]:
        mid, url = maker["maker_id"], maker["base_url"]
        try:
            _, body = http_request("GET", f"{url}/api/catalog", timeout=8)
            if not isinstance(body, dict) or not body.get("ok"):
                raise HttpError(502, f"bad catalog response from {mid}")
            with self.lock:
                self.conn.execute(
                    "INSERT INTO catalog_cache(maker_id,catalog_json,fetched_at) VALUES(?,?,datetime('now')) "
                    "ON CONFLICT(maker_id) DO UPDATE SET catalog_json=excluded.catalog_json,fetched_at=datetime('now')",
                    (mid, json.dumps(body, ensure_ascii=False)),
                )
                self.conn.commit()
            return body, False, None
        except HttpError as exc:
            with self.lock:
                row = self.conn.execute("SELECT catalog_json FROM catalog_cache WHERE maker_id=?", (mid,)).fetchone()
            if row:
                return json.loads(row["catalog_json"]), True, str(exc)
            return None, False, str(exc)

    def fetch_catalogs(self) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        makers = self.list_makers()
        catalogs: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(makers)))) as pool:
            futures = {pool.submit(self.fetch_one_catalog, m): m["maker_id"] for m in makers}
            for future, mid in futures.items():
                catalog, stale, error = future.result()
                if catalog is not None:
                    catalog["_stale"] = stale
                    catalogs[mid] = catalog
                if error:
                    errors[mid] = error
        return catalogs, errors

    def _returned_piece_ids(self) -> set[str]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT DISTINCT piece_id FROM return_handoffs WHERE status='accepted'"
            ).fetchall()
        return {r["piece_id"] for r in rows}

    def _defect_ids(self) -> set[str]:
        with self.lock:
            rows = self.conn.execute("SELECT DISTINCT piece_id FROM defect_reports").fetchall()
        return {r["piece_id"] for r in rows}

    def _recall_excluded_pieces(self) -> dict[str, str]:
        """Pieces frozen by received/confirmed recall cases or registered isolations.

        Once a case is received the affected pieces pause (no new laying or
        requisition); isolated material is excluded permanently.
        """
        excluded: dict[str, str] = {}
        with self.lock:
            case_rows = self.conn.execute(
                "SELECT case_id, payload_json FROM install_recall_cases"
            ).fetchall()
            iso_rows = self.conn.execute(
                "SELECT piece_id FROM install_recall_isolations"
            ).fetchall()
        for row in case_rows:
            payload = json.loads(row["payload_json"])
            for piece in payload.get("affected_pieces", []):
                excluded.setdefault(str(piece["piece_id"]), f"recall_case:{row['case_id']}")
            for pid in payload.get("isolated_piece_ids", []):
                excluded[str(pid)] = "recall_isolated"
        for row in iso_rows:
            excluded[str(row["piece_id"])] = "recall_isolated"
        return excluded

    def _laid_fixed(self, defect_ids: set[str]) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT placement_json FROM placement_states WHERE state='laid' ORDER BY updated_at"
            ).fetchall()
        fixed = []
        for row in rows:
            placement = json.loads(row["placement_json"])
            if placement["piece_id"] in defect_ids:
                placement["piece_condition"] = "defective"
            fixed.append(placement)
        return fixed

    def build_candidates(self, claim_ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, str]]:
        catalogs, errors = self.fetch_catalogs()
        defect_ids = self._defect_ids()
        returned_ids = self._returned_piece_ids()
        recall_excluded = self._recall_excluded_pieces()
        with self.lock:
            installed_rows = self.conn.execute(
                "SELECT piece_id FROM placement_states WHERE state='laid'"
            ).fetchall()
            local_bindings = self.conn.execute(
                "SELECT claim_id, maker_id, piece_id FROM claim_pieces"
            ).fetchall()
        installed = {r["piece_id"] for r in installed_rows}
        bindings: dict[tuple[str, str], list[str]] = {}
        for row in local_bindings:
            bindings.setdefault((row["maker_id"], row["piece_id"]), []).append(row["claim_id"])

        candidates: list[dict[str, Any]] = []
        eligibility: dict[str, Any] = {"included": [], "excluded": []}
        claim_set = set(claim_ids)
        for maker_id, catalog in catalogs.items():
            for piece in catalog.get("pieces", []):
                pid = str(piece["piece_id"])
                template = piece.get("template")
                reason = None
                if template is None:
                    reason = "missing_template"
                elif piece.get("condition", "ok") != "ok" or pid in defect_ids:
                    reason = "defective"
                elif pid in installed:
                    reason = "already_installed"
                elif pid in returned_ids or piece.get("status") in {"returned", "consumed", "scrapped"}:
                    # A returned/consumed physical piece can never re-enter through
                    # an old plan; only a newly numbered remade piece is claimable.
                    reason = "piece_returned_to_stock"
                elif pid in recall_excluded:
                    # 追缴案件暂停/隔离的实片：不再进入新方案候选。
                    reason = recall_excluded[pid]
                elif piece.get("status") in {"bound", "handed_over"} and piece.get("bound_claim_id"):
                    if piece["bound_claim_id"] not in claim_set:
                        reason = f"bound_to_other_claim:{piece['bound_claim_id']}"
                for local_claim in bindings.get((maker_id, pid), []):
                    if local_claim not in claim_set:
                        reason = f"local_claim:{local_claim}"
                if reason:
                    eligibility["excluded"].append({"maker_id": maker_id, "piece_id": pid, "reason": reason})
                else:
                    candidates.append({"piece": piece, "template": template})
                    eligibility["included"].append({"maker_id": maker_id, "piece_id": pid,
                                                      "status": piece.get("status"),
                                                      "bound_claim_id": piece.get("bound_claim_id")})
        return candidates, eligibility, errors

    # ---- solving and plans ----------------------------------------------------
    def solve(self, payload: dict[str, Any]) -> dict[str, Any]:
        zone_id = payload.get("zone_id")
        zone = self.get_zone(str(zone_id)) if zone_id else self.get_current_zone()
        claim_ids = [str(x) for x in payload.get("claim_ids", [])]
        extra_exclude = [str(x) for x in payload.get("exclude_piece_ids", [])]
        defect_ids = self._defect_ids()
        # The normal installation flow always preserves actual laid records.
        # ``ignore_laid_state`` is only for explicit isolated feasibility checks
        # (for example a synthetic impossible grid used by the scenario).
        fixed = [] if payload.get("ignore_laid_state") else self._laid_fixed(defect_ids)
        candidates, eligibility, catalog_errors = self.build_candidates(claim_ids)
        result = solve_configuration(
            zone=zone, fixed=fixed, catalog=candidates,
            exclude_piece_ids=[*defect_ids, *extra_exclude],
        )
        result["claim_ids"] = claim_ids
        result["eligibility"] = eligibility
        result["catalog_errors"] = catalog_errors

        plan_id = None
        if payload.get("create_plan", True):
            plan_id = str(payload.get("plan_id") or f"PLAN-{uuid.uuid4().hex[:12]}")
            fixed_count = len(result.get("fixed_placements", []))
            for i, placement in enumerate(result.get("new_placements", []), start=1):
                new_id = f"{plan_id}-N{i}"
                placement["placement_id"] = new_id
                if fixed_count + i - 1 < len(result.get("placements", [])):
                    result["placements"][fixed_count + i - 1]["placement_id"] = new_id
            result["plan_id"] = plan_id
            with self.lock:
                self.conn.execute(
                    "INSERT INTO plans(plan_id,zone_id,zone_version,claim_ids_json,status,complete,result_json) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (plan_id, zone["zone_id"], int(zone.get("version", 1)),
                     json.dumps(claim_ids, ensure_ascii=False),
                     result["status"], 1 if result["complete"] else 0,
                     json.dumps(result, ensure_ascii=False, sort_keys=True)),
                )
                self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                                  ("solve", json.dumps({"plan_id": plan_id, "complete": result["complete"],
                                                        "status": result["status"]}, ensure_ascii=False)))
                self.conn.commit()
        return {"ok": True, "plan_id": plan_id, "plan": result}

    def list_claims(self) -> list[dict[str, Any]]:
        with self.lock:
            claims = [dict(r) for r in self.conn.execute("SELECT * FROM claims ORDER BY created_at")]
            pieces = [dict(r) for r in self.conn.execute("SELECT * FROM claim_pieces ORDER BY claim_id,maker_id,piece_id")]
        by_claim: dict[str, list[dict[str, Any]]] = {}
        for item in pieces:
            by_claim.setdefault(item["claim_id"], []).append(item)
        for claim in claims:
            claim["pieces"] = by_claim.get(claim["claim_id"], [])
        return claims

    def get_claim(self, claim_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT * FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
            pieces = self.conn.execute("SELECT * FROM claim_pieces WHERE claim_id=?", (claim_id,)).fetchall()
            receipts = self.conn.execute("SELECT receipt_id,maker_id,piece_ids_json,ingested_at FROM receipts WHERE claim_id=?",
                                          (claim_id,)).fetchall()
        if not row:
            raise HttpError(404, f"claim {claim_id} not found")
        claim = dict(row)
        claim["pieces"] = [dict(p) for p in pieces]
        claim["receipts"] = [dict(r) for r in receipts]
        return claim

    def create_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload["target"])
        plan_id = payload.get("plan_id")
        explicit_items = payload.get("items")
        claim_id = str(payload.get("claim_id") or f"C-{uuid.uuid4().hex[:10]}")
        token = secrets.token_hex(12)

        groups: dict[str, list[str]] = {}
        already_bound: list[dict[str, Any]] = []
        plan_result = None
        if plan_id:
            with self.lock:
                row = self.conn.execute("SELECT result_json FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
            if not row:
                raise HttpError(404, f"plan {plan_id} not found")
            plan_result = json.loads(row["result_json"])
            catalogs, _ = self.fetch_catalogs()
            for placement in plan_result.get("new_placements", []):
                mid = placement["maker_id"]
                pid = placement["piece_id"]
                piece = next((p for p in catalogs.get(mid, {}).get("pieces", []) if p["piece_id"] == pid), None)
                current_claim = (piece or {}).get("bound_claim_id")
                if piece and piece.get("status") in {"bound", "handed_over"} and current_claim:
                    already_bound.append({"maker_id": mid, "piece_id": pid, "claim_id": current_claim,
                                          "status": piece.get("status")})
                else:
                    groups.setdefault(mid, []).append(pid)
        elif explicit_items:
            for item in explicit_items:
                groups.setdefault(str(item["maker_id"]), []).append(str(item["piece_id"]))
        else:
            raise ValueError("create_claim requires plan_id or items")

        # 追缴案件所涉实片不能再凭旧目录/旧方案领用。
        recall_excluded = self._recall_excluded_pieces()
        held = sorted({pid for pids in groups.values() for pid in pids} & set(recall_excluded))
        if held:
            raise HttpError(
                409,
                f"pieces {held} 涉及追缴案件，案件期间不能再领用",
                {"code": "recall_hold",
                 "pieces": [{"piece_id": pid, "reason": recall_excluded[pid]} for pid in held]},
            )

        with self.lock:
            self.conn.execute(
                "INSERT INTO claims(claim_id,target,receipt_token,status,plan_id,payload_json) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(claim_id) DO UPDATE SET target=excluded.target,"
                "receipt_token=excluded.receipt_token,plan_id=excluded.plan_id,updated_at=datetime('now')",
                (claim_id, target, token, "created", plan_id,
                 json.dumps({"groups": groups, "already_bound": already_bound}, ensure_ascii=False)),
            )
            self.conn.commit()

        maker_receipts: list[dict[str, Any]] = []
        binding_errors: list[dict[str, Any]] = []
        makers = {m["maker_id"]: m for m in self.list_makers()}
        for mid, pids in groups.items():
            maker = makers.get(mid)
            if not maker:
                binding_errors.append({"maker_id": mid, "error": "maker not registered"})
                continue
            try:
                _, body = http_request(
                    "POST", f"{maker['base_url']}/api/claims/bind",
                    {"claim_id": claim_id, "target": target, "piece_ids": pids,
                     "receipt_token": token,
                     "claim_receipt_id": f"CLAIM-RC-{mid}-{claim_id}"},
                    timeout=10,
                )
                receipt = body["claim_receipt"]
                maker_receipts.append(receipt)
                with self.lock:
                    for pid in pids:
                        self.conn.execute(
                            "INSERT INTO claim_pieces(claim_id,maker_id,piece_id,maker_claim_id,target,binding_status) "
                            "VALUES(?,?,?,?,?, 'bound') ON CONFLICT(claim_id,maker_id,piece_id) DO UPDATE SET "
                            "target=excluded.target,binding_status='bound'",
                            (claim_id, mid, pid, claim_id, target),
                        )
                    self.conn.execute("UPDATE claims SET status='bound',updated_at=datetime('now') WHERE claim_id=?",
                                      (claim_id,))
                    self.conn.commit()
            except HttpError as exc:
                binding_errors.append({"maker_id": mid, "piece_ids": pids, "error": str(exc), "body": exc.body})
                with self.lock:
                    self.conn.execute("UPDATE claims SET status='partial',updated_at=datetime('now') WHERE claim_id=?",
                                      (claim_id,))
                    self.conn.commit()

        return {
            "ok": not binding_errors,
            "claim_id": claim_id,
            "target": target,
            "receipt_token": token,
            "maker_receipts": maker_receipts,
            "already_bound": already_bound,
            "binding_errors": binding_errors,
        }

    def ingest_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        receipt_id = str(receipt.get("receipt_id") or "")
        claim_id = str(receipt.get("claim_id") or "")
        maker_id = str(receipt.get("maker_id") or "")
        target = str(receipt.get("target") or "")
        piece_ids = [str(x) for x in receipt.get("piece_ids", [])]
        if not receipt_id or not claim_id or not maker_id or not piece_ids:
            raise ValueError("handoff receipt requires receipt_id, claim_id, maker_id and piece_ids")

        with self.lock:
            existing = self.conn.execute("SELECT receipt_json FROM receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
            if existing:
                stored = json.loads(existing["receipt_json"])
                return {"ok": True, "idempotent": True, "receipt_id": receipt_id,
                        "claim_id": claim_id, "piece_ids": piece_ids, "receipt": stored}

            self.conn.execute(
                "INSERT INTO receipts(receipt_id,handoff_id,claim_id,maker_id,target,piece_ids_json,receipt_json,source) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (receipt_id, receipt.get("handoff_id"), claim_id, maker_id, target,
                 json.dumps(piece_ids, ensure_ascii=False),
                 json.dumps(receipt, ensure_ascii=False, sort_keys=True),
                 str(receipt.get("source", "maker_resend"))),
            )
            self.conn.execute("UPDATE claims SET status='receipt_received',updated_at=datetime('now') WHERE claim_id=?",
                              (claim_id,))
            # Only the exact physical pieces named by this receipt change state.
            # Replaying an old receipt never creates or widens a plan selection.
            for pid in piece_ids:
                self.conn.execute(
                    "UPDATE claim_pieces SET binding_status='handed' WHERE claim_id=? AND maker_id=? AND piece_id=?",
                    (claim_id, maker_id, pid),
                )
            self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                              ("receipt_ingested", json.dumps({"receipt_id": receipt_id, "claim_id": claim_id,
                                                               "piece_ids": piece_ids}, ensure_ascii=False)))
            self.conn.commit()
        return {"ok": True, "idempotent": False, "receipt_id": receipt_id,
                "claim_id": claim_id, "maker_id": maker_id, "piece_ids": piece_ids,
                "note": "actual handover recorded; receipt is bound to these exact pieces only"}

    # ---- actual laying / removal / defects ------------------------------------
    def _find_plan_placement(self, plan_id: str | None, placement_id: str | None,
                             piece_id: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
        if not plan_id:
            raise ValueError("lay/remove requires plan_id so the台端 record can reference a configuration")
        with self.lock:
            row = self.conn.execute("SELECT result_json FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        if not row:
            raise HttpError(404, f"plan {plan_id} not found")
        result = json.loads(row["result_json"])
        for placement in result.get("placements", []):
            if placement_id and placement["placement_id"] == placement_id:
                return result, placement
            if piece_id and placement["piece_id"] == piece_id:
                return result, placement
        raise HttpError(404, "placement not found in plan; planned positions are not laid until /lay")

    def record_lay(self, payload: dict[str, Any]) -> dict[str, Any]:
        plan_id = payload.get("plan_id")
        placement_id = payload.get("placement_id")
        piece_id = payload.get("piece_id")
        operator = str(payload.get("operator") or "安装台操作员")
        occurred_at = str(payload.get("occurred_at") or now_iso())
        _, placement = self._find_plan_placement(plan_id, placement_id, piece_id)
        pid = placement["piece_id"]
        # 换场工单办理期间，普通铺片必须受工单顺序与占用约束。
        self.changeovers.guard_ordinary_lay(pid)
        recall_excluded = self._recall_excluded_pieces()
        if pid in recall_excluded:
            raise HttpError(
                409,
                f"piece {pid} 涉及追缴案件（{recall_excluded[pid]}），案件期间不能再铺设；"
                "已铺片保持原状，不受此限制追溯",
                {"piece_id": pid, "code": "recall_hold", "reason": recall_excluded[pid]},
            )
        if pid in self._returned_piece_ids():
            raise HttpError(
                409,
                f"piece {pid} has been handed back to its maker after removal; the old laying plan "
                "cannot bring the same physical piece back in. Only a newly numbered remade piece is "
                "claimable.",
                {"piece_id": pid, "code": "piece_returned_to_stock"},
            )

        with self.lock:
            current = self.conn.execute("SELECT * FROM placement_states WHERE piece_id=?", (pid,)).fetchone()
            if current and current["state"] == "laid":
                if current["placement_id"] == placement["placement_id"]:
                    return {"ok": True, "idempotent": True, "piece_id": pid,
                            "message": "该实片已有实际铺设记录，不重复登记"}
                raise HttpError(409, f"piece {pid} is already laid at another placement; remove it first")
            event_id = f"LAY-{uuid.uuid4().hex[:12]}"
            cells = placement["cells"]
            self.conn.execute(
                "INSERT INTO lay_events(event_id,placement_id,piece_id,maker_id,plan_id,operator,cells_json,"
                "occurred_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, placement["placement_id"], pid, placement.get("maker_id", ""), plan_id, operator,
                 json.dumps(cells, ensure_ascii=False), occurred_at,
                 json.dumps(payload, ensure_ascii=False)),
            )
            self.conn.execute(
                "INSERT INTO placement_states(piece_id,maker_id,placement_id,plan_id,template_id,state,"
                "placement_json,laid_at,updated_at) VALUES(?,?,?,?,?, 'laid',?,?,datetime('now')) "
                "ON CONFLICT(piece_id) DO UPDATE SET maker_id=excluded.maker_id,"
                "placement_id=excluded.placement_id,plan_id=excluded.plan_id,template_id=excluded.template_id,"
                "state='laid',placement_json=excluded.placement_json,laid_at=excluded.laid_at,"
                "removed_at=NULL,updated_at=datetime('now')",
                (pid, placement.get("maker_id", ""), placement["placement_id"], plan_id,
                 placement.get("template_id"), json.dumps(placement, ensure_ascii=False), occurred_at),
            )
            self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                              ("laid", json.dumps({"event_id": event_id, "piece_id": pid,
                                                   "placement_id": placement["placement_id"],
                                                   "cells": cells}, ensure_ascii=False)))
            self.conn.commit()
        return {"ok": True, "idempotent": False, "lay_event_id": event_id,
                "piece_id": pid, "placement_id": placement["placement_id"],
                "cells": cells, "operator": operator, "occurred_at": occurred_at}

    def record_removal(self, payload: dict[str, Any]) -> dict[str, Any]:
        placement_id = payload.get("placement_id")
        piece_id = payload.get("piece_id")
        operator = str(payload.get("operator") or "安装台操作员")
        reason = str(payload.get("reason") or "人工拆改")
        occurred_at = str(payload.get("occurred_at") or now_iso())

        with self.lock:
            if piece_id:
                row = self.conn.execute("SELECT * FROM placement_states WHERE piece_id=?", (piece_id,)).fetchone()
            elif placement_id:
                row = self.conn.execute("SELECT * FROM placement_states WHERE placement_id=?", (placement_id,)).fetchone()
            else:
                raise ValueError("remove requires piece_id or placement_id")
            if not row or row["state"] != "laid":
                raise HttpError(409, "没有该实片的实际铺设记录；计划位置不能通过拆除释放")
            # 换场工单办理期间，普通拆除必须按工单现行步骤确认。
            self.changeovers.guard_ordinary_remove(row["piece_id"])
            placement = json.loads(row["placement_json"])
            event_id = f"REM-{uuid.uuid4().hex[:12]}"
            self.conn.execute(
                "INSERT INTO removal_events(event_id,placement_id,piece_id,maker_id,operator,reason,"
                "occurred_at,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                (event_id, row["placement_id"], row["piece_id"], row["maker_id"], operator, reason,
                 occurred_at, json.dumps(payload, ensure_ascii=False)),
            )
            self.conn.execute(
                "UPDATE placement_states SET state='removed',removed_at=?,updated_at=datetime('now') "
                "WHERE piece_id=?", (occurred_at, row["piece_id"]),
            )
            self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                              ("removed", json.dumps({"event_id": event_id, "piece_id": row["piece_id"],
                                                      "cells": placement.get("cells")}, ensure_ascii=False)))
            self.conn.commit()
        return {"ok": True, "removal_event_id": event_id, "piece_id": row["piece_id"],
                "placement_id": row["placement_id"], "freed_cells": placement.get("cells", []),
                "reason": reason, "occurred_at": occurred_at}

    def report_defect(self, payload: dict[str, Any]) -> dict[str, Any]:
        pid = str(payload["piece_id"])
        reason = str(payload.get("reason") or "发现毯片缺损")
        operator = str(payload.get("operator") or "安装台巡检")
        maker_id = payload.get("maker_id")
        defect_id = f"DF-{uuid.uuid4().hex[:12]}"
        maker_notified = False
        maker_error = None
        if payload.get("notify_maker", True) and maker_id:
            maker = next((m for m in self.list_makers() if m["maker_id"] == maker_id), None)
            if maker:
                try:
                    _, body = http_request("POST", f"{maker['base_url']}/api/pieces/{pid}/defect",
                                           {"reason": reason, "operator": operator}, timeout=8)
                    maker_notified = bool(body.get("ok"))
                except HttpError as exc:
                    maker_error = str(exc)
            else:
                maker_error = f"maker {maker_id} not registered"

        with self.lock:
            self.conn.execute(
                "INSERT INTO defect_reports(defect_id,maker_id,piece_id,reason,operator,payload_json) "
                "VALUES(?,?,?,?,?,?)",
                (defect_id, maker_id, pid, reason, operator, json.dumps(payload, ensure_ascii=False)),
            )
            row = self.conn.execute("SELECT placement_json FROM placement_states WHERE piece_id=? AND state='laid'",
                                    (pid,)).fetchone()
            if row:
                placement = json.loads(row["placement_json"])
                placement["piece_condition"] = "defective"
                self.conn.execute("UPDATE placement_states SET placement_json=?,updated_at=datetime('now') WHERE piece_id=?",
                                  (json.dumps(placement, ensure_ascii=False), pid))
            self.conn.execute("INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                              ("defect", json.dumps({"defect_id": defect_id, "piece_id": pid, "reason": reason},
                                                    ensure_ascii=False)))
            self.conn.commit()
        return {"ok": True, "defect_id": defect_id, "piece_id": pid, "maker_notified": maker_notified,
                "maker_error": maker_error, "laid_state_updated": bool(row)}

    # ---- physical return-to-stock handoff ------------------------------------
    def create_return(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Install table hands one actually-removed piece back to its own maker."""
        return_id = str(payload.get("return_id") or "")
        target_piece_id = str(payload.get("piece_id") or "")
        operator = str(payload.get("operator") or "安装台返库员")
        reason = str(payload.get("reason") or "退场完好部分返库")
        occurred_at = str(payload.get("occurred_at") or now_iso())
        if not return_id or not target_piece_id:
            raise ValueError("return handoff requires return_id and piece_id")
        # 换场工单办理期间，普通返库交接同样受工单顺序与占用约束。
        self.changeovers.guard_ordinary_return(target_piece_id)

        with self.lock:
            existing = self.conn.execute(
                "SELECT * FROM return_handoffs WHERE return_id=?", (return_id,)
            ).fetchone()
            if existing:
                return self._idempotent_return(existing)
            # The same physical removal can only be returned once, regardless of id.
            removed_row = self.conn.execute(
                "SELECT * FROM placement_states WHERE piece_id=? AND state='removed'",
                (target_piece_id,),
            ).fetchone()
            if not removed_row:
                raise HttpError(
                    409,
                    f"piece {target_piece_id} has no actual removal record; only pieces really "
                    "taken down can be handed back",
                    {"piece_id": target_piece_id, "code": "not_actually_removed"},
                )
            duplicate_removal = self.conn.execute(
                "SELECT return_id FROM return_handoffs WHERE removal_event_id=?",
                (self._removal_event_id(removed_row),),
            ).fetchone()
            if duplicate_removal:
                raise HttpError(
                    409,
                    f"the removal of {target_piece_id} was already returned under "
                    f"{duplicate_removal['return_id']}; one removal enters stock only once",
                    {"code": "removal_already_returned",
                     "existing_return_id": duplicate_removal["return_id"]},
                )
            placement = json.loads(removed_row["placement_json"])
            maker_id = removed_row["maker_id"]
            removal_event_id = self._removal_event_id(removed_row)

            # 安装台确认案件后，不再为受影响片新办普通返库；已隔离材料永不返库。
            # 此前开始的返库（本表已有记录）走 sync/flush 续办，不经此检查。
            recall_excluded = self._recall_excluded_pieces()
            if target_piece_id in recall_excluded:
                reason = recall_excluded[target_piece_id]
                if reason == "recall_isolated":
                    raise HttpError(
                        409,
                        f"piece {target_piece_id} 已登记追缴隔离，隔离材料永久退出普通返库",
                        {"piece_id": target_piece_id, "code": "recall_isolated"},
                    )
                case_id = reason.split(":", 1)[1]
                case_row = self._find_recall_case(case_id)
                if case_row and case_row["status"] == "confirmed":
                    raise HttpError(
                        409,
                        f"案件 {case_id} 已经安装台确认，不再为受影响片 {target_piece_id} "
                        "新办普通返库；此前开始的返库可续办完成",
                        {"piece_id": target_piece_id, "code": "recall_hold",
                         "case_id": case_id},
                    )

            maker = next((m for m in self.list_makers() if m["maker_id"] == maker_id), None)
            if not maker:
                raise HttpError(409, f"maker {maker_id} is not registered on this table")

            # The immutable snapshot is the piece as it was really laid.  The
            # placement stores seam/boundary segments; the maker template supplies
            # the edges hidden on internal carpet seams.  Later template edits on
            # the maker cannot change this because the maker re-verifies the
            # returned snapshot against its own stored piece record.
            allowed = (placement.get("allowed_rotations")
                       or self._maker_allowed_transforms(maker_id, placement.get("template_id")))
            snapshot = self._build_return_snapshot(maker, placement, allowed)

            self.conn.execute(
                "INSERT INTO return_handoffs(return_id, removal_event_id, maker_id, piece_id, "
                "target_maker_id, physical_snapshot_json, status, operator, reason, occurred_at) "
                "VALUES(?,?,?,?,?,?, 'pending', ?, ?, ?)",
                (return_id, removal_event_id, maker_id, target_piece_id, maker_id,
                 json.dumps(snapshot, ensure_ascii=False, sort_keys=True), operator, reason,
                 occurred_at),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM return_handoffs WHERE return_id=?", (return_id,)
            ).fetchone()

        return self._deliver_return(row)

    def _removal_event_id(self, removed_row: Any) -> str:
        event = self.conn.execute(
            "SELECT event_id FROM removal_events WHERE piece_id=? ORDER BY recorded_at DESC LIMIT 1",
            (removed_row["piece_id"],),
        ).fetchone()
        return event["event_id"] if event else f"REMOVAL-{removed_row['piece_id']}"

    def _maker_templates(self, maker: dict[str, Any]) -> dict[str, dict[str, Any]]:
        try:
            _, body = http_request("GET", f"{maker['base_url']}/api/templates", timeout=8)
            return {t.get("id"): t for t in body.get("templates", [])}
        except HttpError:
            return {}

    def _maker_allowed_transforms(self, maker_id: str, template_id: str | None) -> list[str]:
        if not template_id:
            return ["identity", "rotate90", "rotate180", "rotate270"]
        maker = next((m for m in self.list_makers() if m["maker_id"] == maker_id), None)
        if maker:
            tpl = self._maker_templates(maker).get(template_id)
            if tpl:
                return tpl.get("allowed_transforms") or ["identity", "rotate90",
                                                          "rotate180", "rotate270"]
        return ["identity", "rotate90", "rotate180", "rotate270"]

    def _build_return_snapshot(self, maker: dict[str, Any], placement: dict[str, Any],
                               allowed: list[str]) -> dict[str, Any]:
        """Complete physical snapshot, filling seam-hidden edges from the template."""
        partial = placement_physical_snapshot(placement, allowed)
        template_id = placement.get("template_id")
        template = self._maker_templates(maker).get(template_id)
        if not template:
            # Maker unreachable/template gone: return what the placement recorded.
            return partial
        try:
            full = reconstruct_full_snapshot(
                placement, template, str(placement.get("transform", "identity")),
                tuple(placement.get("anchor", [0, 0])), allowed)
        except (KeyError, ValueError):
            return partial
        # Keep any actually-laid segment colour authoritative where present.
        full_edge = {(tuple(e["cell"]), e["side"]): e["color"] for e in full["edge_colors"]}
        for edge in partial["edge_colors"]:
            key = (tuple(edge["cell"]), edge["side"])
            if key in full_edge and full_edge[key] != edge["color"]:
                # The real laid segment wins over a stale template value.
                full_edge[key] = edge["color"]
        full["edge_colors"] = [
            {"cell": list(cell), "side": side, "color": color}
            for (cell, side), color in sorted(full_edge.items(),
                                              key=lambda kv: (kv[0][0][1], kv[0][0][0], kv[0][1]))
        ]
        return normalize_snapshot(full)

    def _idempotent_return(self, row: Any) -> tuple[int, dict[str, Any]]:
        if row["status"] == "accepted":
            receipt = json.loads(row["return_receipt_json"])
            receipt["idempotent"] = True
            return 200, {"ok": True, "idempotent": True, "return_receipt": receipt,
                         "status": "accepted"}
        # A previous attempt did not get the maker's acceptance; retry delivery.
        return self._deliver_return(row)

    def _deliver_return(self, row: Any) -> tuple[int, dict[str, Any]]:
        return_id = row["return_id"]
        maker = next((m for m in self.list_makers() if m["maker_id"] == row["target_maker_id"]), None)
        snapshot = json.loads(row["physical_snapshot_json"])
        maker_payload = {
            "return_id": return_id,
            "removal_event_id": row["removal_event_id"],
            "piece_id": row["piece_id"],
            "maker_id": row["maker_id"],
            "physical_snapshot": snapshot,
            "reason": row["reason"],
            "operator": row["operator"],
            "occurred_at": row["occurred_at"],
        }
        try:
            status, body = http_request(
                "POST", f"{maker['base_url']}/api/returns", maker_payload, timeout=10
            )
            receipt = body["return_receipt"]
            with self.lock:
                self.conn.execute(
                    "UPDATE return_handoffs SET status='accepted', return_receipt_json=?, "
                    "updated_at=datetime('now') WHERE return_id=?",
                    (json.dumps(receipt, ensure_ascii=False, sort_keys=True), return_id),
                )
                self.conn.execute(
                    "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                    ("returned", json.dumps({"return_id": return_id,
                                             "removal_event_id": row["removal_event_id"],
                                             "piece_id": row["piece_id"],
                                             "maker_id": row["maker_id"]}, ensure_ascii=False)),
                )
                self.conn.commit()
            return 200, {"ok": True, "idempotent": False, "status": "accepted",
                         "return_receipt": receipt}
        except HttpError as exc:
            network_down = exc.status == 0
            new_status = "pending" if network_down else "rejected"
            with self.lock:
                self.conn.execute(
                    "UPDATE return_handoffs SET status=?, updated_at=datetime('now') "
                    "WHERE return_id=?", (new_status, return_id))
                self.conn.commit()
            if network_down:
                # Maker unreachable: the handoff stays pending and can be retried
                # after the maker restarts; nothing entered stock yet.
                return 502, {
                    "ok": False, "status": "pending", "return_id": return_id,
                    "error": str(exc),
                    "note": "maker unreachable; the handoff is retained, retry /api/returns/flush",
                }
            # A definitive maker refusal (e.g. snapshot mismatch): nothing entered
            # stock; correct and resend the same return_id.
            return exc.status, {
                "ok": False, "status": "rejected", "return_id": return_id,
                "error": str(exc), "body": exc.body,
                "note": "maker did not accept the handoff; retry the same return_id after correction",
            }

    def sync_return(self, return_id: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM return_handoffs WHERE return_id=?", (return_id,)
            ).fetchone()
        if not row:
            raise HttpError(404, f"return {return_id} not found")
        return self._deliver_return(row)

    def flush_returns(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            # Only network-pending handoffs are auto-retried; a definitive maker
            # rejection requires a corrected, re-signed request.
            rows = self.conn.execute(
                "SELECT return_id FROM return_handoffs WHERE status='pending' ORDER BY created_at"
            ).fetchall()
        sent, failed = [], []
        for r in rows:
            status, body = self.sync_return(r["return_id"])
            if status == 200 and body.get("status") == "accepted":
                sent.append(r["return_id"])
            else:
                failed.append({"return_id": r["return_id"], "error": body.get("error")})
        return (200 if not failed else 502), {"ok": not failed, "sent": sent, "failed": failed}

    def list_returns(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT return_id, removal_event_id, maker_id, piece_id, target_maker_id, status, "
                "reason, occurred_at, updated_at FROM return_handoffs ORDER BY created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_return(self, return_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM return_handoffs WHERE return_id=?", (return_id,)
            ).fetchone()
        if not row:
            raise HttpError(404, f"return {return_id} not found")
        result = dict(row)
        result["physical_snapshot"] = json.loads(result.pop("physical_snapshot_json"))
        if result.get("return_receipt_json"):
            result["return_receipt"] = json.loads(result.pop("return_receipt_json"))
        else:
            result.pop("return_receipt_json", None)
        return result

    def list_events(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT kind,detail_json,created_at FROM event_log ORDER BY id DESC LIMIT 200").fetchall()
        return [{"kind": r["kind"], "at": r["created_at"], "detail": json.loads(r["detail_json"])} for r in rows]

    # ---- recall cases (追缴办理) ---------------------------------------------
    def _find_recall_case(self, case_id: str) -> Any:
        return self.conn.execute(
            "SELECT * FROM install_recall_cases WHERE case_id=? ORDER BY received_at LIMIT 1",
            (case_id,),
        ).fetchone()

    def ingest_recall_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收配置制作站的追缴案件；按 (maker, case) 与版本幂等。"""
        case_id = str(payload.get("case_id") or "")
        maker_id = str(payload.get("maker_id") or "")
        try:
            case_version = int(payload.get("case_version") or 0)
        except (TypeError, ValueError):
            case_version = 0
        if not case_id or not maker_id or case_version < 1:
            raise ValueError("recall case notification requires case_id, maker_id and case_version")
        with self.lock:
            maker = self.conn.execute(
                "SELECT maker_id FROM makers WHERE maker_id=?", (maker_id,)).fetchone()
        if not maker:
            raise HttpError(409, f"maker {maker_id} is not configured on this installation table",
                            {"code": "unknown_maker", "maker_id": maker_id})
        with self.lock:
            existing = self.conn.execute(
                "SELECT * FROM install_recall_cases WHERE maker_id=? AND case_id=?",
                (maker_id, case_id),
            ).fetchone()
            if existing and existing["case_version"] >= case_version:
                return {"ok": True, "idempotent": True, "case_id": case_id,
                        "maker_id": maker_id, "install_status": existing["status"],
                        "case_version": existing["case_version"],
                        "confirmed_at": existing["confirmed_at"]}
            if existing:
                self.conn.execute(
                    "UPDATE install_recall_cases SET case_version=?, payload_json=?, "
                    "updated_at=datetime('now') WHERE maker_id=? AND case_id=?",
                    (case_version, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                     maker_id, case_id),
                )
            else:
                self.conn.execute(
                    "INSERT INTO install_recall_cases(case_id, maker_id, case_version, payload_json, "
                    "status) VALUES(?,?,?,?, 'received')",
                    (case_id, maker_id, case_version,
                     json.dumps(payload, ensure_ascii=False, sort_keys=True)),
                )
            self.conn.execute(
                "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                ("recall_case_received", json.dumps(
                    {"case_id": case_id, "maker_id": maker_id, "case_version": case_version},
                    ensure_ascii=False)),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM install_recall_cases WHERE maker_id=? AND case_id=?",
                (maker_id, case_id)).fetchone()
        return {"ok": True, "idempotent": False, "case_id": case_id, "maker_id": maker_id,
                "install_status": row["status"], "case_version": row["case_version"],
                "confirmed_at": row["confirmed_at"]}

    def list_recall_cases(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM install_recall_cases ORDER BY received_at").fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            result.append({
                "case_id": row["case_id"],
                "maker_id": row["maker_id"],
                "status": row["status"],
                "case_version": row["case_version"],
                "reason": payload.get("reason"),
                "origin": payload.get("origin"),
                "affected_piece_ids": [p["piece_id"] for p in payload.get("affected_pieces", [])],
                "isolated_piece_ids": payload.get("isolated_piece_ids", []),
                "received_at": row["received_at"],
                "confirmed_at": row["confirmed_at"],
            })
        return result

    def get_recall_case(self, case_id: str) -> dict[str, Any]:
        with self.lock:
            row = self._find_recall_case(case_id)
            if not row:
                raise HttpError(404, f"recall case {case_id} not received on this table")
            payload = json.loads(row["payload_json"])
            isolations = [dict(r) for r in self.conn.execute(
                "SELECT * FROM install_recall_isolations WHERE case_id=? ORDER BY created_at",
                (case_id,)).fetchall()]
            affected_ids = [p["piece_id"] for p in payload.get("affected_pieces", [])]
            local_states: list[dict[str, Any]] = []
            for pid in sorted(set(affected_ids) | {i["piece_id"] for i in isolations}
                              | set(payload.get("isolated_piece_ids", []))):
                placement = self.conn.execute(
                    "SELECT state FROM placement_states WHERE piece_id=?", (pid,)).fetchone()
                handoffs = [dict(h) for h in self.conn.execute(
                    "SELECT return_id, status, removal_event_id, updated_at FROM return_handoffs "
                    "WHERE piece_id=? ORDER BY created_at", (pid,)).fetchall()]
                local_states.append({
                    "piece_id": pid,
                    "placement_state": placement["state"] if placement else None,
                    "isolated_here": any(i["piece_id"] == pid for i in isolations),
                    "return_handoffs": handoffs,
                    "handover_unclear": any(h["status"] == "pending" for h in handoffs),
                })
        return {
            "case_id": row["case_id"],
            "maker_id": row["maker_id"],
            "status": row["status"],
            "case_version": row["case_version"],
            "reason": payload.get("reason"),
            "origin": payload.get("origin"),
            "affected_pieces": payload.get("affected_pieces", []),
            "affected_returns": payload.get("affected_returns", []),
            "isolated_piece_ids": payload.get("isolated_piece_ids", []),
            "scrap_records": payload.get("scrap_records", []),
            "local_piece_states": local_states,
            "isolations": isolations,
            "ack": {"status": row["ack_status"], "acked_at": row["acked_at"],
                    "last_error": row["last_ack_error"]},
            "received_at": row["received_at"],
            "confirmed_at": row["confirmed_at"],
            "confirm_operator": row["confirm_operator"],
        }

    def confirm_recall_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """确认覆盖：之后不再为受影响片新办普通返库；回执推送制作站可续办。"""
        operator = str(payload.get("operator") or "安装台追缴经办")
        confirmed_at = str(payload.get("confirmed_at") or now_iso())
        with self.lock:
            row = self._find_recall_case(case_id)
            if not row:
                raise HttpError(404, f"recall case {case_id} not received on this table")
            already = row["status"] == "confirmed"
            if not already:
                self.conn.execute(
                    "UPDATE install_recall_cases SET status='confirmed', confirmed_at=?, "
                    "confirm_operator=?, ack_status='pending', updated_at=datetime('now') "
                    "WHERE maker_id=? AND case_id=?",
                    (confirmed_at, operator, row["maker_id"], case_id),
                )
                self.conn.execute(
                    "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                    ("recall_case_confirmed", json.dumps(
                        {"case_id": case_id, "maker_id": row["maker_id"],
                         "operator": operator}, ensure_ascii=False)),
                )
                self.conn.commit()
            row = self._find_recall_case(case_id)
        ack = self._push_recall_ack(row)
        with self.lock:
            row = self._find_recall_case(case_id)
        return {"ok": True, "idempotent": already, "case_id": case_id,
                "install_status": "confirmed", "confirmed_at": row["confirmed_at"],
                "ack": ack}

    def _push_recall_ack(self, case_row: Any) -> str:
        maker = next((m for m in self.list_makers() if m["maker_id"] == case_row["maker_id"]), None)
        if not maker:
            return "pending"
        ack_payload = {
            "case_id": case_row["case_id"],
            "maker_id": case_row["maker_id"],
            "status": "confirmed",
            "confirmed_at": case_row["confirmed_at"],
            "operator": case_row["confirm_operator"],
            "case_version": case_row["case_version"],
        }
        try:
            status, body = http_request(
                "POST", f"{maker['base_url']}/api/recalls/{case_row['case_id']}/install-ack",
                ack_payload, timeout=8)
            if status != 200 or not isinstance(body, dict) or not body.get("ok"):
                raise HttpError(status, f"maker rejected recall ack: {body}", body)
        except HttpError as exc:
            with self.lock:
                self.conn.execute(
                    "UPDATE install_recall_cases SET ack_status='pending', last_ack_error=? "
                    "WHERE maker_id=? AND case_id=?",
                    (str(exc), case_row["maker_id"], case_row["case_id"]),
                )
                self.conn.commit()
            return "pending"
        with self.lock:
            self.conn.execute(
                "UPDATE install_recall_cases SET ack_status='sent', acked_at=datetime('now'), "
                "last_ack_error=NULL WHERE maker_id=? AND case_id=?",
                (case_row["maker_id"], case_row["case_id"]),
            )
            self.conn.commit()
        return "sent"

    def register_install_isolation(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """登记隔离：操作员在安装台持有端核实实物后确认（仍铺着的须先实际拆除）。"""
        isolation_id = str(payload.get("isolation_id") or "")
        piece_id = str(payload.get("piece_id") or "")
        operator = str(payload.get("operator") or "安装台追缴经办")
        note = str(payload.get("note") or "")
        occurred_at = str(payload.get("occurred_at") or now_iso())
        if not isolation_id or not piece_id:
            raise ValueError("install isolation requires isolation_id and piece_id")
        with self.lock:
            case_row = self._find_recall_case(case_id)
            if not case_row:
                raise HttpError(404, f"recall case {case_id} not received on this table")
            existing = self.conn.execute(
                "SELECT * FROM install_recall_isolations WHERE isolation_id=?",
                (isolation_id,)).fetchone()
            if existing:
                if existing["piece_id"] != piece_id or existing["case_id"] != case_id:
                    raise HttpError(409, f"isolation {isolation_id} 内容与登记不符",
                                    {"code": "idempotency_conflict"})
                sync = existing["sync_status"]
                if sync != "sent":
                    sync = self._push_isolation(existing)
                return {"ok": True, "idempotent": True,
                        "isolation": dict(self.conn.execute(
                            "SELECT * FROM install_recall_isolations WHERE isolation_id=?",
                            (isolation_id,)).fetchone()),
                        "sync": sync}
            case_payload = json.loads(case_row["payload_json"])
            affected = {p["piece_id"] for p in case_payload.get("affected_pieces", [])}
            already_isolated = set(case_payload.get("isolated_piece_ids", [])) | {
                r["piece_id"] for r in self.conn.execute(
                    "SELECT piece_id FROM install_recall_isolations WHERE case_id=?",
                    (case_id,)).fetchall()}
            if piece_id in already_isolated:
                raise HttpError(409, f"piece {piece_id} 已登记隔离",
                                {"code": "already_isolated", "piece_id": piece_id})
            if piece_id not in affected:
                raise HttpError(409, f"piece {piece_id} 不在案件 {case_id} 的受影响实片中",
                                {"code": "recall_not_affected", "piece_id": piece_id})
            laid = self.conn.execute(
                "SELECT state FROM placement_states WHERE piece_id=? AND state='laid'",
                (piece_id,)).fetchone()
            if laid:
                raise HttpError(
                    409,
                    f"piece {piece_id} 仍铺在地上；须先实际拆除才能确认隔离",
                    {"code": "piece_still_laid", "piece_id": piece_id})
            pending_return = self.conn.execute(
                "SELECT return_id FROM return_handoffs WHERE piece_id=? AND status='pending'",
                (piece_id,)).fetchone()
            if pending_return:
                raise HttpError(
                    409,
                    f"piece {piece_id} 的返库交接 {pending_return['return_id']} 未查清；"
                    "交接未查清时任何一端都不能当成已隔离",
                    {"code": "handover_unclear", "piece_id": piece_id,
                     "return_id": pending_return["return_id"]})
            self.conn.execute(
                "INSERT INTO install_recall_isolations(isolation_id, case_id, maker_id, piece_id, "
                "operator, note, occurred_at, sync_status) VALUES(?,?,?,?,?,?,?, 'pending')",
                (isolation_id, case_id, case_row["maker_id"], piece_id, operator, note,
                 occurred_at),
            )
            self.conn.execute(
                "INSERT INTO event_log(kind,detail_json) VALUES(?,?)",
                ("recall_isolation", json.dumps(
                    {"isolation_id": isolation_id, "case_id": case_id, "piece_id": piece_id},
                    ensure_ascii=False)),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM install_recall_isolations WHERE isolation_id=?",
                (isolation_id,)).fetchone()
        sync = self._push_isolation(row)
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM install_recall_isolations WHERE isolation_id=?",
                (isolation_id,)).fetchone()
        return {"ok": True, "idempotent": False, "isolation": dict(row), "sync": sync}

    def _push_isolation(self, iso_row: Any) -> str:
        maker = next((m for m in self.list_makers() if m["maker_id"] == iso_row["maker_id"]), None)
        if not maker:
            return "pending"
        payload = {
            "isolation_id": iso_row["isolation_id"],
            "case_id": iso_row["case_id"],
            "maker_id": iso_row["maker_id"],
            "piece_id": iso_row["piece_id"],
            "operator": iso_row["operator"],
            "note": iso_row["note"],
            "occurred_at": iso_row["occurred_at"],
            "source": "install",
        }
        try:
            status, body = http_request(
                "POST", f"{maker['base_url']}/api/recalls/isolation-ingest", payload, timeout=8)
            if status != 200 or not isinstance(body, dict) or not body.get("ok"):
                raise HttpError(status, f"maker rejected isolation: {body}", body)
        except HttpError as exc:
            with self.lock:
                self.conn.execute(
                    "UPDATE install_recall_isolations SET sync_status='pending', "
                    "last_sync_error=? WHERE isolation_id=?",
                    (str(exc), iso_row["isolation_id"]),
                )
                self.conn.commit()
            return "pending"
        with self.lock:
            self.conn.execute(
                "UPDATE install_recall_isolations SET sync_status='sent', "
                "synced_at=datetime('now'), last_sync_error=NULL WHERE isolation_id=?",
                (iso_row["isolation_id"],),
            )
            self.conn.commit()
        return "sent"

    def flush_recall_sync(self) -> dict[str, Any]:
        """补传未成功的确认回执与隔离登记（断线/答复丢失后续办）。"""
        sent, failed = [], []
        with self.lock:
            ack_rows = self.conn.execute(
                "SELECT * FROM install_recall_cases WHERE status='confirmed' "
                "AND ack_status='pending'").fetchall()
            iso_rows = self.conn.execute(
                "SELECT * FROM install_recall_isolations WHERE sync_status='pending'").fetchall()
        for row in ack_rows:
            if self._push_recall_ack(row) == "sent":
                sent.append(f"ack:{row['case_id']}")
            else:
                failed.append({"ack": row["case_id"]})
        for row in iso_rows:
            if self._push_isolation(row) == "sent":
                sent.append(f"isolation:{row['isolation_id']}")
            else:
                failed.append({"isolation": row["isolation_id"]})
        return {"ok": not failed, "sent": sent, "failed": failed}

    def state_overview(self) -> dict[str, Any]:
        zone = None
        try:
            zone = self.get_current_zone()
        except HttpError:
            zone = None
        with self.lock:
            installed_rows = self.conn.execute(
                "SELECT piece_id,placement_id,placement_json,laid_at FROM placement_states WHERE state='laid' ORDER BY laid_at"
            ).fetchall()
            removed_rows = self.conn.execute(
                "SELECT piece_id,placement_id,removed_at FROM placement_states WHERE state='removed' ORDER BY removed_at DESC"
            ).fetchall()
            defects = [dict(r) for r in self.conn.execute("SELECT * FROM defect_reports ORDER BY reported_at DESC")]
            plans = [dict(r) for r in self.conn.execute(
                "SELECT plan_id,zone_id,zone_version,status,complete,created_at FROM plans ORDER BY created_at DESC LIMIT 10"
            )]
        return {
            "zone": zone,
            "makers": self.list_makers(),
            "installed": [json.loads(r["placement_json"]) for r in installed_rows],
            "removed": [dict(r) for r in removed_rows],
            "defects": defects,
            "recent_plans": plans,
            "claims": self.list_claims(),
            "returns": self.list_returns(),
            "recall_cases": self.list_recall_cases(),
        }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Paper carpet installation table")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--maker", action="append", default=[],
                        help="maker registration as id=http://127.0.0.1:8101; repeatable")
    args = parser.parse_args(argv)

    service = InstallService(args.db, args.maker)
    server = serve(lambda: service, args.host, args.port)
    print(f"installation table on http://{args.host}:{args.port} db={Path(args.db).resolve()} "
          f"makers={args.maker}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
