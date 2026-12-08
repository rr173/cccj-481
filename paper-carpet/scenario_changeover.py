#!/usr/bin/env python3
"""Real HTTP end-to-end scenario for the changeover work order (换场工单).

It starts two maker stations and one installation table as real subprocesses
with independent SQLite files, registers a purpose-built 5×3 paper-carpet
puzzle, lays the old exhibition through the existing solve/claim/handoff/lay
flow, and then drives a persistent changeover order:

  Part A  the target static arrangement is valid, but the handler's manually
          chosen storage position for CO-M1 makes the joint packing/sequence
          impossible -> the API returns a checkable storage_packing_deadlock
          and no order / ledger change is persisted.
  Part B  the system-jointed order is published (8 one-piece steps with route
          witnesses and storage slots); out-of-order and ordinary lay/remove/
          return calls are rejected by the order constraints; after three
          confirmed steps the installation process is killed and restarted on
          the same database; the order resumes at its current step, duplicate
          confirmations stay idempotent, and the order runs to completion.

Run:  python3 -u scenario_changeover.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from paper_carpet.http_common import HttpError, http_request  # noqa: E402
from paper_carpet.changeover_data import build_demo, initial_placement_expectations  # noqa: E402

PASS_COUNT = 0
FAIL_COUNT = 0
FAILURES: list[str] = []


def check(condition: bool, label: str, detail: Any = None) -> bool:
    global PASS_COUNT, FAIL_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  ✅ PASS {label}")
        return True
    FAIL_COUNT += 1
    FAILURES.append(label)
    print(f"  ❌ FAIL {label}")
    if detail is not None:
        print("     " + json.dumps(detail, ensure_ascii=False, default=str)[:1600])
    return False


def section(title: str) -> None:
    print(f"\n{'='*82}\n{title}\n{'='*82}", flush=True)


def request(method: str, url: str, payload: dict[str, Any] | None = None,
             timeout: float = 15.0) -> tuple[int, Any, str | None]:
    try:
        status, body = http_request(method, url, payload, timeout=timeout)
        return status, body, None
    except HttpError as exc:
        return exc.status, exc.body if exc.body is not None else {"error": str(exc)}, str(exc)
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": f"{type(exc).__name__}: {exc}"}, str(exc)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@dataclass
class Node:
    name: str
    args: list[str]
    base_url: str
    log_path: Path
    module: str
    proc: subprocess.Popen[bytes] | None = None
    log_file: Any = None

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_path.open("ab")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        command = [sys.executable, "-u", "-m", f"paper_carpet.{self.module}", *self.args]
        self.proc = subprocess.Popen(command, cwd=str(ROOT), env=env,
                                    stdout=self.log_file, stderr=subprocess.STDOUT)
        self.wait_health()

    def wait_health(self, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        last = "not started"
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                tail = self.log_path.read_text(errors="replace")[-3000:] if self.log_path.exists() else ""
                raise RuntimeError(f"{self.name} exited early code={self.proc.returncode}\n{tail}")
            status, body, _ = request("GET", f"{self.base_url}/health", timeout=1.5)
            if status == 200 and isinstance(body, dict) and body.get("ok"):
                return
            last = str(body)
            time.sleep(0.25)
        raise RuntimeError(f"{self.name} did not become healthy: {last}; see {self.log_path}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        self.proc = None

    def restart(self) -> None:
        self.stop()
        time.sleep(0.5)
        self.start()


def post(base: str, path: str, payload: dict[str, Any], **kw: Any) -> tuple[int, dict[str, Any]]:
    status, body, error = request("POST", base + path, payload, **kw)
    if not isinstance(body, dict):
        body = {"error": error or body}
    return status, body


def get(base: str, path: str) -> tuple[int, dict[str, Any]]:
    status, body, _ = request("GET", base + path)
    if not isinstance(body, dict):
        body = {"error": body}
    return status, body


def error_code(body: dict[str, Any]) -> str | None:
    """Extract the machine code from either a direct 409 body or HttpError wrap."""
    inner = error_body(body)
    if isinstance(inner, dict) and inner.get("code"):
        return str(inner["code"])
    if isinstance(body, dict) and body.get("code"):
        return str(body["code"])
    if isinstance(body, dict) and isinstance(body.get("blockers"), list) and body["blockers"]:
        return str(body["blockers"][0].get("code"))
    return None


def error_body(body: dict[str, Any]) -> dict[str, Any]:
    """Return the machine-readable blocker dict inside an error response."""
    if isinstance(body, dict):
        inner = body.get("body")
        if isinstance(inner, dict) and inner.get("code"):
            return inner
        if body.get("code"):
            return body
        if isinstance(body.get("blockers"), list) and body["blockers"]:
            return body["blockers"][0]
    return {}


def main() -> int:
    fx = build_demo()
    run_dir = ROOT / "data" / "changeover-runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    port_a, port_b, port_i = free_port(), free_port(), free_port()
    url_a, url_b, url_i = f"http://127.0.0.1:{port_a}", f"http://127.0.0.1:{port_b}", f"http://127.0.0.1:{port_i}"
    db_a, db_b, db_i = run_dir / "maker-a.sqlite3", run_dir / "maker-b.sqlite3", run_dir / "install.sqlite3"

    node_a = Node("maker-A", ["--db", str(db_a), "--port", str(port_a), "--studio-id", "A",
                              "--name", "一号制作站·换场纹样", "--install-url", url_i],
                  url_a, run_dir / "maker-a.log", "maker_server")
    node_b = Node("maker-B", ["--db", str(db_b), "--port", str(port_b), "--studio-id", "B",
                              "--name", "二号制作站·换场裁片", "--install-url", url_i],
                  url_b, run_dir / "maker-b.log", "maker_server")
    node_i = Node("install", ["--db", str(db_i), "--port", str(port_i),
                              "--maker", f"A={url_a}", "--maker", f"B={url_b}"],
                  url_i, run_dir / "install.log", "install_server")
    nodes = [node_a, node_b, node_i]
    print(f"Run directory: {run_dir}")
    print(f"Maker A: {url_a}  db={db_a}")
    print(f"Maker B: {url_b}  db={db_b}")
    print(f"Install: {url_i}  db={db_i}")

    try:
        section("1. 启动三个真实 HTTP/SQLite 进程并登记换场专用模板与实片")
        for node in nodes:
            node.start()
        check(get(url_i, "/health")[0] == 200, "安装台 /health 正常")
        for mid, url in (("A", url_a), ("B", url_b)):
            tpls = [fx.templates[p["piece_id"]] for p in fx.pieces_by_maker[mid]]
            for tpl in tpls:
                st, body = post(url, "/api/templates", tpl)
                check(st == 201 and body.get("template", {}).get("id") == tpl["id"],
                      f"制作站 {mid} 登记模板 {tpl['id']}", body.get("error"))
            for piece in fx.pieces_by_maker[mid]:
                st, body = post(url, "/api/pieces", piece)
                check(st == 201 and body.get("piece", {}).get("piece_id") == piece["piece_id"],
                      f"制作站 {mid} 登记实片 {piece['piece_id']}", body.get("error"))

        section("2. 登记旧展分区并通过既有求解/领用/移交/铺设流程建立实际已铺起点")
        st, body = post(url_i, "/api/zones", fx.old_zone)
        check(st == 200 and body["zone"]["zone_id"] == "co-old-hall", "登记旧展目标分区 co-old-hall", body)

        st, solved = post(url_i, "/api/plans/solve", {
            "zone_id": fx.old_zone["zone_id"], "exclude_piece_ids": ["CO-N1"]})
        plan = solved.get("plan", {})
        check(st == 200 and plan.get("complete") is True, "旧展配置求解完整覆盖", plan.get("conflicts"))
        plan_id = solved.get("plan_id")
        pmap = {p["piece_id"]: p for p in plan.get("new_placements", [])}
        expectations = initial_placement_expectations(fx)
        geometry_ok = True
        for pid, exp in expectations.items():
            got = pmap.get(pid)
            if not got or got["transform"] != exp["transform"] or got["anchor"] != exp["anchor"] \
                    or set(map(tuple, got["cells"])) != set(map(tuple, exp["cells"])):
                geometry_ok = False
                print("   mismatch", pid, got, exp)
        check(geometry_ok and set(pmap) == set(fx.initial_piece_ids),
              "求解出的旧展五片落位/朝向与设计的拆除链完全一致",
              {"selected": sorted(pmap)})

        st, claim = post(url_i, "/api/claims", {
            "claim_id": "C-CO-INIT", "target": "换场工单-旧展五片", "plan_id": plan_id})
        check(st == 201 and claim.get("ok") is True and len(claim.get("maker_receipts", [])) == 2,
              "为旧展五片创建领用单 C-CO-INIT 并绑定 A/B", claim.get("binding_errors"))

        for receipt in claim["maker_receipts"]:
            base = url_a if receipt["maker_id"] == "A" else url_b
            hp = dict(receipt)
            hp.update({"occurred_at": "2026-12-08T09:20:00", "source": "maker_console",
                       "operator": "制作站交接员"})
            st, handoff = post(base, "/api/handoffs", hp)
            check(st == 201 and handoff.get("handoff_receipt", {}).get("piece_ids"),
                  f"制作站 {receipt['maker_id']} 记录旧展实片实际移交")
            hr = handoff["handoff_receipt"]
            st, ingested = post(url_i, "/api/receipts/ingest", hr)
            check(st == 200 and ingested.get("ok") is True,
                  f"安装台摄入 {receipt['maker_id']} 移交回执（可核对实物移交）")

        for pid in fx.initial_piece_ids:
            placement = pmap[pid]
            st, laid = post(url_i, "/api/install/lay", {
                "plan_id": plan_id, "placement_id": placement["placement_id"],
                "operator": "安装台-王工", "occurred_at": "2026-12-08T09:40:00"})
            check(st == 201 and laid.get("piece_id") == pid, f"台端登记实际铺设旧展片 {pid}", laid)
        installed_now = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(installed_now == set(fx.initial_piece_ids),
              "换场起点=台账中五张实际已铺片（CO-K1/M1/M2/M3/X1）", sorted(installed_now))

        section("3. 新进场片 CO-N1：先在制作站移交并让安装台持有可核对回执")
        st, claim_n1 = post(url_i, "/api/claims", {
            "claim_id": "C-CO-N1", "target": "换场新进场 CO-N1",
            "items": [{"maker_id": "A", "piece_id": "CO-N1"}]})
        check(st == 201 and claim_n1.get("ok") is True
              and claim_n1["maker_receipts"][0]["piece_ids"] == ["CO-N1"],
              "为新片 CO-N1 建立领用并绑定 A 站", claim_n1.get("binding_errors"))
        st, handoff_n1 = post(url_a, "/api/handoffs", dict(
            claim_n1["maker_receipts"][0], occurred_at="2026-12-08T10:05:00",
            source="maker_console", operator="A站交接员"))
        check(st == 201, "A 站记录 CO-N1 实际移交")
        st, ing_n1 = post(url_i, "/api/receipts/ingest", handoff_n1["handoff_receipt"])
        check(st == 200 and ing_n1.get("ok") is True,
              "安装台摄入 CO-N1 移交回执", ing_n1)

        section("4. 演示 A：静态目标布置成立，但经办人选错暂存位置 → 完整次序无解")
        wrong_payload = fx.changeover_payload(storage_assignments=fx.wrong_pin, order_id="CO-WRONG-TRY")
        st, preview_wrong = post(url_i, "/api/changeovers/plan", wrong_payload)
        pw = preview_wrong.get("plan", {})
        wrong_codes = [b.get("code") for b in pw.get("blockers", [])]
        check(st == 200 and preview_wrong.get("feasible") is False,
              "干跑编排：错误暂存选位下 feasible=false", wrong_codes)
        check("storage_packing_deadlock" in wrong_codes,
              "受阻原因是可核对的 storage_packing_deadlock（指定 L 位 @[0,2] 后 2×4 暂存格无法容纳另两片）",
              [b.get("message") for b in pw.get("blockers", []) if b.get("code") == "storage_packing_deadlock"])
        rule_codes = [c for c in wrong_codes if c in {
            "outer_frame_mismatch", "seam_color_mismatch", "target_overlap",
            "target_coverage_gap", "mandatory_seam_not_between_two_pieces",
            "incoming_handover_missing", "target_transform_not_allowed"}]
        check(rule_codes == [], "目标静态布置本身通过覆盖/外框/接边/朝向/移交全部检查（无规则类阻塞）", rule_codes)
        trap = next((b for b in pw.get("blockers", []) if b.get("code") == "storage_packing_deadlock"), {})
        print("     受阻明细：" + json.dumps({
            "pinned": trap.get("pinned"), "storage_cells": trap.get("storage_cells"),
            "remaining_pieces": [{"piece_id": p["piece_id"], "legal_slot_count": p["legal_slot_count_in_empty_storage"]}
                                 for p in trap.get("remaining_pieces", [])]}, ensure_ascii=False))

        st, create_wrong = post(url_i, "/api/changeovers", wrong_payload)
        check(st == 409 and error_code(create_wrong) == "storage_packing_deadlock",
              "带错误暂存选位发布工单被 409 拒绝并回带受阻原因", create_wrong)
        order_list = get(url_i, "/api/changeovers")[1].get("orders", [])
        check(all(o["order_id"] != "CO-WRONG-TRY" for o in order_list)
              and not any(o["status"] in ("published", "in_progress") for o in order_list),
              "被拒请求不产生工单、不占用同一安装台", [o["order_id"] for o in order_list])
        installed_unchanged = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(installed_unchanged == set(fx.initial_piece_ids),
              "受阻后现有铺设实绩原样保留（仍是旧展五片）", sorted(installed_unchanged))

        st, preview_ok = post(url_i, "/api/changeovers/plan", fx.changeover_payload(order_id="CO-DEMO-01-PLAN"))
        check(st == 200 and preview_ok.get("feasible") is True
              and len(preview_ok["plan"]["steps"]) == 8,
              "去掉错误选位、由系统联合编排顺序与暂存位后得到 8 步完整次序",
              [b.get("code") for b in preview_ok.get("plan", {}).get("blockers", [])])

        section("5. 发布正确的换场工单 CO-DEMO-01：8 个一次一片步骤 + 路由证据 + 暂存位")
        st, created = post(url_i, "/api/changeovers", fx.changeover_payload())
        check(st == 201 and created.get("order", {}).get("status") == "published",
              "工单 CO-DEMO-01 发布成功", created.get("error"))
        order = created["order"]
        oid = order["order_id"]
        check(oid == "CO-DEMO-01", "工单编号为 CO-DEMO-01", oid)
        cls = order["classification"]
        check(cls == {"kept": ["CO-K1"], "moves": ["CO-M1", "CO-M2", "CO-M3"],
                      "relay": [], "incoming": ["CO-N1"], "exits": ["CO-X1"], "dispatch": []},
              "分类正确：K1 原位保留；M1/M2/M3 移位暂存；X1 退场；N1 新进场", cls)
        check(order["zone"]["zone_id"] == "co-new-hall", "目标分区随工单登记为当前分区")
        cur_zone = get(url_i, "/api/zones/current")[1].get("zone", {})
        check(cur_zone.get("zone_id") == "co-new-hall", "/api/zones/current 已指向换场目标分区")

        slots = order["storage_assignment"]
        scells = [tuple(c) for c in fx.storage_spec["cells"]]
        slot_cells: set[tuple[int, int]] = set()
        packing_ok = True
        for pid in ("CO-M1", "CO-M2", "CO-M3"):
            slot = slots[pid]
            cells = {tuple(c) for c in slot["cells"]}
            if not cells <= set(scells) or cells & slot_cells:
                packing_ok = False
            slot_cells |= cells
        check(packing_ok and len(slot_cells) == 8,
              "系统分配的三个暂存位全部落在 2×4 暂存格内且互不重叠（共占 8 格）", slots)

        steps = order["steps"]
        check(len(steps) == 8 and [s["seq"] for s in steps] == list(range(1, 9)),
              "工单含 8 个有序步骤")
        first = steps[0]
        check(first["kind"] == "remove_store" and first["piece_id"] == "CO-M1"
              and first["planned"]["access"]["mode"] == "door"
              and first["planned"]["access"]["entrance"] == "H:0:0",
              "第一步是从西南门 D1 门口直接拆下 CO-M1 并放入系统暂存位",
              first["planned"]["access"])
        print("\n     发布步骤（每步含工人可达路径证据）：")
        for s in steps:
            acc = s["planned"]["access"]
            route = "门口操作" if acc["mode"] == "door" else "步行 " + "→".join(
                f"({x},{y})" for x, y in acc["path"])
            slot = s["planned"].get("storage")
            slot_txt = ""
            if slot:
                slot_txt = f" 暂存{slot['transform']}@{slot['anchor']}={slot['cells']}"
            print(f"       S{s['seq']:02d} {s['kind']:14s} {s['piece_id']:6s} "
                  f"[{acc['entrance']}] {route}{slot_txt}")

        st, second = post(url_i, "/api/changeovers", fx.changeover_payload(order_id="CO-SECOND"))
        check(st == 409 and error_code(second) == "active_changeover_exists",
              "同一安装台已有办理中工单时，第二份换场被拒绝（同时只办一份）", second)

        section("6. 工单顺序与占用约束：乱序确认、普通铺拆、普通返库一律被拦")
        s01, s03, s06 = steps[0]["step_id"], steps[2]["step_id"], steps[5]["step_id"]
        st, ooo = post(url_i, f"/api/changeovers/{oid}/steps/{s03}/confirm", {"operator": "试办"})
        check(st == 409 and error_code(ooo) == "step_out_of_order"
              and error_body(ooo).get("current_step_id") == s01,
              "在 S01 未完成时确认 S03 被 409 拒绝并指出现行步骤 S01", ooo)

        m1_placement = pmap["CO-M1"]["placement_id"]
        st, lay_guard = post(url_i, "/api/install/lay", {
            "plan_id": plan_id, "placement_id": m1_placement, "operator": "绕过工单"})
        check(st == 409 and error_code(lay_guard) == "changeover_order_active",
              "办理中普通 /api/install/lay 受工单顺序约束被拒", lay_guard)
        st, rem_guard = post(url_i, "/api/install/remove", {"piece_id": "CO-M1", "operator": "绕过工单"})
        check(st == 409 and error_code(rem_guard) == "changeover_order_active",
              "办理中普通 /api/install/remove 受工单顺序约束被拒", rem_guard)
        st, ret_guard = post(url_i, "/api/returns", {
            "return_id": "RET-GUARD-CO-X1", "piece_id": "CO-X1", "operator": "绕过工单"})
        check(st == 409 and error_code(ret_guard) == "changeover_order_active",
              "办理中普通 /api/returns 受工单约束被拒（运出须走工单步骤）", ret_guard)

        section("7. 逐步确认前三步（拆 M1/M3 暂存、拆 M2 暂存），台账/暂存/进度同源")
        recorded_removal_events: dict[str, str] = {}
        for s in steps[:3]:
            st, conf = post(url_i, f"/api/changeovers/{oid}/steps/{s['step_id']}/confirm", {
                "operator": "安装台换场班组-赵", "confirm_id": f"CONF-{s['step_id']}",
                "occurred_at": f"2026-12-08T11:{10 + s['seq']:02d}:00"})
            check(st == 200 and conf.get("idempotent") is False,
                  f"确认 {s['step_id']}（{s['kind']} {s['piece_id']}）实际动作已入账",
                  conf.get("error"))
            res = conf["result"]
            if res.get("removal_event_id"):
                recorded_removal_events[s["piece_id"]] = res["removal_event_id"]
            check(conf["order"]["progress"]["done_steps"] == s["seq"],
                  f"进度推进到 {s['seq']}/8，现行步骤 {conf['next_step_id']}",
                  conf["progress"])

        view = get(url_i, f"/api/changeovers/{oid}")[1]["order"]
        occupied = {r["piece_id"]: r for r in view["storage"] if r["status"] == "occupied"}
        check(set(occupied) == {"CO-M1", "CO-M2", "CO-M3"},
              "暂存台账显示 M1/M2/M3 三片在位，格位与发布步骤一致",
              {p: r["slot"] for p, r in occupied.items()})
        events = get(url_i, "/api/install/events")[1].get("events", [])
        ev_details = [e.get("detail", {}) for e in events]
        ledger_link = all(any(d.get("event_id") == eid and d.get("changeover_order_id") == oid
                              for d in ev_details) for eid in recorded_removal_events.values())
        check(ledger_link, "拆除事件台账携带同一工单/步骤标识，铺拆台账与工单动作对应",
              recorded_removal_events)

        section("8. 途中重启安装台进程（同一 SQLite 文件与启动参数），续办唯一实绩")
        last_done_step = steps[2]["step_id"]
        st, dup_before = post(url_i, f"/api/changeovers/{oid}/steps/{last_done_step}/confirm",
                              {"operator": "网络重发", "confirm_id": f"CONF-{last_done_step}"})
        check(st == 200 and dup_before.get("idempotent") is True
              and dup_before["result"]["removal_event_id"] == recorded_removal_events["CO-M2"],
              "重启前重发已完成确认：幂等返回同一拆除事件，不重复拆片", dup_before)

        node_i.restart()
        check(get(url_i, "/health")[0] == 200, "安装台重启后 /health 恢复")
        view_r = get(url_i, f"/api/changeovers/{oid}")[1]["order"]
        check(view_r["status"] == "in_progress"
              and view_r["progress"]["done_steps"] == 3
              and view_r["progress"]["current_step_id"] == steps[3]["step_id"],
              "重启后工单进度仍为 3/8，现行步骤仍是 S04（只能由现行步骤向前推进）",
              view_r["progress"])
        check({r["piece_id"] for r in view_r["storage"] if r["status"] == "occupied"}
              == {"CO-M1", "CO-M2", "CO-M3"}, "重启后暂存位置台账原样保留")
        check(get(url_i, "/api/zones/co-new-hall")[0] == 200, "重启后目标分区仍在")
        check(get(url_i, "/api/claims/C-CO-INIT")[0] == 200, "重启后领用/回执台账仍在")

        # The previous confirmation reply was lost: replay it after restart.
        st, dup_after = post(url_i, f"/api/changeovers/{oid}/steps/{last_done_step}/confirm",
                             {"operator": "网络重发", "confirm_id": f"CONF-{last_done_step}"})
        check(st == 200 and dup_after.get("idempotent") is True
              and dup_after["result"]["removal_event_id"] == recorded_removal_events["CO-M2"],
              "重启后重放丢失的确认仍幂等，保留唯一实绩", dup_after)
        # A stale/out-of-order confirmation of an old superseded... (none superseded here;
        # confirm a future step again after restart -> still rejected).
        st, ooo2 = post(url_i, f"/api/changeovers/{oid}/steps/{s06}/confirm", {"operator": "乱序"})
        check(st == 409 and error_code(ooo2) == "step_out_of_order",
              "重启后乱序确认未来步骤仍被拒绝")

        section("9. 从 S04 继续逐步办理到完工（含一次答复丢失重放）")
        for s in steps[3:]:
            st, conf = post(url_i, f"/api/changeovers/{oid}/steps/{s['step_id']}/confirm", {
                "operator": "安装台换场班组-赵", "confirm_id": f"CONF-{s['step_id']}",
                "occurred_at": f"2026-12-08T11:{20 + s['seq']:02d}:00"})
            check(st == 200 and conf.get("idempotent") is False,
                  f"确认 {s['step_id']}（{s['kind']} {s['piece_id']}）", conf.get("error"))
            if s["step_id"] == steps[4]["step_id"]:  # S05 remove_out CO-X1: simulate lost reply
                st, replay = post(url_i, f"/api/changeovers/{oid}/steps/{s['step_id']}/confirm",
                                  {"operator": "重发", "confirm_id": f"CONF-{s['step_id']}"})
                check(st == 200 and replay.get("idempotent") is True
                      and replay["result"]["outbound_id"] == conf["result"]["outbound_id"],
                      "S05 运出确认答复丢失后重放：同一运出登记，不重复运出", replay)

        final = get(url_i, f"/api/changeovers/{oid}")[1]["order"]
        check(final["status"] == "completed" and final["progress"]["complete"] is True
              and final["progress"]["done_steps"] == 8, "工单 8/8 完成并置 completed", final["progress"])
        check(final.get("completion", {}).get("ok") is True, "完工核对（格位/片集/规则）通过",
              final.get("completion"))

        section("10. 完工实绩核对：台端铺设、暂存清空、运出台账与既有求解规则")
        state = get(url_i, "/api/state")[1]["state"]
        installed = {p["piece_id"]: p for p in state["installed"]}
        check(set(installed) == {"CO-K1", "CO-M1", "CO-M2", "CO-M3", "CO-N1"},
              "台端当前已铺恰为目标五片", sorted(installed))
        resolved = final["targets"]
        pose_ok = True
        for pid, t in resolved.items():
            ap = installed.get(pid)
            if not ap or ap.get("transform") != t["transform"] or ap.get("anchor") != t["anchor"] \
                    or set(map(tuple, ap.get("cells", []))) != set(map(tuple, t["cells"])):
                pose_ok = False
                print("   pose mismatch", pid, ap, t)
        check(pose_ok, "五张目标实片的落位、朝向、格形与工单目标完全一致")
        removed_pieces = {r["piece_id"] for r in state.get("removed", [])}
        check("CO-X1" in removed_pieces, "退场片 CO-X1 在拆除台账中为 removed")
        check(all(r["status"] == "released" for r in final["storage"])
              and len(final["storage"]) == 3, "三片暂存位全部取走后释放，暂存台账清空")
        outbound_pids = {o["piece_id"] for o in final["outbound"]}
        check(outbound_pids == {"CO-X1"}, "运出台账登记退场片 CO-X1 直接运出（一条记录）",
              [dict(o) for o in final["outbound"]])

        st, re_solve = post(url_i, "/api/plans/solve", {
            "zone_id": "co-new-hall", "claim_ids": ["C-CO-INIT", "C-CO-N1"], "create_plan": False})
        rp = re_solve.get("plan", {})
        check(st == 200 and rp.get("complete") is True and rp.get("new_placements") == [],
              "用既有求解器按实际已铺重算新分区：覆盖/外框/接边规则全部成立且无剩余片",
              rp.get("conflicts"))

        event_kinds = {e["kind"] for e in get(url_i, "/api/install/events")[1].get("events", [])}
        check({"changeover_published", "changeover_stored", "changeover_storage_released",
               "changeover_outbound", "changeover_completed", "laid", "removed"} <= event_kinds,
              "事件台账包含发布/暂存/释放/运出/完工及铺拆事件", sorted(event_kinds))

        section("11. 完工后再次重启安装台：工单终态与全部实绩仍可复跑核对")
        node_i.restart()
        final2 = get(url_i, f"/api/changeovers/{oid}")[1]["order"]
        check(final2["status"] == "completed" and final2["progress"]["done_steps"] == 8,
              "完工后重启，工单仍为 completed 8/8")
        check({p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
              == {"CO-K1", "CO-M1", "CO-M2", "CO-M3", "CO-N1"},
              "重启后实际铺设集合不变")
        st, replay_create = post(url_i, "/api/changeovers", fx.changeover_payload())
        check(st == 200 and replay_create.get("idempotent") is True
              and replay_create["order"]["status"] == "completed",
              "同一 order_id 重复发布幂等返回已完工工单，不产生第二份实绩")

        summary = {"run_dir": str(run_dir), "urls": {"A": url_a, "B": url_b, "install": url_i},
                   "passed": PASS_COUNT, "failed": FAIL_COUNT, "failures": FAILURES}
        (run_dir / "changeover-summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nScenario artifacts: {run_dir}")
        print(f"CHECK SUMMARY: {PASS_COUNT} passed, {FAIL_COUNT} failed")
        if FAIL_COUNT:
            print("FAILED LABELS:")
            for label in FAILURES:
                print(" -", label)
            return 1
        print("CHANGEOVER_PASS: static target valid but a wrong storage slot choice is provably")
        print("                infeasible (storage_packing_deadlock); the joint order of 8 steps")
        print("                with reachability witnesses executed over real HTTP, survived an")
        print("                install-process restart mid-order, stayed idempotent on replay and")
        print("                finished with ledger/storage/progress aligned to the same actions.")
        return 0
    finally:
        for node in nodes:
            node.stop()


if __name__ == "__main__":
    raise SystemExit(main())
