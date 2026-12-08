"""Tests for the changeover work-order planner and persistent manager."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from paper_carpet.changeover import (
    ChangeoverError,
    find_storage_packing,
    parse_storage_spec,
    reachability_witness,
)
from paper_carpet.changeover_data import build_demo
from paper_carpet.geometry import expand_placement
from paper_carpet.install_server import InstallService


def _seed_service() -> tuple[InstallService, object, tempfile.TemporaryDirectory]:
    temp = tempfile.TemporaryDirectory()
    db = Path(temp.name) / "install.sqlite3"
    svc = InstallService(str(db))
    fx = build_demo()
    for mid in ("A", "B"):
        pieces = [
            {"piece_id": pid, "maker_id": mid, "condition": "ok", "status": "handed_over",
             "template": fx.templates[pid]}
            for pid, m in fx.maker_of.items() if m == mid
        ]
        svc.conn.execute(
            "INSERT INTO catalog_cache(maker_id,catalog_json) VALUES(?,?)",
            (mid, json.dumps({"ok": True, "studio": {"id": mid}, "pieces": pieces})))
    for i, ap in enumerate(fx.initial, start=1):
        placed = expand_placement(
            placement_id=f"PLAN-OLD-N{i}",
            piece={"piece_id": ap.piece_id, "maker_id": fx.maker_of[ap.piece_id]},
            template=fx.templates[ap.piece_id], transform=ap.transform, anchor=ap.anchor)
        data = placed.to_dict()
        svc.conn.execute(
            "INSERT INTO placement_states(piece_id,maker_id,placement_id,plan_id,template_id,"
            "state,placement_json,laid_at,updated_at) VALUES(?,?,?, 'PLAN-OLD',?, 'laid',?,"
            "'2026-12-08T09:00:00', datetime('now'))",
            (ap.piece_id, fx.maker_of[ap.piece_id], data["placement_id"],
             f"T-{ap.piece_id}", json.dumps(data, ensure_ascii=False)))
    svc.conn.execute(
        "INSERT INTO receipts(receipt_id,claim_id,maker_id,target,piece_ids_json,receipt_json,source)"
        " VALUES(?,?,?,?,?,?,?)",
        ("RCP-N1-001", "C-CO-N1", "A", "换场新片", '["CO-N1"]',
         json.dumps({"receipt_id": "RCP-N1-001"}), "maker_sync"))
    svc.conn.commit()
    return svc, fx, temp


class PurePlannerTests(unittest.TestCase):
    def test_storage_envelope_is_4_by_6(self) -> None:
        cells = parse_storage_spec({"bounds": {"min_x": 0, "min_y": 0, "max_x": 3, "max_y": 5}})
        self.assertEqual(len(cells), 24)
        with self.assertRaises(ChangeoverError):
            parse_storage_spec({"bounds": {"min_x": 0, "min_y": 0, "max_x": 5, "max_y": 5}})

    def test_door_direct_and_walk_reachability(self) -> None:
        entrances = [{"edge_key": "H:0:0", "eid": ("H", 0, 0),
                      "inside_cell": (0, 0), "side": "S",
                      "descriptor": {"cell": [0, 0], "side": "S"}}]
        # Operation piece sits on the door edge -> direct door operation.
        door = reachability_witness(entrances, set(), {(0, 0), (1, 0)})
        self.assertIsNotNone(door)
        self.assertEqual(door["mode"], "door")
        # Piece deep inside; bare corridor connects the door cell to its edge.
        walkable = {(0, 0), (1, 0), (2, 0)}
        witness = reachability_witness(entrances, walkable, {(3, 0), (3, 1)})
        self.assertIsNotNone(witness)
        self.assertEqual(witness["mode"], "walk")
        self.assertEqual(witness["path"][-1], [2, 0])
        # No bare route and no door edge -> impossible.
        self.assertIsNone(reachability_witness(entrances, {(0, 0)}, {(5, 5)}))

    def test_wrong_pin_deadlocks_storage_packing(self) -> None:
        fx = build_demo()

        class Rec:
            def __init__(self, pid: str) -> None:
                self.shape = fx.templates[pid]["shape"]

        records = {pid: Rec(pid) for pid in ("CO-M1", "CO-M2", "CO-M3")}
        storage = {(x, y) for x in range(2) for y in range(4)}
        good = find_storage_packing(["CO-M1", "CO-M2", "CO-M3"], records, storage)
        self.assertTrue(good["ok"], good.get("blockers"))
        wrong = find_storage_packing(
            ["CO-M1", "CO-M2", "CO-M3"], records, storage,
            pins={"CO-M1": {"transform": "identity", "anchor": [0, 2]}})
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["blockers"][0]["code"], "storage_packing_deadlock")

    def test_unfit_pin_is_reported(self) -> None:
        fx = build_demo()

        class Rec:
            shape = fx.templates["CO-M1"]["shape"]

        storage = {(x, y) for x in range(2) for y in range(4)}
        result = find_storage_packing(
            ["CO-M1"], {"CO-M1": Rec()}, storage,
            pins={"CO-M1": {"transform": "identity", "anchor": [3, 0]}})
        self.assertFalse(result["ok"])
        self.assertEqual(result["blockers"][0]["code"], "storage_pin_unfit")


class ChangeoverServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc, self.fx, self._tempdir = _seed_service()

    def tearDown(self) -> None:
        self.svc.close()
        self._tempdir.cleanup()

    def test_wrong_pin_preview_and_create_reject_keep_actuals(self) -> None:
        payload = self.fx.changeover_payload(storage_assignments=self.fx.wrong_pin,
                                            order_id="CO-WRONG")
        status, preview = self.svc.changeovers.preview(payload)
        self.assertEqual(status, 200)
        self.assertFalse(preview["feasible"])
        self.assertIn("storage_packing_deadlock", [b["code"] for b in preview["plan"]["blockers"]])

        status, body = self.svc.changeovers.create_order(payload)
        self.assertEqual(status, 409)
        self.assertEqual(body["blockers"][0]["code"], "storage_packing_deadlock")
        self.assertEqual(self.svc.changeovers.list_orders(), [])
        laid = self.svc.conn.execute(
            "SELECT piece_id FROM placement_states WHERE state='laid'").fetchall()
        self.assertEqual({r["piece_id"] for r in laid}, set(self.fx.initial_piece_ids))

    def test_full_order_restart_idempotent_and_coherent_ledger(self) -> None:
        status, created = self.svc.changeovers.create_order(self.fx.changeover_payload())
        self.assertEqual(status, 201, created)
        oid = created["order"]["order_id"]
        steps = created["order"]["steps"]
        self.assertEqual(len(steps), 8)

        for step in steps[:3]:
            status, conf = self.svc.changeovers.confirm_step(
                oid, step["step_id"], {"operator": "班组", "confirm_id": f"C-{step['step_id']}"})
            self.assertEqual(status, 200, conf)

        # Simulate process restart: a brand-new service on the same SQLite file.
        db_path = self.svc.db_path
        self.svc.close()
        self.svc = InstallService(db_path)
        view = self.svc.changeovers.get_order_view(oid)
        self.assertEqual(view["status"], "in_progress")
        self.assertEqual(view["progress"]["done_steps"], 3)
        self.assertEqual(view["progress"]["current_step_id"], steps[3]["step_id"])

        # Duplicate confirmation of the last done step is idempotent.
        status, dup = self.svc.changeovers.confirm_step(
            oid, steps[2]["step_id"], {"confirm_id": f"C-{steps[2]['step_id']}"})
        self.assertEqual(status, 200)
        self.assertTrue(dup["idempotent"])

        # Out-of-order future step is rejected.
        with self.assertRaises(ChangeoverError) as ctx:
            self.svc.changeovers.confirm_step(oid, steps[5]["step_id"], {})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.body["code"], "step_out_of_order")

        for step in steps[3:]:
            status, conf = self.svc.changeovers.confirm_step(
                oid, step["step_id"], {"confirm_id": f"C-{step['step_id']}"})
            self.assertEqual(status, 200, conf)
            self.assertFalse(conf.get("idempotent"))

        final = self.svc.changeovers.get_order_view(oid)
        self.assertEqual(final["status"], "completed")
        self.assertTrue(final["completion"]["ok"])
        laid = {r["piece_id"]: r["state"] for r in self.svc.conn.execute(
            "SELECT piece_id,state FROM placement_states").fetchall()}
        self.assertEqual(set(p for p, s in laid.items() if s == "laid"),
                         {"CO-K1", "CO-M1", "CO-M2", "CO-M3", "CO-N1"})
        self.assertEqual(laid["CO-X1"], "removed")
        occupied = self.svc.conn.execute(
            "SELECT COUNT(*) c FROM changeover_storage WHERE status='occupied'").fetchone()["c"]
        self.assertEqual(occupied, 0)
        outbound = [r["piece_id"] for r in self.svc.conn.execute(
            "SELECT piece_id FROM changeover_outbound").fetchall()]
        self.assertEqual(outbound, ["CO-X1"])

    def test_one_active_order_and_ordinary_flow_guards(self) -> None:
        _, created = self.svc.changeovers.create_order(self.fx.changeover_payload())
        oid = created["order"]["order_id"]
        with self.assertRaises(ChangeoverError) as ctx:
            self.svc.changeovers.create_order(self.fx.changeover_payload(order_id="CO-SECOND"))
        self.assertEqual(ctx.exception.body["code"], "active_changeover_exists")
        with self.assertRaises(ChangeoverError) as ctx2:
            self.svc.changeovers.guard_ordinary_lay("CO-M1")
        self.assertEqual(ctx2.exception.body["code"], "changeover_order_active")
        with self.assertRaises(ChangeoverError):
            self.svc.changeovers.guard_ordinary_return("CO-X1")

        steps = created["order"]["steps"]
        for step in steps:
            self.svc.changeovers.confirm_step(oid, step["step_id"], {})
        # Guard is released once the order completes.
        self.svc.changeovers.guard_ordinary_lay("CO-N1")

    def test_replan_from_actual_storage_replaces_pending_steps(self) -> None:
        _, created = self.svc.changeovers.create_order(self.fx.changeover_payload())
        oid = created["order"]["order_id"]
        steps = created["order"]["steps"]
        # Confirm S01 (M1 stored) and S02 (M3 stored); M2 still laid.
        for step in steps[:2]:
            status, conf = self.svc.changeovers.confirm_step(oid, step["step_id"], {})
            self.assertEqual(status, 200, conf)

        # Re-target with the same final targets: re-orchestrate remaining work
        # from the actual laid/stored state, reusing entrances and storage.
        targets = self.fx.changeover_payload()["targets"]
        status, replanned = self.svc.changeovers.replan(oid, {"targets": targets, "note": "核对后续办"})
        self.assertEqual(status, 200, replanned)
        self.assertTrue(replanned["replanned"])
        view = replanned["order"]
        self.assertEqual(view["plan_version"], 2)
        # Old pending S03..S08 are superseded; the old S04 id must be refused.
        with self.assertRaises(ChangeoverError) as ctx:
            self.svc.changeovers.confirm_step(oid, steps[3]["step_id"], {})
        self.assertEqual(ctx.exception.body["code"], "step_superseded")

        new_steps = [s for s in view["steps"] if s["version"] == 2 and s["status"] == "pending"]
        kinds = sorted((s["kind"], s["piece_id"]) for s in new_steps)
        # M1/M3 are already in storage -> relay lays; M2 still laid -> remove+store
        # then lay; X1 exits; N1 enters.
        self.assertIn(("lay_storage", "CO-M1"), kinds)
        self.assertIn(("lay_storage", "CO-M3"), kinds)
        self.assertIn(("remove_store", "CO-M2"), kinds)
        self.assertIn(("lay_storage", "CO-M2"), kinds)
        self.assertIn(("remove_out", "CO-X1"), kinds)
        self.assertIn(("lay_incoming", "CO-N1"), kinds)

        for step in sorted(new_steps, key=lambda s: s["seq"]):
            status, conf = self.svc.changeovers.confirm_step(oid, step["step_id"], {})
            self.assertEqual(status, 200, conf)
        final = self.svc.changeovers.get_order_view(oid)
        self.assertEqual(final["status"], "completed")
        self.assertTrue(final["completion"]["ok"])
        laid = {r["piece_id"] for r in self.svc.conn.execute(
            "SELECT piece_id FROM placement_states WHERE state='laid'").fetchall()}
        self.assertEqual(laid, {"CO-K1", "CO-M1", "CO-M2", "CO-M3", "CO-N1"})

    def test_mid_order_defect_blocks_lay_but_keeps_progress(self) -> None:
        _, created = self.svc.changeovers.create_order(self.fx.changeover_payload())
        oid = created["order"]["order_id"]
        steps = created["order"]["steps"]
        # Confirm through S07; the final S08 lays the incoming CO-N1.
        for step in steps[:7]:
            status, conf = self.svc.changeovers.confirm_step(oid, step["step_id"], {})
            self.assertEqual(status, 200, conf)
        # A defect report arrives for the incoming piece before its lay.
        self.svc.report_defect({"piece_id": "CO-N1", "reason": "边角缺损", "operator": "巡检"})
        with self.assertRaises(ChangeoverError) as ctx:
            self.svc.changeovers.confirm_step(oid, steps[7]["step_id"], {})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.body["code"], "piece_defective")
        view = self.svc.changeovers.get_order_view(oid)
        self.assertEqual(view["status"], "in_progress")
        self.assertEqual(view["progress"]["current_step_id"], steps[7]["step_id"])
        n1 = self.svc.conn.execute(
            "SELECT state FROM placement_states WHERE piece_id='CO-N1'").fetchone()
        self.assertIsNone(n1)  # the blocked lay wrote no ledger record


class MissingHandoverTests(unittest.TestCase):
    def test_incoming_without_receipt_is_blocked(self) -> None:
        temp = tempfile.TemporaryDirectory()
        svc = InstallService(str(Path(temp.name) / "install.sqlite3"))
        try:
            fx = build_demo()
            for mid in ("A", "B"):
                pieces = [{"piece_id": pid, "maker_id": mid, "condition": "ok",
                           "template": fx.templates[pid]}
                          for pid, m in fx.maker_of.items() if m == mid]
                svc.conn.execute("INSERT INTO catalog_cache(maker_id,catalog_json) VALUES(?,?)",
                                 (mid, json.dumps({"pieces": pieces})))
            for i, ap in enumerate(fx.initial, start=1):
                placed = expand_placement(
                    placement_id=f"P{i}", piece={"piece_id": ap.piece_id},
                    template=fx.templates[ap.piece_id], transform=ap.transform,
                    anchor=ap.anchor).to_dict()
                svc.conn.execute(
                    "INSERT INTO placement_states(piece_id,maker_id,placement_id,plan_id,template_id,"
                    "state,placement_json,laid_at,updated_at) VALUES(?,?,?, 'P',?, 'laid',?,'t',datetime('now'))",
                    (ap.piece_id, fx.maker_of[ap.piece_id], placed["placement_id"],
                     f"T-{ap.piece_id}", json.dumps(placed)))
            svc.conn.commit()
            _status, preview = svc.changeovers.preview(fx.changeover_payload())
            plan = preview["plan"]
            codes = [b["code"] for b in plan["blockers"]]
            self.assertIn("incoming_handover_missing", codes)
            self.assertFalse(plan["feasible"])
        finally:
            svc.close()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
