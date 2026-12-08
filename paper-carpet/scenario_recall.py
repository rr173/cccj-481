#!/usr/bin/env python3
"""真实 HTTP 端到端场景：返库纸毯压错图案的追缴办理。

剧本（三家独立 SQLite/HTTP 进程：制作站 A、制作站 B、安装台）：

1. B 站 5 格实片 B-X-01 铺设后返库（RET-B-X-01，5 个基准格）；
2. 同一笔返库分流到不同持有端：
   - 格 (0,0) 经 JOB-B1 进入再制片 B-RM-1（留在 B 站库存）；
   - 格 (1,0) 在 JOB-B1 中报废（历史报废凭据）；
   - 格 (2,0) 经 JOB-B2 进入 B-RM-2（移交并铺到安装台）；
   - 格 (1,1) 经 JOB-B3 进入 B-RM-3（移交并铺到安装台）；
   - 格 (0,1) 留在 RET-B-X-01 可裁库存（追缴到格）；
3. B 站发现压错图案，以案件号 RC-2026-001 + RET-B-X-01 + 五个基准格开案；
4. 断线期间：安装台真实拆除 B-RM-2 并发起返库（交接未查清），旧移交回执
   晚些才补传到安装台；
5. 恢复后：安装台接收并确认案件，B-RM-2 的返库按制作站实际收下的返库格
   继续跟踪，各持有端分别登记隔离，最终结案。

运行：python3 scenario_recall.py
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
            command, cwd=str(ROOT), env=env,
            stdout=self.log_file, stderr=subprocess.STDOUT,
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


# --------------------------------------------------------------------------- #
# 展区与模板数据（4×2 整数格，无检修口）
# --------------------------------------------------------------------------- #
def recall_zone() -> dict[str, Any]:
    edges = []
    for x in range(4):
        edges.append({"cell": [x, 0], "side": "S", "color": "frame-s"})
        edges.append({"cell": [x, 1], "side": "N", "color": "frame-n"})
    for y in range(2):
        edges.append({"cell": [0, y], "side": "W", "color": "frame-w"})
        edges.append({"cell": [3, y], "side": "E", "color": "frame-e"})
    return {
        "zone_id": "recall-hall",
        "name": "追缴演示展区",
        "bounds": {"min_x": 0, "min_y": 0, "max_x": 3, "max_y": 1},
        "frame_cells": [[x, y] for x in range(4) for y in range(2)],
        "outer_frame": {"edges": edges},
        "maintenance_cells": [],
        "mandatory_seams": [
            {"cell": [2, 0], "side": "E"},
            {"cell": [1, 1], "side": "E"},
        ],
    }


def template_bx() -> dict[str, Any]:
    return {
        "id": "T-BX", "code": "T-BX", "name": "B工作室 五格P形裁片",
        "shape": [[0, 0], [1, 0], [2, 0], [0, 1], [1, 1]],
        "edge_colors": [
            {"cell": [0, 0], "side": "S", "color": "frame-s"},
            {"cell": [0, 0], "side": "W", "color": "frame-w"},
            {"cell": [1, 0], "side": "S", "color": "frame-s"},
            {"cell": [2, 0], "side": "S", "color": "frame-s"},
            {"cell": [2, 0], "side": "E", "color": "s-xl0"},
            {"cell": [2, 0], "side": "N", "color": "s-xl2"},
            {"cell": [0, 1], "side": "N", "color": "frame-n"},
            {"cell": [0, 1], "side": "W", "color": "frame-w"},
            {"cell": [1, 1], "side": "N", "color": "frame-n"},
            {"cell": [1, 1], "side": "E", "color": "s-xl1"},
        ],
        "allowed_transforms": ["identity"],
    }


def template_al() -> dict[str, Any]:
    # L 形，rotate180 后铺展区右侧 (2,1),(3,0),(3,1)。
    return {
        "id": "T-AL", "code": "T-AL", "name": "A工作室 L形裁片（右侧）",
        "shape": [[0, 0], [1, 0], [0, 1]],
        "edge_colors": [
            {"cell": [0, 0], "side": "S", "color": "frame-n"},
            {"cell": [0, 0], "side": "W", "color": "frame-e"},
            {"cell": [1, 0], "side": "S", "color": "frame-n"},
            {"cell": [1, 0], "side": "E", "color": "s-xl1"},
            {"cell": [1, 0], "side": "N", "color": "s-xl2"},
            {"cell": [0, 1], "side": "N", "color": "frame-s"},
            {"cell": [0, 1], "side": "W", "color": "frame-e"},
            {"cell": [0, 1], "side": "E", "color": "s-xl0"},
        ],
        "allowed_transforms": ["identity", "rotate180"],
    }


def template_al2() -> dict[str, Any]:
    # L 形，补铺左侧 2x2 洞中的 (0,0),(1,0),(0,1)。
    return {
        "id": "T-AL2", "code": "T-AL2", "name": "A工作室 L形裁片（补铺）",
        "shape": [[0, 0], [1, 0], [0, 1]],
        "edge_colors": [
            {"cell": [0, 0], "side": "S", "color": "frame-s"},
            {"cell": [0, 0], "side": "W", "color": "frame-w"},
            {"cell": [1, 0], "side": "S", "color": "frame-s"},
            {"cell": [1, 0], "side": "E", "color": "s-rm2"},
            {"cell": [1, 0], "side": "N", "color": "s-rm3a"},
            {"cell": [0, 1], "side": "N", "color": "frame-n"},
            {"cell": [0, 1], "side": "E", "color": "s-rm3b"},
            {"cell": [0, 1], "side": "W", "color": "frame-w"},
        ],
        "allowed_transforms": ["identity"],
    }


def template_ad() -> dict[str, Any]:
    return {
        "id": "T-AD", "code": "T-AD", "name": "A工作室 双格裁片（未涉及）",
        "shape": [[0, 0], [1, 0]],
        "edge_colors": [
            {"cell": [0, 0], "side": "S", "color": "frame-s"},
            {"cell": [1, 0], "side": "S", "color": "frame-s"},
            {"cell": [0, 0], "side": "N", "color": "x-ad-n0"},
            {"cell": [1, 0], "side": "N", "color": "x-ad-n1"},
            {"cell": [0, 0], "side": "W", "color": "x-ad-w"},
            {"cell": [1, 0], "side": "E", "color": "x-ad-e"},
        ],
        "allowed_transforms": ["identity"],
    }


def main() -> int:
    run_dir = ROOT / "data" / "scenario-runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-recall-{uuid.uuid4().hex[:6]}"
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

    try:
        section("R1. 启动三进程，登记模板实片，求解并铺设首套配置（B-X-01 + A-L-01）")
        for node in nodes:
            node.start()
        for template in (template_al(), template_al2()):
            status, body = post(url_a, "/api/templates", template)
            check(status == 201, f"A 登记模板 {template['id']}", body)
        for piece in ({"piece_id": "A-L-01", "template_id": "T-AL", "serial": "A-L-01"},
                      {"piece_id": "A-L-02", "template_id": "T-AL2", "serial": "A-L-02"}):
            status, body = post(url_a, "/api/pieces", piece)
            check(status == 201, f"A 登记实片 {piece['piece_id']}", body)
        status, body = post(url_b, "/api/templates", template_bx())
        check(status == 201, "B 登记模板 T-BX", body)
        status, body = post(url_b, "/api/pieces",
                            {"piece_id": "B-X-01", "template_id": "T-BX", "serial": "B-X-01"})
        check(status == 201, "B 登记实片 B-X-01", body)

        status, body = post(url_i, "/api/zones", recall_zone())
        check(status == 200 and body["zone"]["version"] == 1, "安装台登记追缴演示展区", body)
        status, body = post(url_i, "/api/plans/solve", {"claim_ids": []})
        plan1 = body["plan"]
        plan1_id = body["plan_id"]
        selected1 = {p["piece_id"] for p in plan1["new_placements"]}
        check(plan1["complete"] is True and selected1 == {"B-X-01", "A-L-01"},
              "首套配置唯一解：B-X-01 + A-L-01", selected1)
        check(placement_by_piece(plan1, "A-L-01")["transform"] == "rotate180",
              "A-L-01 以 rotate180 铺展区右侧")

        status, claim1 = post(url_i, "/api/claims", {
            "claim_id": "C-2026-101", "target": "林岚（领取单 LZ-101）", "plan_id": plan1_id})
        check(status == 201 and claim1.get("ok") is True, "创建 C-2026-101 并绑定两片", claim1)
        for receipt in claim1["maker_receipts"]:
            maker_base = url_a if receipt["maker_id"] == "A" else url_b
            status, handoff = post(maker_base, "/api/handoffs", dict(
                receipt, occurred_at="2026-12-08T09:05:00"))
            check(status == 201, f"{receipt['maker_id']} 记录 C-2026-101 实际移交", handoff)
            post(maker_base, "/api/sync/flush", {})
        for pid in ("A-L-01", "B-X-01"):
            placement = placement_by_piece(plan1, pid)
            status, laid = post(url_i, "/api/install/lay", {
                "plan_id": plan1_id, "placement_id": placement["placement_id"],
                "operator": "安装台-王工", "occurred_at": "2026-12-08T09:20:00"})
            check(status == 201, f"台端登记实际铺设 {pid}", laid)

        section("R2. B-X-01 拆除返库：一笔来源（RET-B-X-01，5 个基准格）")
        status, removed = post(url_i, "/api/install/remove", {
            "piece_id": "B-X-01", "operator": "安装台-返库组",
            "reason": "展区调整退场", "occurred_at": "2026-12-08T09:40:00"})
        check(status == 200, "实际拆除 B-X-01", removed)
        status, ret = post(url_i, "/api/returns", {
            "return_id": "RET-B-X-01", "piece_id": "B-X-01",
            "operator": "安装台-返库组", "occurred_at": "2026-12-08T09:45:00"})
        check(status == 200 and ret.get("status") == "accepted",
              "B-X-01 返库，B 站实际收下 RET-B-X-01", ret)
        stock = get(url_b, "/api/returns/RET-B-X-01")[1]["return"]
        check({tuple(c) for c in stock["available_cells"]}
              == {(0, 0), (1, 0), (2, 0), (0, 1), (1, 1)},
              "返库库存按基准格记账（5 格可裁）", stock["available_cells"])

        section("R3. 同一笔返库分流到不同持有端：再制三件新片 + 一格报废 + 一格留库")
        job_b1 = {
            "job_id": "JOB-B1",
            "inputs": [{"kind": "block", "block_id": "c00", "return_id": "RET-B-X-01",
                        "cells": [[0, 0]], "transform": "identity"}],
            "outputs": [{"piece_id": "B-RM-1", "template_id": "T-RM-B1",
                         "allowed_transforms": ["identity", "rotate90", "rotate180", "rotate270"],
                         "blocks": [{"block_id": "c00", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "N", "color": "cut-b1-n"},
                             {"cell": [0, 0], "side": "E", "color": "cut-b1-e"}]}],
            "scrap_cells": [{"return_id": "RET-B-X-01", "cells": [[1, 0]]}],
            "occurred_at": "2026-12-08T10:00:00",
        }
        status, job1 = post(url_b, "/api/remakes", job_b1)
        check(status == 201 and job1["job"]["output_piece_ids"] == ["B-RM-1"],
              "JOB-B1：格(0,0)→B-RM-1（留 B 站库存），格(1,0) 同作业报废", job1)
        replay = post(url_b, "/api/remakes", job_b1)
        check(replay[0] == 201 and replay[1].get("idempotent") is True,
              "JOB-B1 重送幂等，不重复耗用")
        job_b2 = {
            "job_id": "JOB-B2",
            "inputs": [{"kind": "block", "block_id": "c20", "return_id": "RET-B-X-01",
                        "cells": [[2, 0]], "transform": "identity"}],
            "outputs": [{"piece_id": "B-RM-2", "template_id": "T-RM-B2",
                         "allowed_transforms": ["identity"],
                         "blocks": [{"block_id": "c20", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "W", "color": "s-rm2"}]}],
            "occurred_at": "2026-12-08T10:05:00",
        }
        status, job2 = post(url_b, "/api/remakes", job_b2)
        check(status == 201 and job2["job"]["output_piece_ids"] == ["B-RM-2"],
              "JOB-B2：格(2,0)→B-RM-2（原外边 S/E/N 保留，裁开 W 录色）", job2)
        job_b3 = {
            "job_id": "JOB-B3",
            "inputs": [{"kind": "block", "block_id": "c11", "return_id": "RET-B-X-01",
                        "cells": [[1, 1]], "transform": "identity"}],
            "outputs": [{"piece_id": "B-RM-3", "template_id": "T-RM-B3",
                         "allowed_transforms": ["identity"],
                         "blocks": [{"block_id": "c11", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "S", "color": "s-rm3a"},
                             {"cell": [0, 0], "side": "W", "color": "s-rm3b"}]}],
            "occurred_at": "2026-12-08T10:08:00",
        }
        status, job3 = post(url_b, "/api/remakes", job_b3)
        check(status == 201 and job3["job"]["output_piece_ids"] == ["B-RM-3"],
              "JOB-B3：格(1,1)→B-RM-3（原外边 N/E 保留，裁开 S/W 录色）", job3)
        stock = get(url_b, "/api/returns/RET-B-X-01")[1]["return"]
        check(stock["available_cells"] == [[0, 1]] and stock["status"] == "partial",
              "分流后只剩基准格 (0,1) 可裁，其余已耗用/报废", stock)
        prov = get(url_b, "/api/pieces/B-RM-2/provenance")[1]["provenance"]
        check(prov["cells"][0]["origin_return_id"] == "RET-B-X-01"
              and prov["cells"][0]["origin_cell"] == [2, 0],
              "B-RM-2 逐格来源指回 RET-B-X-01 基准格 (2,0)", prov["cells"])

        section("R4. 补铺方案：A-L-02 + B-RM-2 + B-RM-3 填满左侧洞，C-2026-102 领用")
        status, body = post(url_i, "/api/plans/solve", {"claim_ids": ["C-2026-101"]})
        plan2, plan2_id = body["plan"], body["plan_id"]
        new2 = {p["piece_id"]: p for p in plan2["new_placements"]}
        check(plan2["complete"] is True and set(new2) == {"A-L-02", "B-RM-2", "B-RM-3"},
              "补铺唯一解：A-L-02 + B-RM-2 + B-RM-3", sorted(new2))
        check({p["piece_id"] for p in plan2["fixed_placements"]} == {"A-L-01"},
              "已铺 A-L-01 保持固定约束")
        status, claim2 = post(url_i, "/api/claims", {
            "claim_id": "C-2026-102", "target": "林岚（补铺领取单 LZ-102）", "plan_id": plan2_id})
        check(status == 201 and claim2.get("ok") is True, "创建 C-2026-102 绑定三片", claim2)
        receipts_a = [r for r in claim2["maker_receipts"] if r["maker_id"] == "A"]
        receipts_b = [r for r in claim2["maker_receipts"] if r["maker_id"] == "B"]
        status, handoff_a = post(url_a, "/api/handoffs", dict(
            receipts_a[0], occurred_at="2026-12-08T10:20:00"))
        check(status == 201, "A-L-02 移交 C-2026-102 持有人", handoff_a)
        post(url_a, "/api/sync/flush", {})
        # B 的 C-2026-102 移交回执先不补传：留作“较晚才传到的旧移交回执”。
        status, handoff_b = post(url_b, "/api/handoffs", dict(
            receipts_b[0], occurred_at="2026-12-08T10:21:00"))
        check(status == 201, "B-RM-2/B-RM-3 移交 C-2026-102 持有人（回执暂不补传）", handoff_b)
        handoff_b_receipt = handoff_b["handoff_receipt"]
        for pid in ("A-L-02", "B-RM-2", "B-RM-3"):
            placement = placement_by_piece(plan2, pid)
            status, laid = post(url_i, "/api/install/lay", {
                "plan_id": plan2_id, "placement_id": placement["placement_id"],
                "operator": "安装台-王工", "occurred_at": "2026-12-08T10:30:00"})
            check(status == 201, f"台端登记实际铺设 {pid}", laid)
        installed = {p["piece_id"] for p in get(url_i, "/api/state")[1]["state"]["installed"]}
        check(installed == {"A-L-01", "A-L-02", "B-RM-2", "B-RM-3"},
              "四片实铺覆盖整个展区", sorted(installed))

        section("R5. 登记未涉及材料：同模板 B-X-02、邻片同款 A-D-01")
        status, body = post(url_b, "/api/pieces",
                            {"piece_id": "B-X-02", "template_id": "T-BX", "serial": "B-X-02"})
        check(status == 201, "B 登记同模板备用片 B-X-02", body)
        post(url_a, "/api/templates", template_ad())
        status, body = post(url_a, "/api/pieces",
                            {"piece_id": "A-D-01", "template_id": "T-AD", "serial": "A-D-01"})
        check(status == 201, "A 登记未涉及双格片 A-D-01", body)

        section("R6. 断线开案：B 站以 RC-2026-001 + RET-B-X-01 五个基准格登记追缴")
        node_i.stop()
        check(request("GET", url_i + "/health", timeout=2)[0] == 0, "安装台已停止（断线）")
        case_payload = {
            "case_id": "RC-2026-001",
            "return_id": "RET-B-X-01",
            "cells": [[0, 0], [1, 0], [2, 0], [0, 1], [1, 1]],
            "reason": "返库纸毯 RET-B-X-01 五格压错图案，全链追缴",
            "operator": "B站质检-周",
            "occurred_at": "2026-12-08T11:00:00",
        }
        status, opened = post(url_b, "/api/recalls", case_payload)
        check(status == 201 and opened.get("idempotent") is False, "B 站开案 RC-2026-001", opened)
        check(opened.get("sync", {}).get("synced") is False,
              "安装台不可达，案件同步保留为待补传", opened.get("sync"))
        case0 = opened["case"]
        todos0 = {t["item_key"]: t for t in case0["todos"]}
        check(set(todos0) == {"piece:B-RM-1", "piece:B-RM-2", "piece:B-RM-3",
                              "return_cell:RET-B-X-01:0,1"},
              "开案即列出四笔实际隔离待办（两个持有端）", sorted(todos0))
        check(todos0["piece:B-RM-1"]["holder"] == "maker_inventory"
              and todos0["piece:B-RM-2"]["holder"] == "install"
              and todos0["piece:B-RM-3"]["holder"] == "install"
              and todos0["return_cell:RET-B-X-01:0,1"]["holder"] == "maker_return_stock",
              "待办按持有端分流：B 站库存 / 安装台 / B 站返库格")
        scraps = case0["credentials"]["scrap_records"]
        check(len(scraps) == 1 and scraps[0]["cell"] == [1, 0] and scraps[0]["job_id"] == "JOB-B1",
              "已报废格 (1,0) 凭 JOB-B1 原记录交代，无需隔离", scraps)
        check(case0["coverage"]["install_status"] == "unconfirmed",
              "开案即显示覆盖未确认")
        trace20 = case0["trace"]["2,0"]
        check([s["step"] for s in trace20] == ["return_cell", "remake_consume", "piece"]
              and trace20[1]["job_id"] == "JOB-B2" and trace20[2]["piece_id"] == "B-RM-2",
              "基准格 (2,0) 去向可逐格核对：RET-B-X-01 → JOB-B2 → B-RM-2", trace20)
        item_keys = set(todos0) | {i["item_key"] for i in case0["items"]}
        check("return_cell:RET-B-X-01:2,0" not in item_keys
              and "return_cell:RET-B-X-01:0,0" not in item_keys,
              "已转入后继的格不再派给历史父片（追缴命中新片而非旧返库格）")
        replay_open = post(url_b, "/api/recalls", case_payload)
        check(replay_open[0] == 201 and replay_open[1].get("idempotent") is True
              and len(replay_open[1]["case"]["items"]) == len(case0["items"]),
              "开案重送幂等，不多派一件")
        changed = post(url_b, "/api/recalls", dict(case_payload, cells=[[0, 0]]))
        check(changed[0] == 409 and changed[1]["body"]["code"] == "idempotency_conflict",
              "同案件号改内容开案冲突", changed[1])

        section("R7. 开案后制作站立即停止：领单绑定、新移交、再制普通耗用/报废")
        status, blocked_bind = post(url_b, "/api/claims/bind", {
            "claim_id": "C-BLOCK-1", "target": "某领取人", "piece_ids": ["B-RM-1"]})
        check(status == 409 and blocked_bind["body"]["code"] == "recall_hold",
              "所涉实片 B-RM-1 停止领单绑定", blocked_bind)
        status, blocked_handoff = post(url_b, "/api/handoffs", {
            "claim_id": "C-BLOCK-1", "target": "某领取人", "piece_ids": ["B-RM-1"],
            "receipt_token": "tok-block"})
        check(status == 409 and blocked_handoff["body"]["code"] == "recall_hold",
              "所涉实片 B-RM-1 停止新移交", blocked_handoff)
        status, blocked_remake = post(url_b, "/api/remakes", {
            "job_id": "JOB-BLOCKED-CELL",
            "inputs": [{"kind": "block", "block_id": "x", "return_id": "RET-B-X-01",
                        "cells": [[0, 1]]}],
            "outputs": [{"piece_id": "B-RM-NEVER", "template_id": "T-RM-NEVER",
                         "blocks": [{"block_id": "x", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "N", "color": "c"},
                             {"cell": [0, 0], "side": "S", "color": "c"},
                             {"cell": [0, 0], "side": "E", "color": "c"},
                             {"cell": [0, 0], "side": "W", "color": "c"}]}]})
        check(status == 409 and blocked_remake["body"]["code"] == "recall_hold",
              "所涉返库格 (0,1) 拦住再制普通耗用", blocked_remake)
        status, blocked_whole = post(url_b, "/api/remakes", {
            "job_id": "JOB-BLOCKED-WHOLE",
            "inputs": [{"kind": "whole_piece", "piece_id": "B-RM-1"}],
            "outputs": [{"piece_id": "B-RM-NEVER2", "template_id": "T-RM-NEVER2",
                         "blocks": [{"block_id": "whole-0", "anchor": [0, 0]}]}]})
        check(status == 409 and blocked_whole["body"]["code"] == "recall_hold",
              "所涉实片 B-RM-1 拦住整片回炉", blocked_whole)
        status, spare_bind = post(url_b, "/api/claims/bind", {
            "claim_id": "C-SPARE", "target": "另一领取人", "piece_ids": ["B-X-02"]})
        check(status == 200, "仅同模板的 B-X-02 不受牵连，正常绑定", spare_bind)
        spare_b_token = spare_bind["claim_receipt"]["receipt_token"]
        status, ad_bind = post(url_a, "/api/claims/bind", {
            "claim_id": "C-SPARE-A", "target": "另一领取人", "piece_ids": ["A-D-01"]})
        check(status == 200, "未涉及的 A-D-01 正常绑定（未涉及材料按原流程办理）", ad_bind)
        spare_a_token = ad_bind["claim_receipt"]["receipt_token"]

        section("R8. 断线期间安装台按已知状态工作：真实拆除 B-RM-2 并发起返库")
        node_b.stop()
        check(request("GET", url_b + "/health", timeout=2)[0] == 0, "制作站 B 已停止")
        node_i.restart()
        check(get(url_i, "/api/recalls")[1].get("cases") == [],
              "安装台重启后尚不知晓案件（各自按已知案件状态工作）")
        status, removed2 = post(url_i, "/api/install/remove", {
            "piece_id": "B-RM-2", "operator": "安装台-王工",
            "reason": "台端自检发现压花不符，先行拆除", "occurred_at": "2026-12-08T11:20:00"})
        check(status == 200, "确认前发生的真实拆除：B-RM-2 拆下（事后仍然有效）", removed2)
        status, pending_ret = post(url_i, "/api/returns", {
            "return_id": "RET-B-RM-2", "piece_id": "B-RM-2",
            "operator": "安装台-返库组", "occurred_at": "2026-12-08T11:25:00"})
        check(status == 502 and pending_ret.get("status") == "pending",
              "B 不可达：B-RM-2 返库交接保留为待续办（交接未查清）", pending_ret)

        section("R9. 恢复：案件同步到安装台，旧移交回执补传保留为历史")
        node_b.restart()
        case_after_restart = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_after_restart["status"] == "open"
              and len(case_after_restart["todos"]) == 4,
              "B 站重启后案件与四笔待办仍在", case_after_restart["todos"])
        status, sync1 = post(url_b, "/api/recalls/RC-2026-001/sync", {})
        check(status == 200 and sync1.get("synced") is True, "案件补传安装台成功", sync1)
        case_synced = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_synced["coverage"]["install_status"] == "unconfirmed",
              "安装台已接收尚未确认：仍显示覆盖未确认")
        install_case = get(url_i, "/api/recalls/RC-2026-001")[1]["case"]
        check(install_case["status"] == "received"
              and {p["piece_id"] for p in install_case["affected_pieces"]}
              == {"B-RM-1", "B-RM-2", "B-RM-3"},
              "安装台案件视图列出受影响实片", install_case["affected_pieces"])
        status, sync_b = post(url_b, "/api/sync/flush", {})
        check(status == 200 and handoff_b_receipt["handoff_id"] in sync_b.get("sent", []),
              "较晚才传到的旧 C-2026-102 移交回执补传成功", sync_b)
        claim2_after = get(url_i, "/api/claims/C-2026-102")[1]["claim"]
        handed = {p["piece_id"] for p in claim2_after["pieces"] if p["binding_status"] == "handed"}
        check(handed == {"A-L-02", "B-RM-2", "B-RM-3"},
              "旧回执保留为历史：C-2026-102 三片全部记为已移交",
              claim2_after["receipts"])
        status, replay_ingest = post(url_i, "/api/receipts/ingest", handoff_b_receipt)
        check(status == 200 and replay_ingest.get("idempotent") is True,
              "旧回执重送幂等，不重复登记")

        section("R10. 接收案件即暂停：已铺片不被自动移走，受影响片不能再铺/再领")
        status, solve_pause = post(url_i, "/api/plans/solve",
                                   {"claim_ids": ["C-2026-101", "C-2026-102"], "create_plan": False})
        pause_plan = solve_pause["plan"]
        fixed_ids = {p["piece_id"] for p in pause_plan["fixed_placements"]}
        check("B-RM-3" in fixed_ids and "B-RM-2" not in fixed_ids,
              "暂停不把已铺片自动移走：B-RM-3 仍为固定已铺片", fixed_ids)
        occupied = {tuple(c) for p in pause_plan["placements"] for c in p["cells"]}
        check((1, 1) in occupied and all((1, 1) not in {tuple(c) for c in p["cells"]}
                                         for p in pause_plan["new_placements"]),
              "补铺方案不能占用已铺片 (1,1) 的位置")
        excluded_reasons = {x["piece_id"]: x["reason"] for x in pause_plan["eligibility"]["excluded"]}
        check(excluded_reasons.get("B-RM-1", "").startswith("recall_case")
              and excluded_reasons.get("B-RM-3", "") == "already_installed",
              "受影响待铺片从备选中排除", excluded_reasons)
        status, lay_old = post(url_i, "/api/install/lay", {
            "plan_id": plan2_id,
            "placement_id": placement_by_piece(plan2, "B-RM-2")["placement_id"]})
        check(status == 409 and lay_old["body"]["code"] == "recall_hold",
              "旧方案不能再据此铺设受影响片 B-RM-2", lay_old)
        status, claim_blocked = post(url_i, "/api/claims", {
            "claim_id": "C-BLOCKED", "target": "某领取人",
            "items": [{"maker_id": "B", "piece_id": "B-RM-1"}]})
        check(status == 409 and claim_blocked["body"]["code"] == "recall_hold",
              "旧目录/新领单不能再领用受影响片 B-RM-1", claim_blocked)

        section("R11. 交接未查清：任何一端都不能把在途材料当成已隔离")
        status, iso_remote_early = post(url_i, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM2-EARLY", "piece_id": "B-RM-2", "operator": "安装台-王"})
        check(status == 409 and iso_remote_early["body"]["code"] == "handover_unclear",
              "B-RM-2 返库交接未查清，安装台不能登记隔离", iso_remote_early)
        status, iso_local_early = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM2-LOCAL", "item": {"kind": "piece", "piece_id": "B-RM-2"}})
        check(status == 409 and iso_local_early["body"]["code"] == "not_held_here",
              "B-RM-2 不在制作站手中，制作站也不能当成已隔离", iso_local_early)
        status, iso_laid = post(url_i, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM3-EARLY", "piece_id": "B-RM-3", "operator": "安装台-王"})
        check(status == 409 and iso_laid["body"]["code"] == "piece_still_laid",
              "B-RM-3 仍铺在地上：须先实际拆除才能确认隔离", iso_laid)

        section("R12. 此前开始的返库续办完成：按制作站实际收下的返库格跟踪")
        status, flush_ret = post(url_i, "/api/returns/flush", {})
        check(status == 200 and "RET-B-RM-2" in flush_ret.get("sent", []),
              "断线前开始的返库交接续办完成（确认前开始，允许完成）", flush_ret)
        stock_rm2 = get(url_b, "/api/returns/RET-B-RM-2")[1]["return"]
        check(stock_rm2["available_cells"] == [[0, 0]],
              "B 站实际收下 B-RM-2 实物，按返库格 (0,0) 记账", stock_rm2)
        case_moved = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        items_moved = {i["item_key"]: i for i in case_moved["items"]}
        check(items_moved["piece:B-RM-2"]["status"] == "moved",
              "整片条目转为历史去向（材料已转入后继条目）", items_moved["piece:B-RM-2"])
        check(items_moved["return_cell:RET-B-RM-2:0,0"]["status"] == "pending"
              and items_moved["return_cell:RET-B-RM-2:0,0"]["holder"] == "maker_return_stock",
              "新待办：追缴到 RET-B-RM-2 的 (0,0) 格（按实际收下的返库格跟踪）",
              items_moved["return_cell:RET-B-RM-2:0,0"])
        check(case_moved["case_version"] == 2, "案件版本随去向变化升级", case_moved["case_version"])
        status, sync2 = post(url_b, "/api/recalls/RC-2026-001/sync", {})
        check(status == 200 and sync2.get("case_version") == 2, "更新后的案件再同步安装台", sync2)
        install_case2 = get(url_i, "/api/recalls/RC-2026-001")[1]["case"]
        check(install_case2["case_version"] == 2
              and any(r["return_id"] == "RET-B-RM-2" for r in install_case2["affected_returns"]),
              "安装台按新版本案件工作", install_case2["affected_returns"])

        section("R13. 安装台持有端：实际拆除后登记隔离，断线续办同步回制作站")
        status, removed3 = post(url_i, "/api/install/remove", {
            "piece_id": "B-RM-3", "operator": "安装台-王工",
            "reason": "案件追缴，拆除待隔离", "occurred_at": "2026-12-08T11:50:00"})
        check(status == 200, "实际拆除 B-RM-3（确认前的拆除仍然有效）", removed3)
        node_b.stop()
        status, iso_rm3 = post(url_i, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM3", "piece_id": "B-RM-3",
            "operator": "安装台-王", "occurred_at": "2026-12-08T11:55:00"})
        check(status == 201 and iso_rm3.get("sync") == "pending",
              "安装台核实实物后登记隔离；制作站不可达时同步保留待续办", iso_rm3)
        node_b.restart()
        status, flush_recall = post(url_i, "/api/recalls/flush", {})
        check(status == 200 and "isolation:ISO-RM3" in flush_recall.get("sent", []),
              "恢复后补传隔离登记到制作站", flush_recall)
        case_iso = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        items_iso = {i["item_key"]: i for i in case_iso["items"]}
        check(items_iso["piece:B-RM-3"]["status"] == "isolated",
              "B-RM-3 隔离凭据同步回制作站，条目转为已隔离", items_iso["piece:B-RM-3"])
        check(get(url_b, "/api/pieces/B-RM-3")[1]["piece"]["status"] == "isolated",
              "制作站台账：B-RM-3 永久标记隔离")
        status, iso_replay = post(url_i, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM3", "piece_id": "B-RM-3"})
        check(status == 201 and iso_replay.get("idempotent") is True,
              "隔离登记重送幂等，不覆盖已确认凭据", iso_replay)

        section("R14. 制作站持有端：核实实物后逐笔登记隔离")
        status, iso1 = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM1", "item": {"kind": "piece", "piece_id": "B-RM-1"},
            "operator": "B站仓库-赵", "occurred_at": "2026-12-08T12:05:00"})
        check(status == 201 and iso1.get("idempotent") is False,
              "登记隔离 B-RM-1（制作站库存整片）", iso1)
        status, iso2 = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-CELL-01",
            "item": {"kind": "return_cell", "return_id": "RET-B-X-01", "cell": [0, 1]},
            "operator": "B站仓库-赵", "occurred_at": "2026-12-08T12:06:00"})
        check(status == 201, "登记隔离 RET-B-X-01 基准格 (0,1)（追缴到格）", iso2)
        status, iso3 = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-CELL-RM2",
            "item": {"kind": "return_cell", "return_id": "RET-B-RM-2", "cell": [0, 0]},
            "operator": "B站仓库-赵", "occurred_at": "2026-12-08T12:07:00"})
        check(status == 201, "登记隔离 RET-B-RM-2 基准格 (0,0)（返库续办收到的实物）", iso3)
        replay_iso = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM1", "item": {"kind": "piece", "piece_id": "B-RM-1"}})
        check(replay_iso[0] == 201 and replay_iso[1].get("idempotent") is True,
              "制作站隔离重送幂等")
        reuse = post(url_b, "/api/recalls/RC-2026-001/isolations", {
            "isolation_id": "ISO-RM1",
            "item": {"kind": "return_cell", "return_id": "RET-B-X-01", "cell": [0, 1]}})
        check(reuse[0] == 409 and reuse[1]["body"]["code"] == "idempotency_conflict",
              "同一隔离号不能改派另一条目", reuse[1])
        case_all_iso = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_all_iso["todos"] == [],
              "全部待办清零：四笔隔离 + 一笔历史报废凭据", case_all_iso["credentials"])
        check(len(case_all_iso["credentials"]["isolations"]) == 4
              and len(case_all_iso["credentials"]["scrap_records"]) == 1,
              "实绩凭据齐备：4 笔隔离登记 + 1 笔报废台账")

        section("R15. 覆盖未确认不能结案；安装台确认（回执丢失可续办）")
        status, close_early = post(url_b, "/api/recalls/RC-2026-001/close", {})
        check(status == 409 and close_early.get("code") == "recall_not_closable"
              and [b["code"] for b in close_early["blockers"]] == ["install_not_confirmed"],
              "制作站账面已无待办，但安装台尚未确认覆盖：不能结案", close_early)
        case_unconfirmed = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_unconfirmed["coverage"]["install_status"] == "unconfirmed",
              "案件必须显示覆盖未确认（即使制作站账面已找不到待办）")
        node_b.stop()
        status, confirm = post(url_i, "/api/recalls/RC-2026-001/confirm",
                               {"operator": "安装台-台长", "confirmed_at": "2026-12-08T12:20:00"})
        check(status == 200 and confirm.get("install_status") == "confirmed"
              and confirm.get("ack") == "pending",
              "安装台确认覆盖；制作站不可达，确认回执保留待续办", confirm)
        status, confirm_replay = post(url_i, "/api/recalls/RC-2026-001/confirm",
                                      {"operator": "安装台-台长"})
        check(status == 200 and confirm_replay.get("idempotent") is True,
              "确认重送幂等", confirm_replay)
        node_b.restart()
        status, sync3 = post(url_b, "/api/recalls/RC-2026-001/sync", {})
        check(status == 200, "制作站重启后重新同步案件", sync3)
        case_confirmed = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_confirmed["coverage"]["install_status"] == "confirmed",
              "制作站经同步得知安装台已确认覆盖", case_confirmed["coverage"])
        status, flush_ack = post(url_i, "/api/recalls/flush", {})
        check(status == 200 and "ack:RC-2026-001" in flush_ack.get("sent", []),
              "安装台补传确认回执（重送幂等）", flush_ack)

        section("R16. 确认后：不再为受影响片新办普通返库；结案")
        status, return_blocked = post(url_i, "/api/returns", {
            "return_id": "RET-B-RM-3", "piece_id": "B-RM-3"})
        check(status == 409 and return_blocked["body"]["code"] in {"recall_hold", "recall_isolated"},
              "确认后不再为受影响片 B-RM-3 新办普通返库", return_blocked)
        status, close = post(url_b, "/api/recalls/RC-2026-001/close",
                             {"operator": "B站追缴经办", "closed_at": "2026-12-08T12:30:00"})
        check(status == 200 and close["case"]["status"] == "closed",
              "覆盖已确认 + 交接已查清 + 凭据齐备：制作站结案", close.get("blockers"))
        status, close_replay = post(url_b, "/api/recalls/RC-2026-001/close", {})
        check(status == 200 and close_replay.get("idempotent") is True, "结案重送幂等")
        node_b.restart()
        case_closed = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_closed["status"] == "closed" and case_closed["closed_at"],
              "制作站重启后结案状态仍在", case_closed["closed_at"])

        section("R17. 隔离材料永久退出；未涉及材料原流程；历史记录保留原样")
        status, bind_iso = post(url_b, "/api/claims/bind", {
            "claim_id": "C-TOO-LATE", "target": "某人", "piece_ids": ["B-RM-1"]})
        check(status == 409, "已隔离 B-RM-1 永久退出领用", bind_iso)
        status, remake_iso = post(url_b, "/api/remakes", {
            "job_id": "JOB-TOO-LATE",
            "inputs": [{"kind": "block", "block_id": "x", "return_id": "RET-B-X-01",
                        "cells": [[0, 1]]}],
            "outputs": [{"piece_id": "B-RM-NEVER3", "template_id": "T-RM-NEVER3",
                         "blocks": [{"block_id": "x", "anchor": [0, 0]}],
                         "cut_edges": [
                             {"cell": [0, 0], "side": "N", "color": "c"},
                             {"cell": [0, 0], "side": "S", "color": "c"},
                             {"cell": [0, 0], "side": "E", "color": "c"},
                             {"cell": [0, 0], "side": "W", "color": "c"}]}]})
        check(status == 409, "已隔离返库格 (0,1) 永久退出再制", remake_iso)
        status, lay_iso = post(url_i, "/api/install/lay", {
            "plan_id": plan2_id,
            "placement_id": placement_by_piece(plan2, "B-RM-3")["placement_id"]})
        check(status == 409, "已隔离 B-RM-3 永久退出铺设", lay_iso)
        stock_final = get(url_b, "/api/returns/RET-B-X-01")[1]["return"]
        cell_states = {tuple(c["cell"]): c["state"] for c in stock_final["cells"]}
        check(cell_states[(0, 1)] == "isolated" and cell_states[(1, 0)] == "scrapped",
              "返库台账保留隔离/报废终态", cell_states)
        # 未涉及材料仍按原流程办理：同模板 B-X-02 与 A-D-01 正常移交。
        status, spare_handoff = post(url_b, "/api/handoffs", {
            "claim_id": "C-SPARE", "target": "另一领取人", "piece_ids": ["B-X-02"],
            "receipt_token": spare_b_token})
        check(status == 201, "同模板 B-X-02 不受牵连，正常移交", spare_handoff)
        status, ad_handoff = post(url_a, "/api/handoffs", {
            "claim_id": "C-SPARE-A", "target": "另一领取人", "piece_ids": ["A-D-01"],
            "receipt_token": spare_a_token})
        check(status == 201, "相邻展区的 A-D-01 不受牵连，正常移交", ad_handoff)
        # 已发生的领用、铺拆和再制记录保留原样。
        claim1_final = get(url_i, "/api/claims/C-2026-101")[1]["claim"]
        check({p["piece_id"] for p in claim1_final["pieces"]} == {"A-L-01", "B-X-01"},
              "旧领单 C-2026-101 保持原样", claim1_final["pieces"])
        events = get(url_i, "/api/install/events")[1]["events"]
        laid_pieces = {e["detail"].get("piece_id") for e in events if e["kind"] == "laid"}
        removed_pieces = {e["detail"].get("piece_id") for e in events if e["kind"] == "removed"}
        check({"A-L-01", "A-L-02", "B-RM-2", "B-RM-3", "B-X-01"} <= laid_pieces
              and {"B-X-01", "B-RM-2", "B-RM-3"} <= removed_pieces,
              "铺设/拆除事件台账完整保留", {"laid": sorted(laid_pieces),
                                          "removed": sorted(removed_pieces)})
        jobs_final = get(url_b, "/api/remakes")[1]["jobs"]
        check({j["job_id"] for j in jobs_final} == {"JOB-B1", "JOB-B2", "JOB-B3"},
              "再制台账保留原样（含被拦阻失败不记账）", jobs_final)
        case_final = get(url_b, "/api/recalls/RC-2026-001")[1]["case"]
        check(case_final["trace"]["1,1"][-1]["piece_id"] == "B-RM-3"
              and case_final["trace"]["0,1"][-1]["step"] == "return_cell",
              "结案后逐格去向仍可核对", case_final["trace"])
        event_kinds = {e["kind"] for e in case_final["events"]}
        check({"opened", "install_confirmed", "item_isolated", "closed"} <= event_kinds,
              "案件生命周期事件台账完整", sorted(event_kinds))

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
        print("SCENARIO_PASS: recall case opened on one return batch, material traced across")
        print("               remake/rotation/re-return to different holders, offline actions,")
        print("               late receipt replay, isolation at both ends and closing conditions")
        print("               all verified over real HTTP.")
        return 0
    finally:
        for node in nodes:
            node.stop()


if __name__ == "__main__":
    raise SystemExit(main())
