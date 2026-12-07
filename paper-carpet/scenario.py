#!/usr/bin/env python3
"""Real HTTP end-to-end scenario: two maker stations + one installation table.

The script starts three restartable Python/SQLite processes with separate DB
files, drives them over HTTP, restarts processes, records offline handoffs,
replays receipts, lays/removes real pieces and exercises replanning after a
hatch change and a defective laid piece.

Run:  python3 scenario.py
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
from paper_carpet.scenario_data import (  # noqa: E402
    impossible_zone,
    initial_zone,
    pieces_for_studio,
    revised_zone_add_hatch,
    studio_a_templates,
    studio_b_templates,
)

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
        print("     " + json.dumps(detail, ensure_ascii=False, default=str)[:1200])
    return False


def section(title: str) -> None:
    print(f"\n{'='*78}\n{title}\n{'='*78}", flush=True)


def request(method: str, url: str, payload: dict[str, Any] | None = None,
            timeout: float = 12.0) -> tuple[int, Any, str | None]:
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
        command = [sys.executable, "-m", f"paper_carpet.{self.module}", *self.args]
        self.proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env=env,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )
        self.wait_health()

    def wait_health(self, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        last_error = "not started"
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                tail = self.log_path.read_text(errors="replace")[-3000:] if self.log_path.exists() else ""
                raise RuntimeError(f"{self.name} exited early code={self.proc.returncode}\n{tail}")
            status, body, error = request("GET", f"{self.base_url}/health", timeout=1.5)
            if status == 200 and isinstance(body, dict) and body.get("ok"):
                return
            last_error = error or str(body)
            time.sleep(0.25)
        raise RuntimeError(f"{self.name} did not become healthy: {last_error}; see {self.log_path}")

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
        time.sleep(0.4)
        self.start()


def post(base: str, path: str, payload: dict[str, Any], **kwargs: Any) -> tuple[int, dict[str, Any]]:
    status, body, error = request("POST", base + path, payload, **kwargs)
    if not isinstance(body, dict):
        body = {"error": error or body}
    return status, body


def get(base: str, path: str) -> tuple[int, dict[str, Any]]:
    status, body, _ = request("GET", base + path)
    if not isinstance(body, dict):
        body = {"error": body}
    return status, body


def placement_by_piece(plan: dict[str, Any], piece_id: str) -> dict[str, Any] | None:
    return next((p for p in plan.get("placements", []) if p.get("piece_id") == piece_id), None)


def main() -> int:
    run_dir = ROOT / "data" / "scenario-runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    port_a, port_b, port_i = free_port(), free_port(), free_port()
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    url_i = f"http://127.0.0.1:{port_i}"
    db_a = run_dir / "maker-a.sqlite3"
    db_b = run_dir / "maker-b.sqlite3"
    db_i = run_dir / "install.sqlite3"

    node_a = Node("maker-A", ["--db", str(db_a), "--port", str(port_a), "--studio-id", "A",
                              "--name", "一号制作站·纸艺工坊", "--install-url", url_i],
                  url_a, run_dir / "maker-a.log", module="maker_server")
    node_b = Node("maker-B", ["--db", str(db_b), "--port", str(port_b), "--studio-id", "B",
                              "--name", "二号制作站·纹样工作室", "--install-url", url_i],
                  url_b, run_dir / "maker-b.log", module="maker_server")
    node_i = Node("install", ["--db", str(db_i), "--port", str(port_i),
                              "--maker", f"A={url_a}", "--maker", f"B={url_b}"],
                  url_i, run_dir / "install.log", module="install_server")
    nodes = [node_a, node_b, node_i]
    print(f"Run directory: {run_dir}")
    print(f"Maker A: {url_a}  db={db_a}")
    print(f"Maker B: {url_b}  db={db_b}")
    print(f"Install: {url_i}  db={db_i}")

    handoff_receipts_c1: list[dict[str, Any]] = []
    try:
        section("1. 启动三家独立 SQLite/HTTP 进程并登记两家制作站模板、实片")
        for node in nodes:
            node.start()
        check(get(url_a, "/health")[0] == 200, "制作站 A /health 可访问")
        check(get(url_b, "/health")[0] == 200, "制作站 B /health 可访问")
        check(get(url_i, "/health")[0] == 200, "安装台 /health 可访问")

        for template in studio_a_templates():
            status, body = post(url_a, "/api/templates", template)
            check(status == 201 and body.get("template", {}).get("id") == template["id"],
                  f"A 登记模板 {template['id']}", body)
        for piece in pieces_for_studio("A"):
            status, body = post(url_a, "/api/pieces", piece)
            check(status == 201 and body.get("piece", {}).get("piece_id") == piece["piece_id"],
                  f"A 登记实片 {piece['piece_id']}", body)
        for template in studio_b_templates():
            status, body = post(url_b, "/api/templates", template)
            check(status == 201 and body.get("template", {}).get("id") == template["id"],
                  f"B 登记模板 {template['id']}", body)
        for piece in pieces_for_studio("B"):
            status, body = post(url_b, "/api/pieces", piece)
            check(status == 201 and body.get("piece", {}).get("piece_id") == piece["piece_id"],
                  f"B 登记实片 {piece['piece_id']}", body)

        section("2. 两家制作站分别独立重启，自有数据库中的模板和实片仍在")
        node_a.restart()
        status, catalog_a = get(url_a, "/api/catalog")
        check(status == 200 and len(catalog_a.get("templates", [])) == 2
              and len(catalog_a.get("pieces", [])) == 4, "重启 A 后仍有 2 模板、4 实片",
              {"templates": len(catalog_a.get("templates", [])), "pieces": len(catalog_a.get("pieces", []))})
        node_b.restart()
        status, catalog_b = get(url_b, "/api/catalog")
        check(status == 200 and len(catalog_b.get("templates", [])) == 2
              and len(catalog_b.get("pieces", [])) == 4, "重启 B 后仍有 2 模板、4 实片",
              {"templates": len(catalog_b.get("templates", [])), "pieces": len(catalog_b.get("pieces", []))})

        section("3. 安装区登记整数外框、检修空格和必须接续纹样边，求解首套配置")
        zone0 = initial_zone()
        status, body = post(url_i, "/api/zones", zone0)
        check(status == 200 and body["zone"]["version"] == 1, "安装台登记初始分区 v1", body)

        status, body = post(url_i, "/api/plans/solve", {"claim_ids": []})
        check(status == 200 and body.get("plan", {}).get("complete") is True, "首套求解完整覆盖",
              body.get("plan", {}).get("conflicts"))
        plan1_id = body["plan_id"]
        plan1 = body["plan"]
        selected1 = {p["piece_id"] for p in plan1["new_placements"]}
        expected1 = {"A-L-01", "A-D-01", "B-Q-01", "B-D-01"}
        check(selected1 == expected1, "首套配置选用四家可领实片",
              {"selected": sorted(selected1), "expected": sorted(expected1)})
        expected_cells = {
            "A-L-01": {(0, 0), (1, 0), (0, 1)},
            "A-D-01": {(0, 2), (1, 2)},
            "B-Q-01": {(2, 1), (3, 1), (2, 2), (3, 2)},
            "B-D-01": {(2, 0), (3, 0)},
        }
        geometry_ok = all(set(map(tuple, placement_by_piece(plan1, pid)["cells"])) == cells
                         for pid, cells in expected_cells.items())
        check(geometry_ok, "首套格形、锚点和旋转方向与登记外框/接边一致")
        installed_before_lay = get(url_i, "/api/state")[1]["state"]["installed"]
        check(installed_before_lay == [], "求解只生成计划；计划位置没有被当成已铺")

        section("4. 为整套配置建立单个领用目标并绑定两家制作站实片")
        claim1_id = "C-2026-001"
        target1 = "林岚（领取单 LZ-2026-001）"
        status, claim1 = post(url_i, "/api/claims", {
            "claim_id": claim1_id, "target": target1, "plan_id": plan1_id,
        })
        check(status == 201 and claim1.get("ok") is True and len(claim1.get("maker_receipts", [])) == 2,
              "安装台创建 C-2026-001，并向 A/B 绑定所选实片", claim1)
        check(set(claim1["maker_receipts"][0]["piece_ids"]) == {"A-L-01", "A-D-01"}
              and set(claim1["maker_receipts"][1]["piece_ids"]) == {"B-Q-01", "B-D-01"},
              "两张制作站领用回执分别绑定本站裁片")

        status, body, _ = request("POST", url_a + "/api/claims/bind", {
            "claim_id": "C-OTHER-999", "target": "另一个领取单持有人", "piece_ids": ["A-L-01"],
        })
        check(status == 409 and "already bound" in json.dumps(body, ensure_ascii=False),
              "另一领单不能占用已绑定 A-L-01 的同一在手实片", body)
        status, piece_a_l1 = get(url_a, "/api/pieces/A-L-01")
        check(piece_a_l1["piece"]["bound_claim_id"] == claim1_id
              and piece_a_l1["piece"]["bound_target"] == target1,
              "A-L-01 的唯一领用目标是 C-2026-001")

        section("5. 安装台断线/停止期间，制作站仍凭领取单记录实际移交")
        node_i.stop()
        check(request("GET", url_i + "/health", timeout=2)[0] == 0, "安装台进程已停止（制作站无法回传）")
        for receipt in claim1["maker_receipts"]:
            maker_base = url_a if receipt["maker_id"] == "A" else url_b
            handoff_payload = dict(receipt)
            handoff_payload.update({
                "occurred_at": "2026-12-07T10:15:00",
                "source": "maker_console_offline",
                "operator": "制作站交接员",
            })
            status, handoff = post(maker_base, "/api/handoffs", handoff_payload)
            check(status == 201 and handoff.get("idempotent") is False,
                  f"{receipt['maker_id']} 离线记录 {receipt['claim_id']} 实际移交", handoff)
            hr = handoff["handoff_receipt"]
            handoff_receipts_c1.append(hr)
            # Retry the same handoff receipt at the maker: actual handover is not duplicated.
            status2, replay_maker = post(maker_base, "/api/handoffs", hr)
            check(status2 == 201 and replay_maker.get("idempotent") is True
                  and replay_maker["handoff_receipt"]["handoff_id"] == hr["handoff_id"],
                  f"{receipt['maker_id']} 重送同一移交回执保持原移交")
        sync_down_status, sync_down_body, _ = request("POST", url_a + "/api/sync/flush", {})
        check(sync_down_status == 502, "安装台不可达时制作站补传失败但本地移交仍保留", sync_down_body)

        section("6. 重启安装台并独立重启 A；旧回执重送幂等，只承认精确实片")
        node_i.restart()
        check(get(url_i, "/api/zones/main-hall")[0] == 200, "安装台重启后分区数据库仍在")
        claim_after_restart = get(url_i, f"/api/claims/{claim1_id}")[1]["claim"]
        check({p["piece_id"] for p in claim_after_restart["pieces"]} == expected1,
              "安装台重启后 C-2026-001 绑定关系仍在")
        node_a.restart()
        handoffs_a = get(url_a, "/api/handoffs")[1].get("handoffs", [])
        check(len(handoffs_a) == 1 and handoffs_a[0]["piece_ids"] == ["A-L-01", "A-D-01"],
              "A 重启后离线移交记录和精确裁片清单仍在", handoffs_a)
        piece_after_restart = get(url_a, "/api/pieces/A-L-01")[1]["piece"]
        check(piece_after_restart["status"] == "handed_over", "A-L-01 重启后仍为已实际移交状态")

        status, sync_a = post(url_a, "/api/sync/flush", {})
        check(status == 200 and sync_a.get("sent") == [handoff_receipts_c1[0]["handoff_id"]],
              "A 恢复连通后重送旧领用移交回执成功", sync_a)
        status, sync_b = post(url_b, "/api/sync/flush", {})
        check(status == 200 and len(sync_b.get("sent", [])) == 1, "B 重送旧领用移交回执成功", sync_b)

        for hr in handoff_receipts_c1:
            status, ingested = post(url_i, "/api/receipts/ingest", hr)
            check(status == 200 and ingested.get("idempotent") is True,
                  "再次向安装台重送旧回执返回幂等，不重复登记", ingested)
        claim_replayed = get(url_i, f"/api/claims/{claim1_id}")[1]["claim"]
        check(len(claim_replayed.get("receipts", [])) == 2, "安装台只保留两张旧回执，重放不产生新回执")
        check({p["piece_id"] for p in claim_replayed["pieces"]
               if p["binding_status"] == "handed"} == expected1,
              "旧回执保留的实际移交仍只对应最初四片")

        section("7. 以安装台 /lay 事件登记真正铺设；计划位置不算已铺")
        for pid in ["A-L-01", "A-D-01"]:
            placement = placement_by_piece(plan1, pid)
            status, laid = post(url_i, "/api/install/lay", {
                "plan_id": plan1_id, "placement_id": placement["placement_id"],
                "operator": "安装台-王工", "occurred_at": "2026-12-07T11:05:00",
            })
            check(status == 201 and laid.get("piece_id") == pid, f"台端登记实际铺设 {pid}", laid)
        status, lay_repeat = post(url_i, "/api/install/lay", {
            "plan_id": plan1_id,
            "placement_id": placement_by_piece(plan1, "A-L-01")["placement_id"],
            "operator": "安装台-王工",
        })
        check(status == 201 and lay_repeat.get("idempotent") is True, "重复铺设同一实片幂等")
        installed_now = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(installed_now == {"A-L-01", "A-D-01"}, "当前已铺集合只来自 /lay 记录")

        section("8. 新增检修空格 (2,1)：保留已铺左片，只重排未铺右部并完整覆盖")
        zone2 = revised_zone_add_hatch()
        status, body = post(url_i, "/api/zones", zone2)
        check(status == 200 and body["zone"]["version"] == 2
              and [1, 1] in body["zone"]["maintenance_cells"] and [2, 1] in body["zone"]["maintenance_cells"],
              "检修口登记修订为 v2：新增整数空格 (2,1)")
        status, body = post(url_i, "/api/plans/solve", {"claim_ids": [claim1_id]})
        check(status == 200 and body["plan"]["complete"] is True, "仅改未铺部分后得到完整补铺方案",
              body["plan"].get("conflicts"))
        plan2_id = body["plan_id"]
        plan2 = body["plan"]
        fixed_ids2 = {p["piece_id"] for p in plan2["fixed_placements"]}
        check(fixed_ids2 == {"A-L-01", "A-D-01"}, "重排方案把实际已铺两片作为固定约束")
        new2 = {p["piece_id"]: p for p in plan2["new_placements"]}
        check(set(new2) == {"A-L-02", "B-D-01"}, "补铺选用备用 A-L-02(rotate180) 与旧单内 B-D-01",
              sorted(new2))
        check(new2["A-L-02"]["transform"] == "rotate180" and new2["A-L-02"]["anchor"] == [2, 1]
              and set(map(tuple, new2["A-L-02"]["cells"])) == {(2, 2), (3, 1), (3, 2)},
              "A-L-02 翻转/旋转后恰好绕过新检修口")
        check(new2["B-D-01"]["anchor"] == [2, 0], "B-D-01 继续覆盖右下双格并与固定片接边")

        status, claim2 = post(url_i, "/api/claims", {
            "claim_id": "C-2026-002", "target": "林岚（补铺领取单 LZ-2026-002）", "plan_id": plan2_id,
        })
        check(status == 201 and claim2.get("ok") is True, "为新增 A-L-02 建立 C-2026-002", claim2)
        check(len(claim2.get("maker_receipts", [])) == 1
              and claim2["maker_receipts"][0]["piece_ids"] == ["A-L-02"],
              "C-2026-002 只绑定新实片 A-L-02")
        check([x["piece_id"] for x in claim2.get("already_bound", [])] == ["B-D-01"],
              "旧 C-2026-001 中的 B-D-01 被识别为已绑定，不被第二张单重复占用")
        status, handoff2 = post(url_a, "/api/handoffs", dict(claim2["maker_receipts"][0],
                                                              occurred_at="2026-12-07T11:20:00"))
        check(status == 201 and handoff2["handoff_receipt"]["piece_ids"] == ["A-L-02"],
              "A-L-02 向 C-2026-002 持有人完成移交")

        for pid in ["A-L-02", "B-D-01"]:
            placement = placement_by_piece(plan2, pid)
            status, laid = post(url_i, "/api/install/lay", {
                "plan_id": plan2_id, "placement_id": placement["placement_id"],
                "operator": "安装台-王工", "occurred_at": "2026-12-07T11:30:00",
            })
            check(status == 201 and laid.get("piece_id") == pid, f"台端登记补铺 {pid}", laid)
        installed4 = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(installed4 == {"A-L-01", "A-D-01", "A-L-02", "B-D-01"},
              "四块实际铺片覆盖修订后全部所需格")
        status, complete_state = post(url_i, "/api/plans/solve",
                                      {"claim_ids": [claim1_id, "C-2026-002"], "create_plan": False})
        check(complete_state["plan"]["complete"] is True
              and complete_state["plan"]["new_placements"] == [],
              "以台端已铺状态重算：无剩余格、无新计划")

        section("9. 发现已铺 A-D-01 缺损：先报告需人工拆改片和缺口，不自动空出位置")
        status, defect = post(url_i, "/api/install/defects", {
            "piece_id": "A-D-01", "maker_id": "A",
            "reason": "左上角双格裁片边角撕裂，必须更换", "operator": "安装台巡检-赵"} )
        check(status == 201 and defect.get("maker_notified") is True, "缺损报告同时通知制作站 A", defect)
        check(get(url_a, "/api/pieces/A-D-01")[1]["piece"]["condition"] == "defective",
              "制作站 A 数据库把 A-D-01 标记为缺损")
        status, solve_defect = post(url_i, "/api/plans/solve",
                                    {"claim_ids": [claim1_id, "C-2026-002"], "create_plan": False})
        dp = solve_defect["plan"]
        check(dp["complete"] is False and dp["status"] == "needs_manual_work",
              "已铺缺损片存在时不伪装成可仅改未铺部分", dp.get("conflicts"))
        manual_pieces = {m["piece_id"] for m in dp.get("manual_removals", [])}
        check("A-D-01" in manual_pieces, "报告需人工拆改的已铺片 A-D-01", dp.get("manual_removals"))
        check({tuple(x) for x in dp.get("gaps", [])} == {(0, 2), (1, 2)},
              "报告拆改后暴露的缺口 (0,2)/(1,2)", dp.get("gaps"))
        installed_still = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check("A-D-01" in installed_still, "缺损报告本身不移除铺设记录，位置仍被占用")
        remove_status, remove_body, _ = request("POST", url_i + "/api/install/remove",
                                                {"piece_id": "A-D-01"})
        check(remove_status == 200 and remove_body.get("freed_cells") == [[0, 2], [1, 2]],
              "只有调用 /remove 实际拆除才空出 A-D-01 的格位", remove_body)
        status, remove_again = post(url_i, "/api/install/remove", {"piece_id": "A-D-01"})
        check(status == 409, "对未处于已铺状态的 A-D-01 再拆除返回冲突，不能重复释放", remove_again)

        section("10. 实际拆除后重算，使用备用 A-D-02 补铺并恢复完整覆盖")
        status, solve_replace = post(url_i, "/api/plans/solve",
                                     {"claim_ids": [claim1_id, "C-2026-002"]})
        rp = solve_replace["plan"]
        check(rp["complete"] is True, "拆除后可只补未铺缺口并完整覆盖", rp.get("conflicts"))
        replacement_ids = {p["piece_id"] for p in rp["new_placements"]}
        check(replacement_ids == {"A-D-02"}, "缺损旧片被排除，选用同模板备用实片 A-D-02",
              replacement_ids)
        repl_ad02 = placement_by_piece(rp, "A-D-02")
        check(repl_ad02["anchor"] == [0, 2] and set(map(tuple, repl_ad02["cells"])) == {(0, 2), (1, 2)},
              "A-D-02 回到左上角并匹配外框/必接边")
        plan3_id = solve_replace["plan_id"]
        status, claim3 = post(url_i, "/api/claims", {
            "claim_id": "C-2026-003", "target": "林岚（缺损补片单 LZ-2026-003）", "plan_id": plan3_id})
        check(status == 201 and claim3.get("ok") is True
              and claim3["maker_receipts"][0]["piece_ids"] == ["A-D-02"],
              "A-D-02 绑定第三个唯一领用目标", claim3)
        status, handoff3 = post(url_a, "/api/handoffs", dict(claim3["maker_receipts"][0],
                                                              occurred_at="2026-12-07T14:05:00"))
        check(status == 201, "A-D-02 移交 C-2026-003 持有人", handoff3)
        status, laid3 = post(url_i, "/api/install/lay", {
            "plan_id": plan3_id, "placement_id": repl_ad02["placement_id"],
            "operator": "安装台-王工", "occurred_at": "2026-12-07T14:20:00"})
        check(status == 201 and laid3.get("piece_id") == "A-D-02", "登记 A-D-02 实际铺设", laid3)
        final_installed = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(final_installed == {"A-L-01", "A-L-02", "B-D-01", "A-D-02"},
              "最终台端已铺集合为四块有效补铺片；A-D-01 仅保留拆除历史")

        section("11. 登记扩大检修口修订：若压到已铺片，给出人工拆改冲突而不是自动改铺")
        overlap_zone = revised_zone_add_hatch()
        overlap_zone["zone_id"] = "hatch-overlap-revision"
        overlap_zone["maintenance_cells"] = [[1, 1], [2, 1], [0, 2]]
        overlap_zone["name"] = "扩大检修口到左上角格的修订"
        status, body = post(url_i, "/api/zones", overlap_zone)
        check(status == 200, "登记压到已铺 A-D-02 的检修口修订")
        status, overlap_solve = post(url_i, "/api/plans/solve",
                                     {"zone_id": "hatch-overlap-revision", "create_plan": False,
                                      "claim_ids": [claim1_id, "C-2026-002", "C-2026-003"]})
        op = overlap_solve["plan"]
        check(op["complete"] is False and op["manual_removals"]
              and op["manual_removals"][0]["piece_id"] == "A-D-02",
              "扩大检修口压到已铺片时报告需人工拆改 A-D-02", op.get("manual_removals"))
        check(any([0, 2] in m.get("conflict_cells", []) for m in op["manual_removals"]),
              "冲突单元格明确为新检修口 (0,2)")
        current_zone_still = get(url_i, "/api/zones/main-hall")[1]["zone"]["maintenance_cells"]
        check(current_zone_still == [[1, 1], [2, 1]], "冲突修订未自动改写当前主分区或已铺状态")

        section("12. 旧回执重放边界：幂等保留旧移交，但不能借旧单取得另一实片")
        for hr in handoff_receipts_c1:
            status, replay_old = post(url_i, "/api/receipts/ingest", hr)
            check(status == 200 and replay_old.get("idempotent") is True,
                  "旧 C-2026-001 回执再次重放仍幂等")
        stale_status, stale_body, _ = request("POST", url_a + "/api/handoffs", {
            "handoff_id": "H-STALE-SMUGGLE", "receipt_id": "HR-STALE-SMUGGLE",
            "claim_id": claim1_id, "target": target1,
            "receipt_token": claim1["receipt_token"], "piece_ids": ["A-D-02"],
            "occurred_at": "2026-12-07T15:00:00",
        })
        check(stale_status == 409,
              "用旧 C1 令牌/回执试图把另一实片 A-D-02 记到同一旧单被制作站拒绝", stale_body)
        status, stale_context = post(url_i, "/api/plans/solve",
                                     {"claim_ids": [claim1_id], "create_plan": False})
        excluded_ad02 = [x for x in stale_context["plan"]["eligibility"]["excluded"]
                         if x["piece_id"] == "A-D-02"]
        check(bool(excluded_ad02), "仅携带旧 C1 上下文求解时，A-D-02 因属于 C3 被排除", excluded_ad02)
        c1_detail = get(url_i, f"/api/claims/{claim1_id}")[1]["claim"]
        check({p["piece_id"] for p in c1_detail["pieces"]} == expected1
              and "A-D-02" not in {p["piece_id"] for p in c1_detail["pieces"]},
              "旧领用单的绑定/回执范围始终是最初四片，未被重放扩大")

        section("13. 无解网格返回结构化冲突")
        status, body = post(url_i, "/api/zones", impossible_zone())
        check(status == 200, "登记单格无解测试分区")
        status, impossible = post(url_i, "/api/plans/solve",
                                  {"zone_id": "impossible-one-cell", "create_plan": False,
                                   "ignore_laid_state": True})
        ip = impossible["plan"]
        check(ip["complete"] is False and ip["status"] == "no_solution"
              and any(c["code"] == "no_configuration" for c in ip["conflicts"]),
              "格形模板无法覆盖单格时返回 no_configuration 冲突", ip.get("conflicts"))
        check(ip.get("gaps") == [[0, 0]], "无解冲突包含缺口坐标 [[0,0]]", ip.get("gaps"))

        section("14. 事件台账与进程日志")
        events = get(url_i, "/api/state")[1].get("state", {})
        event_kinds_before = {e["kind"] for e in get(url_i, "/api/install/events")[1].get("events", [])}
        check({"zone_updated", "solve", "receipt_ingested", "laid", "removed", "defect"}
              <= event_kinds_before,
              "安装台事件台账包含分区、求解、回执、铺设、拆除和缺损记录", sorted(event_kinds_before))

        # ===================================================================== #
        # 退场实片返库、再制与来源核对（实片返库 -> 分次使用 -> 再制片再裁拼）
        # ===================================================================== #
        section("15. 安装台对真实拆下的实片办返库；同一拆除只入库一次，旧计划不能再放该片")
        # A-L-01 is currently laid (section 7). Remove it for real so it can be returned.
        remove_al = post(url_i, "/api/install/remove",
                         {"piece_id": "A-L-01", "operator": "安装台-返库组",
                          "reason": "退场纸毯完好部分返库", "occurred_at": "2026-12-07T16:00:00"})
        check(remove_al[0] == 200 and remove_al[1].get("removal_event_id"),
              "实际拆除已铺 A-L-01，取得拆除事件", remove_al[1])
        removal_event_al = remove_al[1]["removal_event_id"]

        # A piece with no removal cannot be returned.
        not_removed = post(url_i, "/api/returns",
                           {"return_id": "RET-BAD-NOT-REMOVED", "piece_id": "B-D-01"})
        check(not_removed[0] == 409 and not_removed[1]["body"]["code"] == "not_actually_removed",
              "未真实拆下的实片不能办返库", not_removed[1])

        status, ret_al = post(url_i, "/api/returns", {
            "return_id": "RET-A-L-01", "piece_id": "A-L-01",
            "operator": "安装台-返库组", "reason": "完好 L 形返 A 站",
            "occurred_at": "2026-12-07T16:05:00",
        })
        check(status == 200 and ret_al.get("status") == "accepted"
              and ret_al["return_receipt"]["piece_id"] == "A-L-01",
              "安装台向原制作站 A 交接 A-L-01，A 实际收下", ret_al)
        snapshot_al = ret_al["return_receipt"]["physical_snapshot"]
        check({tuple(c) for c in snapshot_al["cells"]} == {(0, 0), (1, 0), (0, 1)},
              "首次返库以实际铺设留存的格形为准", snapshot_al["cells"])

        # Same removal can only enter stock once, even with a new return id.
        dup = post(url_i, "/api/returns",
                   {"return_id": "RET-A-L-01-DUP", "piece_id": "A-L-01"})
        check(dup[0] == 409 and dup[1]["body"]["code"] == "removal_already_returned",
              "同一拆除只能返库一次", dup[1])
        # Re-sending the same return id is idempotent.
        replay_ret = post(url_i, "/api/returns",
                          {"return_id": "RET-A-L-01", "piece_id": "A-L-01"})
        check(replay_ret[0] == 200 and replay_ret[1].get("idempotent") is True,
              "同号返库重送返回原结果（幂等）", replay_ret[1])

        maker_ret = get(url_a, "/api/returns/RET-A-L-01")[1]["return"]
        check(maker_ret["removal_event_id"] == removal_event_al
              and {tuple(c) for c in maker_ret["available_cells"]}
              == {(0, 0), (1, 0), (0, 1)},
              "A 站按拆除事件和返库编号建立逐格库存", maker_ret["available_cells"])

        # The old laying plan must not be able to bring the same physical piece back.
        old_lay = post(url_i, "/api/install/lay", {
            "plan_id": plan1_id,
            "placement_id": placement_by_piece(plan1, "A-L-01")["placement_id"]})
        check(old_lay[0] == 409 and old_lay[1]["body"]["code"] == "piece_returned_to_stock",
              "返库后原铺设计划不能让 A-L-01 再次入场", old_lay[1])
        solve_after_return = post(url_i, "/api/plans/solve",
                                  {"claim_ids": [claim1_id, "C-2026-002", "C-2026-003"],
                                   "create_plan": False})[1]["plan"]
        included_ids = {x["piece_id"] for x in solve_after_return["eligibility"]["included"]}
        check("A-L-01" not in included_ids,
              "求解候选不含已返库 A-L-01，旧目录/旧计划不能重新可领",
              solve_after_return["eligibility"])
        catalog_a_now = get(url_a, "/api/catalog")[1]
        check(all(p["piece_id"] != "A-L-01" for p in catalog_a_now["pieces"])
              and any(r["piece_id"] == "A-L-01" for r in catalog_a_now["return_stock"]),
              "A-L-01 离开正常目录，只在返库库存中可见")

        # 制作站停机/答复丢失：安装台先登记返库，恢复后续办且仍只入库一次。
        remove_bd = post(url_i, "/api/install/remove",
                         {"piece_id": "B-D-01", "operator": "安装台-返库组",
                          "reason": "B 站双格片返库", "occurred_at": "2026-12-07T16:10:00"})
        check(remove_bd[0] == 200, "实际拆除 B-D-01 准备返 B 站", remove_bd[1])
        node_b.stop()
        check(request("GET", url_b + "/health", timeout=2)[0] == 0, "制作站 B 已停止")
        pending_status, pending_ret = post(url_i, "/api/returns", {
            "return_id": "RET-B-D-01", "piece_id": "B-D-01",
            "operator": "安装台-返库组", "occurred_at": "2026-12-07T16:12:00"})
        pending_inner = pending_ret.get("body") or pending_ret
        check(pending_status == 502 and pending_inner.get("status") == "pending",
              "B 不可达时返库交接保留为待续办，安装台不假装成功", pending_ret)
        pending_row = get(url_i, "/api/returns/RET-B-D-01")[1]["return"]
        check(pending_row["status"] == "pending" and pending_row["piece_id"] == "B-D-01",
              "断线期间返库交接记录仍在安装台本地")
        node_b.restart()
        flush_status, flush_ret = post(url_i, "/api/returns/flush", {})
        check(flush_status == 200 and "RET-B-D-01" in flush_ret.get("sent", []),
              "B 恢复后续办成功，制作站实际收下", flush_ret)
        accepted_row = get(url_i, "/api/returns/RET-B-D-01")[1]["return"]
        check(accepted_row["status"] == "accepted", "续办后交接状态为 accepted")
        maker_b_stock = get(url_b, "/api/returns/RET-B-D-01")[1]["return"]
        check({tuple(c) for c in maker_b_stock["available_cells"]} == {(0, 0), (1, 0)},
              "B 站按真实拆除建立逐格返库库存", maker_b_stock["available_cells"])
        # Flushing/replaying again must not create a second stock entry.
        again_flush = post(url_i, "/api/returns/flush", {})
        check(len(get(url_b, "/api/returns")[1]["returns"]) == 1
              and again_flush[1].get("sent", []) == [],
              "续办重放不重复入库（同一拆除只入库一次）")

        section("16. 模板事后修改不能改变已返库纸；返库快照保持原样")
        # Tamper with the original template after the piece was returned.
        tampered = next(t for t in studio_a_templates() if t["id"] == "T-A-L")
        tampered = json.loads(json.dumps(tampered))
        tampered["edge_colors"][0]["color"] = "tampered-after-return"
        post(url_a, "/api/templates", tampered)
        maker_ret_after = get(url_a, "/api/returns/RET-A-L-01")[1]["return"]
        edge_colors = maker_ret_after["physical_snapshot"]["edge_colors"]
        check(all(e["color"] != "tampered-after-return" for e in edge_colors),
              "后来的模板修改不影响已返库实片的边色", edge_colors)

        section("17. 制作站再制：从返库片裁连通格块、旋转平移、拼接，且逐格来源可核")
        # Cut (0,0) out of the returned L. Its N/E become freshly cut edges;
        # S/W stay inherited.  Produce a single-cell remade piece RM-MONO-1.
        job1_payload = {
            "job_id": "JOB-RM-1",
            "inputs": [
                {"kind": "block", "block_id": "lb1", "return_id": "RET-A-L-01",
                 "cells": [[0, 0]], "transform": "identity"},
            ],
            "outputs": [
                {"piece_id": "A-RM-MONO-1", "template_id": "T-RM-MONO-1",
                 "allowed_transforms": ["identity", "rotate90", "rotate180", "rotate270"],
                 "blocks": [{"block_id": "lb1", "anchor": [0, 0]}],
                 "cut_edges": [
                     {"cell": [0, 0], "side": "N", "color": "cut-slate"},
                     {"cell": [0, 0], "side": "E", "color": "cut-slate"},
                 ]},
            ],
            "occurred_at": "2026-12-07T16:20:00",
        }
        status, job1 = post(url_a, "/api/remakes", job1_payload)
        check(status == 201 and job1["job"]["output_piece_ids"] == ["A-RM-MONO-1"],
              "再制 JOB-RM-1 产出新编号实片 A-RM-MONO-1", job1.get("job"))
        # Same id + same content returns the original result.
        replay_job1 = post(url_a, "/api/remakes", job1_payload)
        check(replay_job1[0] == 201 and replay_job1[1].get("idempotent") is True,
              "同号同内容再制重送幂等返回原结果")
        # Same id + changed content conflicts.
        conflict_payload = json.loads(json.dumps(job1_payload))
        conflict_payload["outputs"][0]["piece_id"] = "A-RM-CHANGED"
        conflict_job = post(url_a, "/api/remakes", conflict_payload)
        check(conflict_job[0] == 409 and conflict_job[1]["body"]["code"] == "idempotency_conflict",
              "同号改内容的再制冲突，且不产生部分变更", conflict_job[1])

        stock_after_job1 = get(url_a, "/api/returns/RET-A-L-01")[1]["return"]
        check({tuple(c) for c in stock_after_job1["available_cells"]} == {(1, 0), (0, 1)}
              and stock_after_job1["status"] == "partial",
              "已耗用格从可用库存扣除，未用格保留原返库编号和坐标",
              stock_after_job1["available_cells"])

        prov1 = get(url_a, "/api/pieces/A-RM-MONO-1/provenance")[1]["provenance"]
        check(prov1["cells"][0]["origin_piece_id"] == "A-L-01"
              and prov1["cells"][0]["origin_return_id"] == "RET-A-L-01"
              and prov1["cells"][0]["origin_cell"] == [0, 0],
              "新片逐格来源指回最初返库片和基准格位", prov1["cells"])

        # A second job uses the SAME return source with its remaining cells, this
        # time rotating a connected two-cell block 90 degrees into another piece.
        remaining_block_cells = [[0, 1], [1, 0]]
        # (0,1)-(1,0) are only diagonally adjacent, so take them as two connected
        # single-cell blocks spliced together, rotating one block 270 degrees so
        # the two splice sides carry the same inherited colour (hatch-edge-neutral).
        job2_payload = {
            "job_id": "JOB-RM-2",
            "inputs": [
                {"kind": "block", "block_id": "lb2a", "return_id": "RET-A-L-01",
                 "cells": [[0, 1]], "transform": "identity"},
                {"kind": "block", "block_id": "lb2b", "return_id": "RET-A-L-01",
                 "cells": [[1, 0]], "transform": "rotate270"},
            ],
            "outputs": [
                {"piece_id": "A-RM-DOM-2", "template_id": "T-RM-DOM-2",
                 "allowed_transforms": ["identity", "rotate180"],
                 "blocks": [
                     {"block_id": "lb2a", "anchor": [0, 0]},
                     {"block_id": "lb2b", "anchor": [1, 0]},
                 ],
                 # Only the two lower S sides are freshly cut; every other outer
                 # edge and the internal splice keep their inherited colours.
                 "cut_edges": [
                     {"cell": [0, 0], "side": "S", "color": "cut-slate"},
                     {"cell": [1, 0], "side": "S", "color": "cut-slate"},
                 ]},
            ],
            "occurred_at": "2026-12-07T16:35:00",
        }
        status, job2 = post(url_a, "/api/remakes", job2_payload)
        check(status == 201 and job2["job"]["output_piece_ids"] == ["A-RM-DOM-2"],
              "分次再制：用同一返库片剩余格旋转+拼接成新片 A-RM-DOM-2", job2.get("job"))
        splice = job2["job"]["outputs"][0]["splices"]
        check(splice and all(s["color_a"] == s["color_b"] for s in splice),
              "拼接两侧边色一致", splice)
        stock_after_job2 = get(url_a, "/api/returns/RET-A-L-01")[1]["return"]
        check(stock_after_job2["available_cells"] == []
              and stock_after_job2["status"] == "consumed",
              "同一来源分次使用后全部格位实际耗用完毕", stock_after_job2)
        # Every cell of the new domino traces back to the same original return.
        prov2 = get(url_a, "/api/pieces/A-RM-DOM-2/provenance")[1]["provenance"]
        origins2 = {(c["origin_piece_id"], tuple(c["origin_cell"])) for c in prov2["cells"]}
        check(origins2 == {("A-L-01", (0, 1)), ("A-L-01", (1, 0))},
              "拼接片每格都能核到最初返库片的对应基准格", origins2)

        section("18. 再制片再次裁拼（多次裁分/旋转/拼接）与整片回炉、竞争领用隔离")
        # Return the remade domino after it would be removed, then re-cut it.
        # First it must exist in the normal catalogue and be solvable.
        domino_piece = get(url_a, "/api/pieces/A-RM-DOM-2")[1]["piece"]
        check(domino_piece["status"] == "remade"
              and domino_piece["piece_kind"] == "remade",
              "新编号再制片进入正常目录，状态为可领再制库存", domino_piece)
        # Remade pieces join the existing solver/catalog with their real shape,
        # outer colours and the orientations registered during remanufacture.
        solve_with_remade = post(url_i, "/api/plans/solve",
                                 {"claim_ids": [], "create_plan": False})[1]["plan"]
        included_remade = {x["piece_id"]: x for x in
                           solve_with_remade["eligibility"]["included"]
                           if x["piece_id"] in {"A-RM-MONO-1", "A-RM-DOM-2"}}
        check({"A-RM-MONO-1", "A-RM-DOM-2"} <= set(included_remade),
              "再制新片以可领实片身份进入现有求解候选", included_remade)
        domino_tpl = get(url_a, "/api/pieces/A-RM-DOM-2")[1]["piece"]["template"]
        check(domino_tpl["allowed_transforms"] == ["identity", "rotate180"],
              "再制片按登记的允许朝向（identity/rotate180）参加求解",
              domino_tpl["allowed_transforms"])
        # A competing claim may bind the remade piece; once bound it cannot be remade.
        competing = post(url_i, "/api/claims", {
            "claim_id": "C-COMPETE-RM", "target": "竞争领用方",
            "items": [{"maker_id": "A", "piece_id": "A-RM-DOM-2"}]})
        check(competing[0] == 201 and competing[1].get("ok") is True,
              "再制库存片可被领单绑定", competing[1])
        bound_remake = post(url_a, "/api/remakes", {
            "job_id": "JOB-RM-BOUND",
            "inputs": [{"kind": "whole_piece", "piece_id": "A-RM-DOM-2"}],
            "outputs": [{"piece_id": "A-RM-NEVER", "template_id": "T-RM-NEVER",
                         "blocks": [{"block_id": "whole-0", "anchor": [0, 0]}]}]})
        check(bound_remake[0] == 409 and bound_remake[1]["body"]["code"] == "piece_claim_bound",
              "领用绑定先办成后，该片不能再投入再制", bound_remake[1])

        # Use the other remade piece (monomino, still unbound) as a whole-piece input.
        # Direct recycle must account for every cell; the single cell goes to output.
        whole_job = {
            "job_id": "JOB-RM-WHOLE",
            "inputs": [{"kind": "whole_piece", "piece_id": "A-RM-MONO-1", "block_id": "w1"}],
            "outputs": [
                {"piece_id": "A-RM-MONO-3", "template_id": "T-RM-MONO-3",
                 "allowed_transforms": ["identity", "rotate90", "rotate180", "rotate270"],
                 "blocks": [{"block_id": "w1", "anchor": [0, 0]}]},
            ],
            "occurred_at": "2026-12-07T17:00:00",
        }
        status, whole = post(url_a, "/api/remakes", whole_job)
        check(status == 201 and whole["job"]["output_piece_ids"] == ["A-RM-MONO-3"],
              "未绑定再制库存整片可直接回炉再制", whole.get("job"))
        mono1 = get(url_a, "/api/pieces/A-RM-MONO-1")[1]["piece"]
        check(mono1["status"] == "consumed",
              "回炉后原再制片标记耗用，离开正常目录", mono1["status"])
        prov3 = get(url_a, "/api/pieces/A-RM-MONO-3/provenance")[1]["provenance"]
        chain_steps = prov3["cells"][0]["chain"]
        check(prov3["cells"][0]["origin_piece_id"] == "A-L-01"
              and len([s for s in chain_steps if s.get("job_id")]) == 2,
              "经过两次再制后来源仍追溯到最初返库片 A-L-01", chain_steps)

        section("19. 重启后来源与实际耗用记录可核；返库/再制台账持久化")
        node_a.restart()
        prov3_after = get(url_a, "/api/pieces/A-RM-MONO-3/provenance")[1]["provenance"]
        check(prov3_after["cells"][0]["origin_return_id"] == "RET-A-L-01",
              "A 站重启后逐格来源链仍在", prov3_after["cells"][0])
        jobs_after = get(url_a, "/api/remakes")[1]["jobs"]
        check({j["job_id"] for j in jobs_after} == {"JOB-RM-1", "JOB-RM-2", "JOB-RM-WHOLE"},
              "A 站重启后再制登记台账仍在", [j["job_id"] for j in jobs_after])
        returns_after = get(url_a, "/api/returns")[1]["returns"]
        check(any(r["return_id"] == "RET-A-L-01" and r["status"] == "consumed"
                  for r in returns_after),
              "A 站重启后返库库存及耗用状态仍在", returns_after)
        node_i.restart()
        install_returns = get(url_i, "/api/returns")[1]["returns"]
        check(any(r["return_id"] == "RET-A-L-01" and r["status"] == "accepted"
                  for r in install_returns),
              "安装台重启后返库交接记录仍在", install_returns)
        # Replay the return after restart: still idempotent, still one stock entry.
        replay_after_restart = post(url_i, "/api/returns",
                                    {"return_id": "RET-A-L-01", "piece_id": "A-L-01"})
        check(replay_after_restart[1].get("idempotent") is True,
              "重启后重放返库仍幂等，不重复入库")

        section("20. 事件台账与进程日志")
        for node in nodes:
            check(node.log_path.exists() and node.log_path.stat().st_size > 0,
                  f"{node.name} 日志已写入 {node.log_path.name}")

        summary = {
            "run_dir": str(run_dir),
            "urls": {"A": url_a, "B": url_b, "install": url_i},
            "passed": PASS_COUNT, "failed": FAIL_COUNT, "failures": FAILURES,
        }
        (run_dir / "scenario-summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nScenario artifacts: {run_dir}")
        print(f"CHECK SUMMARY: {PASS_COUNT} passed, {FAIL_COUNT} failed")
        if FAIL_COUNT:
            print("FAILED LABELS:")
            for label in FAILURES:
                print(" -", label)
            return 1
        print("SCENARIO_PASS: two maker stations, independent restarts, offline handoff/receipt replay,")
        print("               constrained replanning, real lay/remove and conflict reporting all verified.")
        return 0
    finally:
        for node in nodes:
            node.stop()


if __name__ == "__main__":
    raise SystemExit(main())
