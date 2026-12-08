"""Service-level tests for recall cases (追缴办理)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from paper_carpet.http_common import HttpError
from paper_carpet.install_server import InstallService
from paper_carpet.maker_server import MakerService
from paper_carpet.remanufacture import normalize_snapshot
from paper_carpet.scenario_data import pieces_for_studio, studio_a_templates


def _l_template() -> dict:
    return next(t for t in studio_a_templates() if t["id"] == "T-A-L")


class MakerRecallCaseTests(unittest.TestCase):
    """开案追溯、开案后限制、隔离登记与结案条件（制作站侧）。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "maker.sqlite3"
        self.service = MakerService(str(self.db), "A", "追缴测试站")
        for template in studio_a_templates():
            self.service.register_template(template)
        for piece in pieces_for_studio("A"):
            self.service.register_piece(piece)
        snapshot = normalize_snapshot({
            "cells": _l_template()["shape"],
            "edge_colors": _l_template()["edge_colors"]})
        self.snapshot = snapshot
        self.service.accept_return({
            "return_id": "RET-1", "removal_event_id": "REM-1",
            "piece_id": "A-L-01", "maker_id": "A", "physical_snapshot": snapshot})
        # (0,0) -> RM-1 (mono, stays in stock); (1,0) scrapped; (0,1) left available.
        self.service.register_remake({
            "job_id": "JOB-1",
            "inputs": [{"kind": "block", "block_id": "b1", "return_id": "RET-1",
                        "cells": [[0, 0]]}],
            "outputs": [{"piece_id": "A-RM-1", "template_id": "T-RM-1",
                         "blocks": [{"block_id": "b1", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "N", "color": "cut-n"},
                             {"cell": [0, 0], "side": "E", "color": "cut-e"}]}],
            "scrap_cells": [{"return_id": "RET-1", "cells": [[1, 0]]}],
        })
        self.case_payload = {
            "case_id": "RC-1", "return_id": "RET-1",
            "cells": [[0, 0], [1, 0], [0, 1]],
            "reason": "返库纸毯三格压错图案", "operator": "质检-周",
        }

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def open_case(self) -> dict:
        return self.service.open_recall_case(self.case_payload)

    def test_open_case_traces_every_cell_to_current_whereabouts(self) -> None:
        result = self.open_case()
        self.assertFalse(result["idempotent"])
        case = result["case"]
        items = {i["item_key"]: i for i in case["items"]}
        # 转入后继实片的格整片追缴；可裁返库格追缴到格；报废格凭台账交代。
        self.assertEqual(items["piece:A-RM-1"]["status"], "pending")
        self.assertEqual(items["piece:A-RM-1"]["holder"], "maker_inventory")
        self.assertEqual(items["return_cell:RET-1:0,1"]["status"], "pending")
        self.assertEqual(items["scrap:return:RET-1:1,0"]["status"], "scrapped_history")
        # 已耗用的格不再派给历史父片（返库格 (0,0)/(1,0) 不是追缴条目）。
        self.assertNotIn("return_cell:RET-1:0,0", items)
        self.assertNotIn("return_cell:RET-1:1,0", items)
        todos = {t["item_key"] for t in case["todos"]}
        self.assertEqual(todos, {"piece:A-RM-1", "return_cell:RET-1:0,1"})
        # 同一格的去向路径可核对。
        trace00 = case["trace"]["0,0"]
        self.assertEqual([s["step"] for s in trace00],
                         ["return_cell", "remake_consume", "piece"])
        self.assertEqual(trace00[1]["job_id"], "JOB-1")
        self.assertEqual(trace00[2]["piece_id"], "A-RM-1")
        self.assertEqual(case["coverage"]["install_status"], "unconfirmed")
        self.assertFalse(case["closable"]["ok"])

    def test_open_case_idempotent_and_content_conflict(self) -> None:
        first = self.open_case()
        again = self.service.open_recall_case(self.case_payload)
        self.assertTrue(again["idempotent"])
        self.assertEqual(len(again["case"]["items"]), len(first["case"]["items"]))
        changed = dict(self.case_payload, cells=[[0, 0]])
        with self.assertRaises(HttpError) as ctx:
            self.service.open_recall_case(changed)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.body["code"], "idempotency_conflict")

    def test_open_case_rejects_unknown_return_and_cell(self) -> None:
        with self.assertRaises(HttpError) as ctx:
            self.service.open_recall_case({**self.case_payload, "case_id": "RC-X",
                                           "return_id": "RET-NONE"})
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(HttpError) as ctx:
            self.service.open_recall_case({**self.case_payload, "case_id": "RC-Y",
                                           "cells": [[9, 9]]})
        self.assertEqual(ctx.exception.status, 400)

    def test_open_case_blocks_bind_handoff_and_remake_of_involved_material(self) -> None:
        self.open_case()
        with self.assertRaises(HttpError) as ctx:
            self.service.bind_claim({"claim_id": "C-BLOCK", "target": "t",
                                     "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        with self.assertRaises(HttpError) as ctx:
            self.service.record_handoff({
                "claim_id": "C-BLOCK", "target": "t", "piece_ids": ["A-RM-1"],
                "receipt_token": "tok"})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake({
                "job_id": "JOB-BLOCKED",
                "inputs": [{"kind": "block", "block_id": "x", "return_id": "RET-1",
                            "cells": [[0, 1]]}],
                "outputs": [{"piece_id": "A-RM-X", "template_id": "T-RM-X",
                             "blocks": [{"block_id": "x", "anchor": [0, 0]}],
                             "cut_edges": [
                                 {"cell": [0, 0], "side": "N", "color": "c"},
                                 {"cell": [0, 0], "side": "S", "color": "c"},
                                 {"cell": [0, 0], "side": "E", "color": "c"},
                                 {"cell": [0, 0], "side": "W", "color": "c"}]}]})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake({
                "job_id": "JOB-BLOCKED-2",
                "inputs": [{"kind": "whole_piece", "piece_id": "A-RM-1"}],
                "outputs": [{"piece_id": "A-RM-Y", "template_id": "T-RM-Y",
                             "blocks": [{"block_id": "whole-0", "anchor": [0, 0]}]}]})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        # 未涉及的材料仍按原流程办理。
        receipt = self.service.bind_claim({"claim_id": "C-SPARE", "target": "t",
                                           "piece_ids": ["A-L-02"], "receipt_token": "tok2"})
        self.assertEqual(receipt["piece_ids"], ["A-L-02"])

    def test_maker_isolation_idempotent_and_permanent(self) -> None:
        self.open_case()
        iso = self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-1",
            "item": {"kind": "piece", "piece_id": "A-RM-1"},
            "operator": "仓库-赵"})
        self.assertFalse(iso["idempotent"])
        self.assertEqual(self.service.get_piece("A-RM-1")["status"], "isolated")
        replay = self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-1",
            "item": {"kind": "piece", "piece_id": "A-RM-1"}})
        self.assertTrue(replay["idempotent"])
        # 同一 isolation_id 不能改派另一条目；已隔离条目不能重复隔离。
        with self.assertRaises(HttpError) as ctx:
            self.service.register_maker_isolation("RC-1", {
                "isolation_id": "ISO-1",
                "item": {"kind": "return_cell", "return_id": "RET-1", "cell": [0, 1]}})
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(HttpError) as ctx:
            self.service.register_maker_isolation("RC-1", {
                "isolation_id": "ISO-2",
                "item": {"kind": "piece", "piece_id": "A-RM-1"}})
        self.assertEqual(ctx.exception.body["code"], "already_isolated")
        # 隔离材料永久退出领用与再制。
        with self.assertRaises(HttpError):
            self.service.bind_claim({"claim_id": "C-LATE", "target": "t",
                                     "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-3",
            "item": {"kind": "return_cell", "return_id": "RET-1", "cell": [0, 1]}})
        stock = self.service.get_return("RET-1")
        cell_states = {tuple(c["cell"]): c["state"] for c in stock["cells"]}
        self.assertEqual(cell_states[(0, 1)], "isolated")
        with self.assertRaises(HttpError):
            self.service.register_remake({
                "job_id": "JOB-AFTER-ISO",
                "inputs": [{"kind": "block", "block_id": "x", "return_id": "RET-1",
                            "cells": [[0, 1]]}],
                "outputs": [{"piece_id": "A-RM-Z", "template_id": "T-RM-Z",
                             "blocks": [{"block_id": "x", "anchor": [0, 0]}],
                             "cut_edges": [
                                 {"cell": [0, 0], "side": "N", "color": "c"},
                                 {"cell": [0, 0], "side": "S", "color": "c"},
                                 {"cell": [0, 0], "side": "E", "color": "c"},
                                 {"cell": [0, 0], "side": "W", "color": "c"}]}]})
        case = self.service.get_recall_case("RC-1")
        self.assertEqual(case["todos"], [])
        self.assertEqual(len(case["credentials"]["isolations"]), 2)
        self.assertEqual(len(case["credentials"]["scrap_records"]), 1)

    def test_close_requires_install_confirmation_then_succeeds(self) -> None:
        self.open_case()
        self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-1", "item": {"kind": "piece", "piece_id": "A-RM-1"}})
        self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-2",
            "item": {"kind": "return_cell", "return_id": "RET-1", "cell": [0, 1]}})
        # 制作站账面已无待办，但安装台尚未确认覆盖：必须显示覆盖未确认且不能结案。
        case = self.service.get_recall_case("RC-1")
        self.assertEqual(case["todos"], [])
        self.assertEqual(case["coverage"]["install_status"], "unconfirmed")
        status, body = self.service.close_recall_case("RC-1", {})
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "recall_not_closable")
        self.assertEqual([b["code"] for b in body["blockers"]], ["install_not_confirmed"])
        ack = self.service.receive_install_ack("RC-1", {"status": "confirmed",
                                                        "confirmed_at": "2026-12-08T10:00:00"})
        self.assertFalse(ack["idempotent"])
        again = self.service.receive_install_ack("RC-1", {"status": "confirmed"})
        self.assertTrue(again["idempotent"])
        status, body = self.service.close_recall_case("RC-1", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["case"]["status"], "closed")
        status, body = self.service.close_recall_case("RC-1", {})
        self.assertEqual(status, 200)
        self.assertTrue(body["idempotent"])

    def test_case_survives_process_restart(self) -> None:
        self.open_case()
        self.service.register_maker_isolation("RC-1", {
            "isolation_id": "ISO-1", "item": {"kind": "piece", "piece_id": "A-RM-1"}})
        self.service.close()
        restarted = MakerService(str(self.db), "A", "追缴测试站")
        try:
            case = restarted.get_recall_case("RC-1")
            self.assertEqual(case["status"], "open")
            items = {i["item_key"]: i for i in case["items"]}
            self.assertEqual(items["piece:A-RM-1"]["status"], "isolated")
            self.assertEqual(items["return_cell:RET-1:0,1"]["status"], "pending")
            self.assertEqual(len(case["credentials"]["isolations"]), 1)
            replay = restarted.register_maker_isolation("RC-1", {
                "isolation_id": "ISO-1", "item": {"kind": "piece", "piece_id": "A-RM-1"}})
            self.assertTrue(replay["idempotent"])
        finally:
            restarted.close()
        self.service = MakerService(str(self.db), "A", "追缴测试站")

    def test_handed_over_piece_isolated_only_at_holding_end(self) -> None:
        # RM-1 先绑定并移交，再开案：条目持有端为安装台，本站不能登记隔离。
        self.service.bind_claim({"claim_id": "C-1", "target": "领取人",
                                 "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.service.record_handoff({"claim_id": "C-1", "target": "领取人",
                                     "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.open_case()
        case = self.service.get_recall_case("RC-1")
        items = {i["item_key"]: i for i in case["items"]}
        self.assertEqual(items["piece:A-RM-1"]["holder"], "install")
        self.assertEqual(len(case["handovers_pending"]), 1)
        with self.assertRaises(HttpError) as ctx:
            self.service.register_maker_isolation("RC-1", {
                "isolation_id": "ISO-LOCAL",
                "item": {"kind": "piece", "piece_id": "A-RM-1"}})
        self.assertEqual(ctx.exception.body["code"], "not_held_here")
        # 安装台核实后登记，隔离凭据同步回制作站。
        result = self.service.ingest_install_isolation({
            "isolation_id": "ISO-REMOTE", "case_id": "RC-1", "maker_id": "A",
            "piece_id": "A-RM-1", "operator": "安装台-王"})
        self.assertFalse(result["idempotent"])
        self.assertEqual(self.service.get_piece("A-RM-1")["status"], "isolated")
        replay = self.service.ingest_install_isolation({
            "isolation_id": "ISO-REMOTE", "case_id": "RC-1", "maker_id": "A",
            "piece_id": "A-RM-1"})
        self.assertTrue(replay["idempotent"])

    def test_return_of_involved_piece_moves_item_to_received_cells(self) -> None:
        # RM-1 移交后又实际返库：按制作站实际收下的返库格继续跟踪。
        self.service.bind_claim({"claim_id": "C-1", "target": "领取人",
                                 "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.service.record_handoff({"claim_id": "C-1", "target": "领取人",
                                     "piece_ids": ["A-RM-1"], "receipt_token": "tok"})
        self.open_case()
        rm1_snapshot = normalize_snapshot({
            "cells": [[0, 0]],
            "edge_colors": [
                {"cell": [0, 0], "side": "S", "color": "border-indigo"},
                {"cell": [0, 0], "side": "W", "color": "border-indigo"},
                {"cell": [0, 0], "side": "N", "color": "cut-n"},
                {"cell": [0, 0], "side": "E", "color": "cut-e"}],
            "allowed_transforms": ["identity", "rotate90", "rotate180", "rotate270"]})
        result = self.service.accept_return({
            "return_id": "RET-2", "removal_event_id": "REM-2",
            "piece_id": "A-RM-1", "maker_id": "A", "physical_snapshot": rm1_snapshot})
        self.assertTrue(result["recall_updates"])
        case = self.service.get_recall_case("RC-1")
        items = {i["item_key"]: i for i in case["items"]}
        self.assertEqual(items["piece:A-RM-1"]["status"], "moved")
        self.assertEqual(items["return_cell:RET-2:0,0"]["status"], "pending")
        self.assertEqual(items["return_cell:RET-2:0,0"]["holder"], "maker_return_stock")
        self.assertEqual(case["case_version"], 2)

    def test_returned_remade_piece_cannot_be_whole_piece_input(self) -> None:
        rm1_snapshot = normalize_snapshot({
            "cells": [[0, 0]],
            "edge_colors": [
                {"cell": [0, 0], "side": "S", "color": "border-indigo"},
                {"cell": [0, 0], "side": "W", "color": "border-indigo"},
                {"cell": [0, 0], "side": "N", "color": "cut-n"},
                {"cell": [0, 0], "side": "E", "color": "cut-e"}],
            "allowed_transforms": ["identity", "rotate90", "rotate180", "rotate270"]})
        self.service.accept_return({
            "return_id": "RET-2", "removal_event_id": "REM-2",
            "piece_id": "A-RM-1", "maker_id": "A", "physical_snapshot": rm1_snapshot})
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake({
                "job_id": "JOB-DOUBLE",
                "inputs": [{"kind": "whole_piece", "piece_id": "A-RM-1"}],
                "outputs": [{"piece_id": "A-RM-D", "template_id": "T-RM-D",
                             "blocks": [{"block_id": "whole-0", "anchor": [0, 0]}]}]})
        self.assertEqual(ctx.exception.body["code"], "input_not_remade_stock")


class InstallRecallCaseTests(unittest.TestCase):
    """安装台侧：接收/确认案件、暂停受影响片、隔离登记的前置条件。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "install.sqlite3"
        # Port 9 (discard) is unreachable: ack/isolation pushes stay pending.
        self.service = InstallService(str(self.db), ["A=http://127.0.0.1:9"])
        self.case_payload = {
            "schema": "paper-carpet-recall-case/v1",
            "case_id": "RC-1", "maker_id": "A", "maker_name": "测试站",
            "reason": "压错图案", "case_version": 1, "case_status": "open",
            "origin": {"return_id": "RET-1", "cells": [[0, 0]]},
            "affected_pieces": [{"piece_id": "A-RM-1", "holder": "install",
                                 "source_cells": []}],
            "affected_returns": [], "isolated_piece_ids": [], "scrap_records": [],
        }

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def _insert_plan(self, piece_id: str) -> None:
        import json as _json
        self.service.conn.execute(
            "INSERT INTO plans(plan_id, zone_id, zone_version, claim_ids_json, status, "
            "complete, result_json) VALUES(?,?,?,?,?,?,?)",
            ("PLAN-1", "z", 1, "[]", "complete", 1,
             _json.dumps({"placements": [{
                 "placement_id": "PLAN-1-N1", "piece_id": piece_id, "maker_id": "A",
                 "template_id": "T", "transform": "identity", "anchor": [0, 0],
                 "cells": [[0, 0]], "segment_colors": {}}]})))
        self.service.conn.commit()

    def test_ingest_is_idempotent_and_version_ordered(self) -> None:
        first = self.service.ingest_recall_case(self.case_payload)
        self.assertFalse(first["idempotent"])
        self.assertEqual(first["install_status"], "received")
        again = self.service.ingest_recall_case(self.case_payload)
        self.assertTrue(again["idempotent"])
        newer = self.service.ingest_recall_case({**self.case_payload, "case_version": 2})
        self.assertFalse(newer["idempotent"])
        self.assertEqual(newer["case_version"], 2)
        stale = self.service.ingest_recall_case(self.case_payload)
        self.assertTrue(stale["idempotent"])
        self.assertEqual(stale["case_version"], 2)

    def test_ingest_rejects_unconfigured_maker(self) -> None:
        with self.assertRaises(HttpError) as ctx:
            self.service.ingest_recall_case({**self.case_payload, "maker_id": "Z"})
        self.assertEqual(ctx.exception.status, 409)

    def test_received_case_pauses_lay_and_claim(self) -> None:
        self.service.ingest_recall_case(self.case_payload)
        self._insert_plan("A-RM-1")
        with self.assertRaises(HttpError) as ctx:
            self.service.record_lay({"plan_id": "PLAN-1", "placement_id": "PLAN-1-N1"})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        with self.assertRaises(HttpError) as ctx:
            self.service.create_claim({"claim_id": "C-1", "target": "t",
                                       "items": [{"maker_id": "A", "piece_id": "A-RM-1"}]})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")

    def test_confirm_blocks_new_normal_return_but_allows_prior_ones(self) -> None:
        import json as _json
        self.service.ingest_recall_case(self.case_payload)
        # A removed piece with no return yet.
        self.service.conn.execute(
            "INSERT INTO placement_states(piece_id, maker_id, placement_id, state, "
            "placement_json) VALUES('A-RM-1', 'A', 'P1', 'removed', ?)",
            (_json.dumps({"piece_id": "A-RM-1", "cells": [[0, 0]]}),))
        self.service.conn.commit()
        # Before confirmation a new normal return is still allowed (stays pending
        # because the maker is unreachable here).
        status, body = self.service.create_return({"return_id": "RET-X",
                                                   "piece_id": "A-RM-1"})
        self.assertEqual(status, 502)
        self.assertEqual(body["status"], "pending")
        confirm = self.service.confirm_recall_case("RC-1", {"operator": "台长"})
        self.assertFalse(confirm["idempotent"])
        self.assertEqual(confirm["ack"], "pending")  # maker unreachable
        again = self.service.confirm_recall_case("RC-1", {"operator": "台长"})
        self.assertTrue(again["idempotent"])
        # After confirmation a brand-new normal return for an affected piece is refused.
        self.service.conn.execute(
            "INSERT INTO placement_states(piece_id, maker_id, placement_id, state, "
            "placement_json) VALUES('A-RM-9', 'A', 'P9', 'removed', ?)",
            (_json.dumps({"piece_id": "A-RM-9", "cells": [[0, 0]]}),))
        self.service.conn.execute(
            "UPDATE install_recall_cases SET payload_json=? WHERE case_id='RC-1'",
            (_json.dumps({**self.case_payload,
                          "affected_pieces": [{"piece_id": "A-RM-1", "holder": "install",
                                               "source_cells": []},
                                              {"piece_id": "A-RM-9", "holder": "install",
                                               "source_cells": []}]}),))
        self.service.conn.commit()
        with self.assertRaises(HttpError) as ctx:
            self.service.create_return({"return_id": "RET-Y", "piece_id": "A-RM-9"})
        self.assertEqual(ctx.exception.body["code"], "recall_hold")
        # The previously started return can still be delivered (retries as pending).
        status, body = self.service.sync_return("RET-X")
        self.assertEqual(status, 502)
        self.assertEqual(body["status"], "pending")

    def test_install_isolation_requires_removed_piece_and_clear_handover(self) -> None:
        import json as _json
        self.service.ingest_recall_case(self.case_payload)
        self.service.conn.execute(
            "INSERT INTO placement_states(piece_id, maker_id, placement_id, state, "
            "placement_json) VALUES('A-RM-1', 'A', 'P1', 'laid', ?)",
            (_json.dumps({"piece_id": "A-RM-1", "cells": [[0, 0]]}),))
        self.service.conn.commit()
        with self.assertRaises(HttpError) as ctx:
            self.service.register_install_isolation("RC-1", {
                "isolation_id": "ISO-1", "piece_id": "A-RM-1"})
        self.assertEqual(ctx.exception.body["code"], "piece_still_laid")
        self.service.conn.execute(
            "UPDATE placement_states SET state='removed' WHERE piece_id='A-RM-1'")
        self.service.conn.execute(
            "INSERT INTO return_handoffs(return_id, removal_event_id, maker_id, piece_id, "
            "target_maker_id, physical_snapshot_json, status, occurred_at) "
            "VALUES('RET-P', 'REM-1', 'A', 'A-RM-1', 'A', '{}', 'pending', 'now')")
        self.service.conn.commit()
        with self.assertRaises(HttpError) as ctx:
            self.service.register_install_isolation("RC-1", {
                "isolation_id": "ISO-1", "piece_id": "A-RM-1"})
        self.assertEqual(ctx.exception.body["code"], "handover_unclear")
        self.service.conn.execute("DELETE FROM return_handoffs WHERE return_id='RET-P'")
        self.service.conn.commit()
        result = self.service.register_install_isolation("RC-1", {
            "isolation_id": "ISO-1", "piece_id": "A-RM-1", "operator": "台-王"})
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["sync"], "pending")  # maker unreachable
        replay = self.service.register_install_isolation("RC-1", {
            "isolation_id": "ISO-1", "piece_id": "A-RM-1"})
        self.assertTrue(replay["idempotent"])
        with self.assertRaises(HttpError) as ctx:
            self.service.register_install_isolation("RC-1", {
                "isolation_id": "ISO-2", "piece_id": "A-RM-1"})
        self.assertEqual(ctx.exception.body["code"], "already_isolated")
        with self.assertRaises(HttpError) as ctx:
            self.service.register_install_isolation("RC-1", {
                "isolation_id": "ISO-3", "piece_id": "A-OTHER"})
        self.assertEqual(ctx.exception.body["code"], "recall_not_affected")


if __name__ == "__main__":
    unittest.main()
