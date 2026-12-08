# 拼接纸毯：两家制作站 + 安装台（Python / SQLite / HTTP）

一个零第三方依赖的可运行实现。两家制作站和安装台都是独立 HTTP 进程，各自拥有独立
SQLite 数据库文件，可随时重启；安装台求解整数格拼接方案，并以台端 `lay/remove`
事件作为实际铺设和拆除的唯一事实来源。

## 1. 需求落点

| 需求 | 实现位置与行为 |
| --- | --- |
| 多家工作室、独立数据库、可重启进程 | `paper_carpet/maker_server.py` 启动制作站 A/B；`paper_carpet/install_server.py` 启动安装台。每个进程使用独立 SQLite 文件，重启后模板、实片、绑定、移交、铺设/拆除历史仍在。 |
| 整数格登记外框、检修空格、必接纹样边 | `POST /api/zones` 接收 `bounds`、`frame_cells`、`outer_frame.edges`、`maintenance_cells`、`mandatory_seams`。坐标均为整数 `[x,y]`。 |
| 模板指定格形、每条外边逐格颜色、允许旋转/翻面 | `geometry.validate_template()` 校验连通格形，并要求 `edge_colors` 恰好覆盖全部外边；支持 `allowed_transforms` 显式 D4 变换，或 `allowed_rotations + allow_flip` 简写。 |
| 找覆盖所需格、外边和接边均匹配且使用可领实片的配置 | `solver.solve_configuration()` 使用 MRV 回溯 + 精确覆盖；校验外框颜色、相邻裁片共边颜色、必接边必须落在两个不同实片之间，并保证同一实片不会被选用两次。 |
| 无解/冲突说明 | 返回 `complete:false`、`status:"no_solution"`、`conflicts[]`、`gaps[]` 和死路诊断；已铺片冲突返回 `manual_removals[]`。 |
| 裁片绑定单个领用目标 | 制作站 `POST /api/claims/bind` 在 SQLite 事务中检查 `piece.bound_claim_id`；同一实片不能绑定第二个领单，已移交实片也不能被另一领单占用。 |
| 断线仍可记录向持领取单者移交 | 制作站 `POST /api/handoffs` 只写本站 SQLite，不依赖安装台在线；可用领取回执 token 校验。安装台不可达时 `POST /api/sync/flush` 返回 502，但本地移交已保留。 |
| 旧回执重送幂等，且不能扩大当前配置 | 移交回执按 `receipt_id/handoff_id` 幂等；安装台 `POST /api/receipts/ingest` 只更新回执中精确列出的 `(maker_id,piece_id)`。旧回执不会创建新计划，也不会把别的实片加入旧领单。 |
| 实际铺设/拆除以台端发生为准 | 求解只生成 `plans`；只有 `POST /api/install/lay` 写 `lay_events` 和 `placement_states.state='laid'`。只有 `POST /api/install/remove` 写拆除事件并把状态改为 `removed`，随后求解才释放格位。 |
| 改检修口/发现缺损后尽量只改未铺部分 | 求解始终把当前 `state='laid'` 的片作为固定约束；未铺旧计划自动废弃。若新检修口压到已铺片或已铺片缺损，返回需人工拆除的片和缺口；实际拆除后再求解可使用备用实片补铺。 |
| 退场实片返库，同一拆除只入库一次 | 安装台 `POST /api/returns` 只对 `state='removed'` 的实片建交接，按 `(制作站, 实片标识)` 对应到那次真实拆除（`removal_event_id` 唯一）。制作站 `POST /api/returns` 凭实际铺设留存的**不可变实物快照**（格形+逐外边色）验收，同号/同拆除重送幂等；快照不符或非本站片返回 409。返库片立即离开正常目录，旧计划不能让它再次入场。 |
| 后来的模板修改不能改变已返库纸 | 返库时把实片真实格形、每条外边颜色和允许朝向固化到 `return_stock.physical_snapshot_json`；制作站只对该快照做同构校验，模板后续改写不影响这块纸。再制片返库沿用其出库前的格形、边色和朝向，并保留完整来源链。 |
| 实际再制：裁连通格块、直角旋转、平移、多片拼接 | 制作站 `POST /api/remakes` 登记一次再制：输入本站返库片上的共边连通格块（或未绑定领单的再制库存整片），经平移和 90/180/270 度直角旋转放入新片；可多块拼成一片、一次裁出多片。输出片必须共边连通且无重叠；原有外边随材料保留颜色，裁开的单位边由工人逐边录色，拼接两侧边色必须一致。 |
| 每格只能耗用或报废一次，失败整体回滚 | 返库片按“返库编号+基准格位”逐格记账（`return_cells`），再制在单条 SQLite 事务内把格位置为 `consumed/scrapped`；同号同内容幂等、同号改内容 409。任一校验失败都不扣任何材料、不登记任何产出。未用格可继续按原编号坐标裁取，或在本次明确报废；整片回炉时未进入输出的格必须明确报废。 |
| 领单绑定先办成则不能再制，回炉片不可重复领用 | 已 `bound/handed_over` 的再制库存片不能作为再制输入（409 `piece_claim_bound`）；回炉耗用的原片状态变 `consumed/scrapped` 并离开目录，安装台求解和 `/lay` 都以 `piece_returned_to_stock` 排除，旧交接、旧目录、旧计划都无法让已耗材料重新可领。 |
| 逐格来源可跨多次裁分/旋转/拼接核对 | 每个新编号实片在 `piece_provenance` 按输出格记录最初返库片、基准格位和完整变换链；再制片再次裁拼或整片回炉时链条继续追加，重启后 `GET /api/pieces/{id}/provenance` 与 `remake_consumptions` 台账仍可核对。 |
| 追缴办理：从问题格开案，追到实物，登记隔离，满足条件结案 | 制作站 `POST /api/recalls` 以案件号 + 本站一笔最初返库编号 + 基准格坐标开案；`paper_carpet/recall.py` 沿 `return_cells`/`remake_consumptions`/`piece_provenance`/再返库记录追溯每格当前去向：可裁返库料追缴到格，含问题格的成品（站库存/已绑定/已移交/已铺）整片追缴，已报废格凭 `remake_consumptions` 原记录交代；已转入后继的格不再派给历史父片，仅同模板或相邻实片不受牵连。 |
| 开案即停：领单绑定、新移交、再制普通耗用/报废 | 制作站在 `bind_claim`/`record_handoff`/`register_remake` 中检查未结案件持有（`recall_hold` 409）；未涉及材料（同模板备用片、相邻片、其他返库）仍按原流程办理。 |
| 安装台接收并确认案件；待铺受影响片排除，旧目录/旧领单/旧方案不能再领用或铺设 | 安装台 `POST /api/recalls/ingest` 按 `(maker_id, case_id)` 与案件版本幂等接收；接收即暂停：`build_candidates`/`record_lay`/`create_claim` 排除受影响片；已铺片保持固定约束，暂停不自动移走已铺片、补铺方案也不占用其位置。`POST /api/recalls/{case_id}/confirm` 确认覆盖后，`create_return` 拒办受影响片的新普通返库（409），此前开始的返库交接仍走 `sync/flush` 续办完成。 |
| 两端断线各按已知案件状态工作；确认前真实铺拆有效；旧回执保留为历史 | 案件通知、确认回执、隔离登记都是幂等事件，断线时各记各账，恢复后经 `/api/recalls/{id}/sync`、`/api/recalls/flush` 续办；安装台确认前发生的真实铺设/拆除仍是事实，较晚才到的旧移交回执照常幂等入库。安装台未确认时，案件 `coverage.install_status` 恒为 `unconfirmed`——即使制作站账面已找不到待办。 |
| 查询案件列出隔离待办、持有端/待核交接、实绩凭据；持有端核实后登记隔离 | `GET /api/recalls/{case_id}` 返回 `todos`（按持有端给出办理动作）、`handovers_pending`、`credentials`（隔离登记 + 报废台账 + 已收返库）、逐格 `trace` 与 `closable` 结案条件。制作站 `POST /api/recalls/{id}/isolations` 登记本站实物；安装台 `POST /api/recalls/{id}/isolations` 登记台端实物（仍铺着的须先实际拆除，返库交接未查清时 409），再幂等同步回制作站。交接未查清时任何一端都不能当成已隔离。 |
| 隔离材料永久退出；结案需覆盖确认 + 交接查清 + 凭据齐备 | 隔离后实片 `status='isolated'`、返库格 `state='isolated'`，永久退出领用/铺设/再制/普通返库。`POST /api/recalls/{id}/close` 只在安装台已确认覆盖、无待隔离条目（报废格凭原记录交代）时结案，否则 409 并列出 `blockers`；开案/同步/隔离/结案全部幂等，答复丢失或进程重启后可续办，重送不多派一件、不覆盖已确认凭据。 |
| 两家制作站、独立重启、已铺限制补铺的真实 HTTP 场景 | `scenario.py` 自动启动三个真实子进程、分配空闲端口、登记数据、重启 A/B/安装台、模拟断线移交、重放回执、铺设/拆除、改检修口、缺损替换、无解测试，并完整覆盖返库→分次再制→再制片再裁拼→整片回炉→竞争领用隔离；当前为 **132 项 HTTP 断言全部通过**。 |
| 追缴真实 HTTP 场景：一笔来源分流到不同持有端 | `scenario_recall.py` 自动启动三进程：B 站 5 格实片返库后分流（再制片留站库存 / 两片铺到安装台 / 一格报废 / 一格留返库），断线开案、断线期间安装台真实拆除并发起返库、旧移交回执补传、返库续办按实际收下格跟踪、两端分别登记隔离、覆盖确认回执丢失续办、结案条件逐项验证；当前为 **112 项 HTTP 断言全部通过**。 |

## 2. 目录

```text
paper-carpet/
├── scenario.py                     # 真实 HTTP 端到端场景（铺设/返库/再制）
├── scenario_recall.py              # 真实 HTTP 追缴场景（开案/断线/隔离/结案）
├── run_scenario.sh                 # 运行铺设场景
├── scripts/run_checks.sh           # 编译 + 单元测试 + 两个 HTTP 场景
├── paper_carpet/
│   ├── geometry.py                 # 整数格、D4 变换、模板校验、边 ID
│   ├── solver.py                   # 精确覆盖/边匹配/续铺冲突求解器
│   ├── remanufacture.py            # 实物快照、直角旋转、再制裁拼校验与来源链
│   ├── recall.py                   # 追缴追溯：从基准格到当前去向（纯读取）
│   ├── db.py                       # 三个独立 SQLite schema（含返库/再制/追缴迁移）
│   ├── http_common.py              # stdlib JSON HTTP 服务/客户端
│   ├── maker_server.py             # 制作站进程（模板/实片/领单/移交/返库/再制/追缴）
│   ├── install_server.py            # 安装台进程（分区/求解/领单/回执/铺拆/返库/追缴）
│   └── scenario_data.py            # 两家工作室的模板、实片、分区数据
└── tests/
    ├── test_geometry_solver.py     # 求解、旋转、缺损、拆除、无解测试
    ├── test_maker_service.py       # 唯一绑定、幂等移交、重启持久化测试
    ├── test_remanufacture.py       # 返库幂等、快照防篡改、裁拼/接边/回炉/来源链测试
    └── test_recall.py              # 追缴开案/追溯/限制/隔离/结案/安装台暂停测试
```

运行场景后会生成：

```text
data/scenario-runs/<时间戳-随机>/
├── maker-a.sqlite3[-wal/-shm]
├── maker-b.sqlite3[-wal/-shm]
├── install.sqlite3[-wal/-shm]
├── maker-a.log / maker-b.log / install.log
└── scenario-summary.json
```

这些数据库就是场景中三个进程实际使用的独立数据库。

## 3. 快速运行

要求 Python 3.10+，仅使用标准库。

```bash
cd /workspace/paper-carpet

# 完整检查：编译、40 个单元/服务测试、132 项铺设场景断言 + 112 项追缴场景断言
./scripts/run_checks.sh

# 只运行真实 HTTP 铺设场景
./run_scenario.sh
# 或
python3 -u scenario.py

# 只运行真实 HTTP 追缴场景
python3 -u scenario_recall.py
```

成功结尾为：

```text
CHECK SUMMARY: 132 passed, 0 failed
SCENARIO_PASS: two maker stations, independent restarts, offline handoff/receipt replay,
               constrained replanning, real lay/remove and conflict reporting all verified.
CHECK SUMMARY: 112 passed, 0 failed
SCENARIO_PASS: recall case opened on one return batch, material traced across
               remake/rotation/re-return to different holders, offline actions,
               late receipt replay, isolation at both ends and closing conditions
               all verified over real HTTP.
```

也可以单独运行测试：

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

## 4. 手动启动三个进程

终端 1 — 制作站 A：

```bash
python3 -m paper_carpet.maker_server \
  --db data/manual-maker-a.db --port 18101 \
  --studio-id A --name "一号制作站" \
  --install-url http://127.0.0.1:18200
```

终端 2 — 制作站 B：

```bash
python3 -m paper_carpet.maker_server \
  --db data/manual-maker-b.db --port 18102 \
  --studio-id B --name "二号制作站" \
  --install-url http://127.0.0.1:18200
```

终端 3 — 安装台：

```bash
python3 -m paper_carpet.install_server \
  --db data/manual-install.db --port 18200 \
  --maker A=http://127.0.0.1:18101 \
  --maker B=http://127.0.0.1:18102
```

进程重启时重复同一命令即可；SQLite 文件中的记录不会丢失。

## 5. 核心 HTTP API

### 制作站

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 进程与数据库健康检查 |
| `POST /api/templates` | 登记/更新模板；服务端校验格形和全部外边颜色 |
| `GET /api/templates` | 列出本站模板 |
| `POST /api/pieces` | 登记实际裁片：`{piece_id,template_id,serial}` |
| `GET /api/catalog` | 返回本站 studio、模板和实际裁片（含模板快照与绑定状态） |
| `GET /api/pieces/{piece_id}` | 查询单片 |
| `POST /api/pieces/{piece_id}/defect` | 制作站标记缺损 |
| `POST /api/claims/bind` | 安装台把若干实片绑定到一个领用目标；冲突返回 409 |
| `GET /api/claims/{claim_id}` | 查询本站领单 |
| `POST /api/handoffs` | 登记持领取单者的实际移交；同一回执重放幂等 |
| `GET /api/handoffs` | 列出移交记录及同步状态 |
| `POST /api/handoffs/{handoff_id}/sync` | 把一条旧移交回执补传给安装台 |
| `POST /api/sync/flush` | 补传所有未成功同步的移交回执 |
| `POST /api/returns` | 验收安装台交接的一片真实拆下实片；同拆除/同号幂等，快照不符 409 |
| `GET /api/returns` / `GET /api/returns/{id}` | 列出/查询返库库存（逐格状态、不可变实物快照、来源） |
| `POST /api/remakes` | 登记一次实际再制；同号同内容幂等、同号改内容冲突，整体事务 |
| `GET /api/remakes` / `GET /api/remakes/{id}` | 再制台账与单次登记结果（产出、耗用、报废、来源链） |
| `GET /api/pieces/{piece_id}/provenance` | 按输出格查询最初返库片、基准格位和完整变换来源链 |
| `POST /api/recalls` | 追缴开案：案件号 + 本站一笔最初返库编号 + 基准格坐标；同号同内容幂等、同号改内容 409 |
| `GET /api/recalls` / `GET /api/recalls/{id}` | 案件列表 / 案件视图（隔离待办、持有端与待核交接、实绩凭据、逐格去向、结案条件） |
| `POST /api/recalls/{id}/sync` | 把案件通知补传给安装台（断线续办；响应会带回安装台确认状态） |
| `POST /api/recalls/{id}/isolations` | 登记本站实物的实际隔离（整片或返库格）；按 `isolation_id` 幂等 |
| `POST /api/recalls/isolation-ingest` | 接收安装台登记的隔离凭据（幂等；实片随即永久标记隔离） |
| `POST /api/recalls/{id}/install-ack` | 接收安装台的覆盖确认回执（幂等） |
| `POST /api/recalls/{id}/close` | 结案：覆盖已确认 + 交接已查清 + 凭据齐备才可，否则 409 列 `blockers` |

### 安装台

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `POST /api/makers` / `GET /api/makers` | 登记/查询制作站 HTTP 地址 |
| `POST /api/zones` | 登记或更新当前安装区；同 `zone_id` 每次更新版本号加一 |
| `GET /api/zones/current` 或 `/api/zones/{zone_id}` | 查询分区 |
| `GET /api/catalog` | 聚合两家制作站目录；某站不可达时可使用本地缓存并报告错误 |
| `POST /api/plans/solve` | 求解；请求可带 `zone_id`、`claim_ids`、`exclude_piece_ids`、`create_plan` |
| `POST /api/claims` | 从计划创建领用单并向对应制作站绑定；已绑定旧单的片会列入 `already_bound` |
| `GET /api/claims` / `GET /api/claims/{id}` | 查询领用单、精确绑定片和已收回执 |
| `POST /api/receipts/ingest` | 接收制作站重送的移交回执；按 `receipt_id` 幂等 |
| `POST /api/install/lay` | 台端登记实际铺设一个计划 placement |
| `POST /api/install/remove` | 台端登记实际拆除；只有此调用释放已铺格位 |
| `POST /api/install/defects` | 登记毯片缺损，并可通知对应制作站 |
| `GET /api/install/state` | 分区、当前已铺/已拆、缺损、领单、返库交接、最近计划总览 |
| `GET /api/install/events` | 事件台账 |
| `POST /api/returns` | 对真实拆下的实片向原制作站办返库交接（断线可续办，同拆除只入库一次） |
| `GET /api/returns` / `GET /api/returns/{id}` | 返库交接记录与验收状态 |
| `POST /api/returns/{id}/sync` / `POST /api/returns/flush` | 补传未被制作站收下的返库交接 |
| `POST /api/recalls/ingest` | 接收配置制作站的追缴案件通知；按 `(maker_id, case_id)` 与案件版本幂等 |
| `GET /api/recalls` / `GET /api/recalls/{id}` | 案件列表 / 台端案件视图（受影响片本地状态、待核交接、隔离登记） |
| `POST /api/recalls/{id}/confirm` | 确认覆盖：之后不再为受影响片新办普通返库；回执推送制作站可续办 |
| `POST /api/recalls/{id}/isolations` | 台端核实实物后登记隔离（仍铺着的须先实际拆除；交接未查清 409） |
| `POST /api/recalls/flush` | 补传未成功的确认回执与隔离登记 |

## 6. 分区与模板 JSON 示例

安装区：

```json
{
  "zone_id": "main-hall",
  "name": "主展馆拼接纸毯区",
  "bounds": {"min_x": 0, "min_y": 0, "max_x": 3, "max_y": 2},
  "frame_cells": [[0, 0], [1, 0], [2, 0], [3, 0]],
  "outer_frame": {
    "edges": [
      {"cell": [0, 0], "side": "S", "color": "border-indigo"},
      {"cell": [3, 2], "side": "E", "color": "border-a"}
    ]
  },
  "maintenance_cells": [[1, 1], [2, 1]],
  "mandatory_seams": [
    {"cell": [0, 1], "side": "N"},
    {"cell": [1, 2], "side": "E"},
    {"cell": [3, 0], "side": "N"}
  ]
}
```

边的规范表示：

- 水平边用下方格子的 `N` 边：`{"cell":[x,y],"side":"N"}`；
- 竖直边用左方格子的 `E` 边：`{"cell":[x,y],"side":"E"}`。

模板：

```json
{
  "id": "T-A-L",
  "name": "L形接续裁片",
  "shape": [[0, 0], [1, 0], [0, 1]],
  "edge_colors": [
    {"cell": [0, 0], "side": "S", "color": "border-indigo"},
    {"cell": [0, 0], "side": "W", "color": "border-indigo"},
    {"cell": [1, 0], "side": "E", "color": "seam-cyan"}
  ],
  "allowed_transforms": ["identity", "rotate180"]
}
```

也可以写：

```json
{
  "allowed_rotations": [0, 90, 180, 270],
  "allow_flip": true
}
```

## 7. 求解与续铺规则

1. 所需格 = `bounds` 矩形内全部整数格 − `maintenance_cells`。
2. 当前 `placement_states.state='laid'` 的片作为固定片，保留其真实坐标和边颜色。
3. 候选实片来自两家制作站实时目录，并按以下规则过滤：
   - 缺损片和安装台本地缺损报告排除；
   - 已在安装台铺设的片排除；
   - 已绑定/已移交到其他 `claim_id` 的片排除，除非请求显式携带当前持有 `claim_ids`；
   - 同一物理 `piece_id` 在一个配置中最多出现一次。
4. 对每个模板的允许变换和整数锚点展开，候选格必须全部位于所需格且不与固定/已选片重叠。
5. 逐边比较颜色：
   - 落在 `outer_frame` 的边必须等于外框登记色；
   - 两个不同裁片共享的单位边必须同色；
   - `mandatory_seams` 最终必须由两个不同实片各提供一侧。
6. 回溯使用 MRV 选择最难覆盖的格；小规模格网可确定性返回第一个可行配置。
7. 若存在已铺片覆盖新检修口、已铺片缺损或固定边冲突，结果不伪装成完整方案，而是返回：
   - `manual_removals[]`：需人工拆改的已铺片、原因、涉及格；
   - `gaps[]`：拆改后需要重新覆盖的缺口；
   - `conflicts[]`：机器可读冲突码。
8. 实际调用 `/api/install/remove` 后，该分片状态变为 `removed`，下一次求解才会把其格位视为空闲。缺损旧片仍被排除，因此场景中由同模板备用片 `A-D-02` 补铺。

## 8. 场景实际验证的业务剧本

`scenario.py` 使用的固定数据是一个 `4 × 3` 格网，初始检修口为 `(1,1)`，标准方案为：

- A 站 `A-L-01`：L 形，铺 `(0,0),(1,0),(0,1)`；
- A 站 `A-D-01`：双格，铺 `(0,2),(1,2)`；
- B 站 `B-Q-01`：2×2，铺 `(2,1),(3,1),(2,2),(3,2)`；
- B 站 `B-D-01`：双格，铺 `(2,0),(3,0)`。

场景依次验证：

1. 三进程启动、两家工作室登记 2 模板/4 实片；
2. A、B 分别重启，数据仍在；
3. 安装区登记并求解出上述方案；计划阶段 `installed=[]`；
4. 创建 `C-2026-001`，向 A/B 绑定四片；另一领单绑定 `A-L-01` 得到 409；
5. 停止安装台，A/B 仍可凭领取回执记录离线移交；同回执在制作站重放幂等；安装台不可达时补传返回 502；
6. 重启安装台和 A；A 重启后移交记录仍在；制作站补传旧回执成功；安装台重复接收幂等，回执范围仍只有最初四片；
7. 只对 `A-L-01`、`A-D-01` 调用 `/lay`；重复铺设幂等；
8. 新增检修口 `(2,1)` 并修订必接边；保留两片已铺左片，求解得到备用 `A-L-02` 的 `rotate180` 方案和旧单内 `B-D-01`；新建 `C-2026-002` 只绑定 `A-L-02`，识别 `B-D-01` 已属 C1；
9. 铺设补铺片后，台端状态覆盖修订后全部所需格；
10. 报告已铺 `A-D-01` 缺损，求解返回 `needs_manual_work`、人工拆除片和缺口 `(0,2),(1,2)`，且缺损报告不释放位置；
11. 实际 `/remove A-D-01`，重复拆除返回 409；重算选用备用 `A-D-02`，创建 `C-2026-003`、移交并铺设；
12. 登记压到已铺 `A-D-02` 的扩大检修口修订，求解明确报告人工拆除 `A-D-02` 和冲突格 `(0,2)`，不自动改当前分区；
13. 重放 C1 旧回执仍幂等；用旧 C1 令牌试图把新片 `A-D-02` 记到旧单被制作站 409 拒绝；仅带 C1 上下文求解时 `A-D-02` 因属于 C3 被排除；
14. 单格无解分区返回 `no_configuration` 和缺口 `[[0,0]]`；
15. 事件台账包含 `zone_updated/solve/receipt_ingested/laid/removed/defect`。

最近一次完整检查结果：

```text
Ran 40 tests ... OK
CHECK SUMMARY: 132 passed, 0 failed   （scenario.py 铺设/返库/再制）
CHECK SUMMARY: 112 passed, 0 failed   （scenario_recall.py 追缴办理）
```

## 10. 返库与再制 JSON 示例

安装台把一片真实拆下的实片交回原制作站（同 `return_id` 或同拆除事件重送均幂等）：

```json
POST /api/returns
{
  "return_id": "RET-A-L-01",
  "piece_id": "A-L-01",
  "operator": "安装台-返库组",
  "reason": "退场纸毯完好部分返库",
  "occurred_at": "2026-12-07T16:05:00"
}
```

制作站登记一次再制。`inputs[].cells` 是返库片基准坐标上的共边连通格块，只允许
`identity/rotate90/rotate180/rotate270`；`blocks[].anchor` 是旋转后放入新片的平移锚点。
裁开的单位边在 `cut_edges` 逐边录色，未列出的外边沿用材料原色，拼接两侧必须同色：

```json
POST /api/remakes
{
  "job_id": "JOB-RM-2",
  "inputs": [
    {"kind": "block", "block_id": "b1", "return_id": "RET-A-L-01",
     "cells": [[0, 1]], "transform": "identity"},
    {"kind": "block", "block_id": "b2", "return_id": "RET-A-L-01",
     "cells": [[1, 0]], "transform": "rotate270"}
  ],
  "outputs": [
    {
      "piece_id": "A-RM-DOM-2",
      "template_id": "T-RM-DOM-2",
      "allowed_transforms": ["identity", "rotate180"],
      "blocks": [
        {"block_id": "b1", "anchor": [0, 0]},
        {"block_id": "b2", "anchor": [1, 0]}
      ],
      "cut_edges": [
        {"cell": [0, 0], "side": "S", "color": "cut-slate"},
        {"cell": [1, 0], "side": "S", "color": "cut-slate"}
      ]
    }
  ]
}
```

未用格可在同一作业显式报废（`scrap_cells`）；整片回炉用
`{"kind":"whole_piece","piece_id":"..."}`，未进入输出的格必须在 `scrap_cells` 中带
`piece_id` 明确报废。来源核对：

```text
GET /api/pieces/A-RM-DOM-2/provenance
→ 每个输出格返回 origin_return_id / origin_piece_id / origin_cell 与完整 chain[]
```

## 11. 追缴办理 JSON 示例

制作站以案件号 + 本站一笔最初返库编号 + 基准格坐标开案（同号同内容幂等，同号改内容 409）：

```json
POST /api/recalls
{
  "case_id": "RC-2026-001",
  "return_id": "RET-B-X-01",
  "cells": [[0, 0], [1, 0], [2, 0], [0, 1], [1, 1]],
  "reason": "返库纸毯 RET-B-X-01 五格压错图案，全链追缴",
  "operator": "B站质检-周"
}
```

案件视图（`GET /api/recalls/RC-2026-001`）列出实际隔离待办、持有端/待核交接、
实绩凭据与逐格去向；安装台未确认时 `coverage.install_status` 恒为 `unconfirmed`：

```json
{
  "case_id": "RC-2026-001", "status": "open",
  "coverage": {"install_status": "unconfirmed", "note": "安装台尚未确认覆盖（覆盖未确认）"},
  "todos": [
    {"item_key": "piece:B-RM-1", "kind": "piece", "holder": "maker_inventory",
     "action": "isolate_at_maker"},
    {"item_key": "piece:B-RM-3", "kind": "piece", "holder": "install",
     "action": "verify_and_isolate_at_install"},
    {"item_key": "return_cell:RET-B-X-01:0,1", "kind": "return_cell",
     "holder": "maker_return_stock", "action": "isolate_at_maker"}
  ],
  "credentials": {"isolations": [], "scrap_records": [
    {"return_id": "RET-B-X-01", "cell": [1, 0], "job_id": "JOB-B1"}]},
  "trace": {"2,0": [
    {"step": "return_cell", "return_id": "RET-B-X-01", "cell": [2, 0], "state": "consumed"},
    {"step": "remake_consume", "job_id": "JOB-B2", "output_piece_id": "B-RM-2"},
    {"step": "piece", "piece_id": "B-RM-2", "status": "handed_over"}]},
  "closable": {"ok": false, "blockers": [{"code": "install_not_confirmed"}]}
}
```

持有端核实实物后登记隔离（制作站登记本站实物；安装台登记台端实物并幂等同步回来）：

```json
POST /api/recalls/RC-2026-001/isolations        （制作站）
{"isolation_id": "ISO-RM1", "item": {"kind": "piece", "piece_id": "B-RM-1"},
 "operator": "B站仓库-赵"}

POST /api/recalls/RC-2026-001/isolations        （安装台）
{"isolation_id": "ISO-RM3", "piece_id": "B-RM-3", "operator": "安装台-王"}
```

安装台确认覆盖，制作站结案（条件不齐时 409 并列出 `blockers`）：

```json
POST /api/recalls/RC-2026-001/confirm           （安装台）
{"operator": "安装台-台长"}

POST /api/recalls/RC-2026-001/close             （制作站）
{"operator": "B站追缴经办"}
```

追缴规则要点：

1. 追溯随实际材料走：跨过多次裁拼、旋转和再返库；已报废格凭 `remake_consumptions`
   原记录交代；已转入后继的格不再派给历史父片；仅同模板或相邻实片不受牵连。
2. 制作站开案即停所涉实片的领单绑定和新移交，并拦住再制对所涉实片或返库格的
   普通耗用和报废（409 `recall_hold`）。
3. 安装台接收案件即暂停受影响片的候选/铺设/领用；确认后不再为受影响片新办普通
   返库，此前开始的返库仍可完成，按制作站实际收下的返库格继续跟踪。
4. 仍铺着的片须先实际拆除才能确认隔离；返库交接未查清时任何一端都不能当成已隔离。
5. 隔离材料（实片 `status='isolated'`、返库格 `state='isolated'`）永久退出普通
   领用、铺设、再制和返库；已发生的领用、铺拆和再制记录保留原样。
6. 开案、同步、确认、隔离、结案全部幂等；答复丢失或进程重启后经
   `/api/recalls/{id}/sync` 与 `/api/recalls/flush` 续办，重送不多派一件、
   不覆盖已确认凭据。

## 9. 设计边界

- 这是面向展陈布展流程的可运行参考实现，使用整数格和单位边颜色，不依赖 GIS 或第三方求解器。
- 跨进程一致性通过“每站独立 SQLite + HTTP 幂等事件 + 安装台保存精确回执”实现；没有假装跨库分布式事务。制作站绑定是本站事务；安装台记录绑定和回执，网络失败会返回 `binding_errors`/同步错误供重试。
- 求解器面向当前小尺度格网，使用确定性回溯；若扩展到上千格，可替换 `solver.py` 中的搜索策略而保持 API 和数据模型不变。
