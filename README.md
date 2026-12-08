# HLS 高码率晚到 · FastAPI 分发演练台（含低档独立备播出流）

直播场景里，高码率分片有时比低码率分片晚到。本仓库用 **FastAPI + Docker Compose**
搭了一个可反复演练的 HLS 分发控制面：

- 一个**本地 HTTP 源站**（纯标准库实现，独立 Compose 服务），提供两档**按节目时间对齐**
  的 TS 样例（各 12 片、每片 2 s，同 index 的低/高片 PTS/PCR 完全一致）外加一档
  **独立备播 TS**（`standby/`，12 片），并带故障注入管理接口（指定分片**延迟**或
  **读取失败**，可作用于 low/high/standby 任一档位）。
- 一个 **FastAPI 演练服务**：在 `/docs`（Swagger）里逐片推进低档清单；高档预取器提前
  取片；只有当高档**完整覆盖低档最近三片的时间窗**时，主清单 `master.m3u8` 才列入高档；
  高档缺片时从主清单**退出**（`high.m3u8` 返回 503），清故障**补齐**或继续推进**错过缺口**
  后自动**恢复**；`/api/state` 返回高档**实际取片次数** `high_fetch_count` 与**恢复时刻**
  `recovered_at` / `recovery`。
- **低档独立备播出流**（本次新增）：值班员在 `/docs` 指定一个**尚未发布**的分片号，
  服务从本地源站连续取**两片备播 TS** 替换低档原节目（前后各留至少一片原节目）；
  只有**取齐两片且首个替换位置尚未发布**才确认替换，任一片读取失败或错过切入则两片都播
  原节目并说明原因；切入/切回都带 HLS 不连续标记，标记滑出清单后同片序号保持不变；
  每轮只受理一次排播，重置后可重新排播。
- 附带无依赖可视化控制台 `/console`、77 项端到端验收脚本、引导式 curl 演练脚本和单元测试。

> 所有掉档/恢复结论都由真实 HTTP 取片 + 真实源站故障产生，不是模拟状态。

---

## 1. 演练模型（与题目逐条对应）

| 题目要求 | 本实现的确定语义 |
| --- | --- |
| 两档按节目时间对齐的 TS 样例 | 低/高各 12 片，统一时间网格 `segment i ↔ [2i, 2i+2)s`；生成的 TS 携带相同 PTS/PCR，清单用相同 `#EXT-X-PROGRAM-DATE-TIME` 与 `MEDIA-SEQUENCE` |
| 在 /docs 逐片推进低档清单 | `POST /api/low/advance {"count":1}` 每调用一次低档边沿 +1；低档始终成功，是整个演练的主时钟 |
| 可让指定高档分片延迟或读取失败 | `POST /api/faults` 把规则武装到**源站**：`kind:"delay"` 时源站真实 `sleep(delay_seconds)` 再响应；`kind:"error"` 时源站对该片真实返回 `HTTP 500`。支持 `segment` 或 `segment_time` 定位、单次/持续、删除/清空 |
| 低档照常推进 | 低档窗口与清单不受高档故障影响；低档分片由演练服务实时回源代理，始终可下载 |
| 高档可提前取片 | 高档预取线程持续把 `[0, edge+prefetch_ahead]` 内未就绪的高档片拉到边缘缓存（默认超前 2 片；重置后在 edge=0 就先取 0–2） |
| 只有完整覆盖低档最近三片的时间窗才列入主清单 | 当前窗口 `W=[max(0,edge-3), edge)`（不足 3 片时钳到 `[0,edge)`）。仅当 W 内**每一个**高档片都 `ready` 时 `phase=healthy`，`master.m3u8` 才含 `high.m3u8`；否则 `phase=dropped`，主清单只保留低档行并写 `# Drill: high variant EXITED ...` |
| 从同一份主清单打开两档清单，时间窗须一致，所列分片都能下载 | `low.m3u8` 与 `high.m3u8` 由同一 `edge`/同一时长/同一节目纪元渲染，`MEDIA-SEQUENCE`、分片序号、`EXTINF`、PDT 完全一致；片 URI 为相对路径，经 `/hls/segments/{rendition}/seg_NNN.ts` 下载，验收脚本逐片做字节比对 |
| 高档缺片时退出 | dropped 时主清单移除 `#EXT-X-STREAM-INF ... high`；`GET /hls/high.m3u8` 返回 **503 + JSON 详情**（窗口/缺片/提示） |
| 补齐或错过缺口后可以恢复 | ① **补齐 `gap_filled`**：删除故障/清空/手动重试后，缺片被真实重取成功，窗口重新完整；② **错过缺口 `gap_aged_out`**：故障持续时继续推进，当缺片序号滑出最近三片窗口（如缺 7，edge=11 时窗口为 `[8,11)`），其余三片齐备即自动恢复 |
| 返回高档实际取片次数和恢复时刻 | `GET /api/state` 顶层与 `counters` 内均有 `high_fetch_count`（高档摄入路径对源站的**真实 GET 尝试次数**，含重试与失败）；`recovered_at`（UTC ISO8601）与 `recovery={recovered_at,recovery_step,reason,filled_index,drop_duration_s,...}`；`/api/events` 保留完整事件流 |

计数口径说明：`high_fetch_count` 在每次高档预取 GET 发出前 +1，因此一次失败后的重试、
注入故障导致的多次 500 都会计入“实际取片次数”；另有 `high_fetch_success/failure`、
`high_distinct_segments_ready`、`low_proxy_requests`（HLS 客户端下载低档片触发的回源次数）、
`high_client_serves`（从边缘缓存发给 HLS 客户端的高档片次数）可区分。

---

## 2. 仓库结构

```
/workspace
├── docker-compose.yml          # 两个服务：origin(源站) + drill(FastAPI)
├── Dockerfile                  # drill 镜像：python:3.12-slim + requirements
├── requirements.txt            # fastapi==0.115.6 / uvicorn[standard]==0.34.0
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由：/docs、/console、/api/*、/hls/*
│   ├── schemas.py              # Pydantic 请求模型（带 /docs 示例，含 StandbyScheduleIn）
│   ├── engine.py               # 演练状态机 + 高档预取器 + 掉档/恢复计时（纯 stdlib）
│   ├── standby.py              # 备播排播状态机：两片回源、确认/中止、不连续边界（纯 stdlib）
│   ├── httputil.py             # 引擎与备播共用的 stdlib HTTP 客户端/时间工具
│   ├── playlists.py            # master / variant m3u8 渲染（替换 URI + 不连续序号）与小解析器
│   ├── media.py                # 时间网格、档位/备播参数、窗口数学（无第三方依赖）
│   ├── console.html            # 无依赖可视化控制台（vanilla JS，含备播排播卡片）
│   └── static/swagger/         # 内置 Swagger UI 5.36 资源（/docs 离线可用）
├── origin/
│   ├── origin_server.py        # stdlib HTTP 源站 + /admin/faults 故障注入（low/high/standby）
│   └── Dockerfile              # origin 镜像（只拷脚本与 media）
├── media/                      # 已生成并提交的 TS 样例（12 组，约 10.3 MiB）
│   ├── manifest.json
│   ├── low/seg_000..011.ts    # 149,836 B/片（≈600 kbps）
│   ├── high/seg_000..011.ts   # 599,908 B/片（≈2.4 Mbps）
│   └── standby/seg_000..011.ts # 149,836 B/片，独立填充内容（备播出流）
├── tools/
│   ├── generate_media.py       # 纯 stdlib MPEG-TS 复用器（PAT/PMT+CRC、PCR/PTS，三档）
│   ├── http_scenario.py        # 77 项 HTTP 端到端验收（对任意运行栈）
│   └── verify_local.py        # 无 Docker 时拉起真实 origin+uvicorn 并跑验收
├── scripts/
│   ├── drill_demo.sh           # 引导式 curl 演练（高档晚到，与 /docs 的 Try-it-out 等价）
│   ├── standby_demo.sh         # 引导式 curl 演练（备播确认/读取失败/错过切入全流程）
│   └── verify_compose.sh       # docker compose up --build + 验收
├── tests/test_playlists.py     # 窗口/清单一致性单元测试（5 项）
├── tests/test_standby.py       # 备播状态机与不连续序号单元测试（9 项）
└── docs/verification/          # 本次实测证据（报告、日志、compose 渲染结果）
```

---

## 3. 用 Docker Compose 启动（推荐交付方式）

前置：Docker Engine + Docker Compose v2（本仓库已用真实 Compose CLI 做过
`docker compose config` 校验，见 `docs/verification/compose-config.rendered.yml`）。

```bash
cd /workspace
docker compose up --build
```

启动后：

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| Swagger 文档（题目指定） | http://localhost:8000/docs | 所有控制接口可直接 “Try it out”；Swagger 静态资源已内置在镜像中，离线可用 |
| 可视化控制台（离线可用） | http://localhost:8000/console | 按钮推进/注入/清除，实时状态、清单预览、事件流 |
| OpenAPI 描述 | http://localhost:8000/openapi.json | 离线/脚本可用 |
| 主清单 | http://localhost:8000/hls/master.m3u8 | 两档唯一入口 |
| 低档清单 | http://localhost:8000/hls/low.m3u8 | 始终 200 |
| 高档清单 | http://localhost:8000/hls/high.m3u8 | 健康 200；缺片退出时 503 |
| 源站（直连检查） | http://localhost:8081/ | `/healthz`、`/admin/stats`、`/low|high/seg_NNN.ts` |

端口可在 `docker-compose.yml` 改；两个服务都带 healthcheck，drill 等待 origin
`service_healthy` 后启动。停止：`docker compose down`（媒体是宿主机只读 bind mount
`./media`，`down` 不会删除样例；重新生成样例后重启即可，无需重建镜像）。

一键自动化实测（会构建、起栈、跑 77 项验收并打印 compose 日志）：

```bash
bash scripts/verify_compose.sh            # 验收后保留栈，便于打开 /docs
bash scripts/verify_compose.sh --down-after
```

---

## 4. 在 /docs 逐片演练（三个标准剧本）

打开 http://localhost:8000/docs ，按下面顺序操作即可；每条 curl 与 Swagger 的
“Try it out”发出的请求完全一致（也可直接运行 `bash scripts/drill_demo.sh` 看全流程）。

### 剧本 A：指定高档片读取失败 → 掉档 → 删故障补齐恢复

```bash
B=http://localhost:8000
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'

# 先逐片推进 3 次，建立第一个“最近三片”窗口 [0,3)
for i in 1 2 3; do
  curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' \
    | python3 -c 'import json,sys;s=json.load(sys.stdin);print(s["edge"],s["phase"],s["window"]["indices"])'
done
# 3 healthy [0,1,2]

# 让高档 seg_004 在源站读取失败（持续 500）
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"error"}'

# 推进到 edge=5：窗口变成 [2,5)=片 2,3,4，seg4 缺 → 高档退出
curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}'  # edge 4，窗口[1,4)不含4
curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}'  # edge 5，掉档
curl -s $B/hls/master.m3u8        # 只有 low.m3u8 + “high variant EXITED (missing=[4])”
curl -i $B/hls/high.m3u8          # HTTP/1.1 503，detail.missing=[4]

# 补齐：删除该故障规则（引擎会立即把 seg4 重新排队取片）
FID=$(curl -s $B/api/faults | python3 -c 'import json,sys;print(next(f["id"] for f in json.load(sys.stdin)["faults"] if f["segment"]==4))')
curl -X DELETE $B/api/faults/$FID
curl -s $B/api/state | python3 -m json.tool   # phase=healthy, recovery.reason=gap_filled,
                                              # recovery_step=5, recovered_at=...
```

### 剧本 B：故障一直不清除 → 推进错过缺口 → 自动恢复

```bash
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":7,"kind":"error"}'
# 从 edge=5 继续：6→7（窗口[4,7)不含7，仍健康）→8（窗口[5,8)含7，掉档）
#   9（[6,9)）、10（[7,10)）持续掉档；到 11 时窗口 [8,11)，7 已滑出 → 自动恢复
for e in 6 7 8 9 10 11; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
curl -s $B/api/state | python3 -c 'import json,sys;s=json.load(sys.stdin);print(s["phase"],s["recovery"])'
# healthy {'reason':'gap_aged_out','recovery_step':11,'window':[8,11], ...}
```

### 剧本 C：延迟（晚到）→ 掉档 → 分片到达后自动补齐

```bash
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
# 一次性延迟 3 秒作用于 high seg4；随后立刻连推 5 次到 edge=5
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"delay","delay_seconds":3,"once":true}'
for _ in 1 2 3 4 5; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
# 此刻 seg4 仍在源站延迟响应中，窗口 [2,5) 不完整 → dropped
# 约 3 秒后响应到达、入库 → gap_filled 恢复；事件里 high_fetch_ok.elapsed_ms ≈ 3000
curl -s $B/api/events?limit=50 | python3 -m json.tool
```

### 读取题目要的两个返回值

```bash
curl -s $B/api/state | python3 -c '
import json,sys; s=json.load(sys.stdin)
print("high_fetch_count =", s["high_fetch_count"])   # 高档实际取片次数（真实 GET 尝试）
print("recovered_at     =", s["recovered_at"])       # 最近一次恢复时刻（UTC）
print("recovery         =", json.dumps(s["recovery"], ensure_ascii=False))'
```

`/console` 页面顶部的“关键结果”卡片直接展示这两个值与恢复方式/步骤，并用标签列出
每个高档片 `ready/pending/fetching/failed` 状态；事件流高亮掉档与恢复行。

---

## 4b. 低档独立备播出流演练（两片替换）

### 4b.1 确定语义（与题目逐条对应）

| 题目要求 | 本实现的确定语义 |
| --- | --- |
| 给低档 HLS 加一条独立的备播出流，跟随原直播逐片推进 | 源站新增第三档 `standby/`（12 片、2 s 网格、独立字节内容）；确认替换后 `master.m3u8` 列入独立 `standby.m3u8`，其窗口、`MEDIA-SEQUENCE`、PDT 与低档完全一致，随 `edge` 逐片滑动 |
| 在 /docs 指定尚未发布的分片号，从那里连续用两片备播 TS 替换原节目 | `POST /api/standby/schedule {"first":4}`，替换窗口固定为 `[first, first+2)` 两个连续位置 |
| 前后各留至少一片原节目 | 入参校验 `1 ≤ first ≤ 9`（前有 `first-1`、后有 `first+2`），不满足返回 400/422 |
| 两片从本地 HTTP 源站取 | 对源站发起真实 `GET /standby/seg_NNN.ts`，校验 200 + TS 同步字节 0x47 + 长度为 188 整数倍 |
| 可给单片设置延迟或读取失败 | 两种方式：① `delay_seconds:[d0,d1]` 给每片单独设置取片前延迟；② 用 `/api/faults` 对 `rendition:"standby"` 的指定片武装源站 `delay`/`error`（另有自包含的 `fail_segment` 入参） |
| 回源期间直播照常推进 | 取片在独立 2-worker 线程池进行，`/api/low/advance` 不被阻塞；每次推进后检查是否错过切入 |
| 只有取齐两片且首个替换位置尚未发布，才确认替换 | `_finalize` 仅在两片 `ready` 且 `edge ≤ first` 时置 `confirmed`，写入备播字节缓存与不连续边界 |
| 任一片读取失败，或首个替换位置已先发布，两片都播原节目，接口说明原因 | 分别置 `aborted_read_failure` / `aborted_position_published`，清空可能已缓存的备播字节，响应与 `/api/standby/state` 给出 `abort_reason`；清单保持全低档、无不连续标记 |
| 串行或并行取片均可 | `fetch_mode:"parallel"`（默认，2 worker 并发）或 `"serial"`（逐片） |
| 接口返回准备耗时和实际回源次数 | 响应含 `preparation_duration_ms` 与 `origin_fetch_count`（真实 GET 尝试次数，每片一次，含失败） |
| 切入备播和切回原节目时都加 HLS 不连续标记 | 在 `first` 与 `first+2` 两个边界前输出 `#EXT-X-DISCONTINUITY` |
| 标记滑出清单后，仍在清单里的同一分片保持原来的不连续序号 | 用稳定全局边界序号渲染 `#EXT-X-DISCONTINUITY-SEQUENCE`（窗口起点之前的边界数）；例如边界 4 滑出后，seg4/seg5 所在序号区仍为 1、seg6 切回序号区为 2 |
| 每轮只受理一次排播，重置后可重新排播 | 已存在排播（含已终结）时再次排播返回 400；`POST /api/reset` 清空排播/缓存/计数后可重新排播 |
| 用 Docker Compose 启动，从 /docs 演示排播、查清单和下载分片 | 见第 3 节；`scripts/standby_demo.sh` 是等价的 curl 全流程 |

### 4b.2 三个标准剧本（与 Swagger Try-it-out 等价）

```bash
B=http://localhost:8000

# 剧本 A：正常确认替换（并行取片）
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
curl -X POST $B/api/standby/schedule -H 'Content-Type: application/json' \
     -d '{"first":4,"fetch_mode":"parallel"}'
# -> ok=true, status=confirmed, positions=[4,5],
#    preparation_duration_ms=..., origin_fetch_count=2
for _ in 1 2 3 4 5 6 7; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
curl -s $B/hls/low.m3u8        # seg4/5 指向 segments/standby/，两处 #EXT-X-DISCONTINUITY
curl -s -D - -o /dev/null $B/hls/segments/low/seg_004.ts | grep -i x-drill-source  # standby
curl -s -D - -o /dev/null $B/hls/segments/low/seg_006.ts | grep -i x-drill-source  # low（切回原节目）

# 剧本 B：任一片读取失败 -> 中止，两片都播原节目
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
     -d '{"rendition":"standby","segment":5,"kind":"error"}'
curl -X POST $B/api/standby/schedule -H 'Content-Type: application/json' -d '{"first":4}'
# -> ok=false, status=aborted_read_failure, reason 说明 position 5 读取失败
curl -s $B/api/faults/clear -X POST -H 'Content-Type: application/json' -d '{}'

# 剧本 C：慢回源期间直播先发布 first -> 错过切入，中止
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
curl -X POST $B/api/standby/schedule -H 'Content-Type: application/json' \
     -d '{"first":2,"fetch_mode":"serial","delay_seconds":[3,0]}' &
sleep 1
for _ in 1 2 3; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
wait   # -> ok=false, status=aborted_position_published，清单保持原节目
```

### 4b.3 不连续序号稳定性示例

替换 `first=4`（边界 4、6）时，三片窗口滑动过程：

| edge | 窗口 | DISCONTINUITY-SEQUENCE | 窗口内标记 |
| --- | --- | --- | --- |
| 6 | [3,6) | 0 | seg4 前（切入） |
| 7 | [4,7) | 1 | seg4 前（切入）、seg6 前（切回） |
| 8 | [5,8) | 1 | seg6 前（切回）；seg5 仍处序号区 1，与上一版清单一致 |

---

## 5. HTTP 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 重定向到 `/docs` |
| GET | `/docs` | FastAPI Swagger UI（题目指定操作台） |
| GET | `/console` | 自带的无依赖控制控制台 |
| GET | `/healthz` | 健康检查（compose healthcheck 使用） |
| POST | `/api/low/advance` | 推进低档清单，body `{"count":1}`（1–12） |
| POST | `/api/faults` | 武装源站故障（201），body 见 `FaultIn`（segment/segment_time、kind、delay_seconds、once、note） |
| GET | `/api/faults` | 列出当前活动故障（与源站同步，单次延迟命中后自动消失） |
| DELETE | `/api/faults/{fid}` | 删除故障并立即重取该片 |
| POST | `/api/faults/clear` | 清空源站全部故障与计数，重排所有未就绪高档片 |
| POST | `/api/high/retry` | 手动重取，body `{"segment":4}` 或 `{}`（全部缺片） |
| POST | `/api/standby/schedule` | 排播两片备播替换（每轮一次）：`first`、`fetch_mode`、`delay_seconds`、`fail_segment`；返回确认/中止原因、准备耗时、实际回源次数 |
| GET | `/api/standby/state` | 备播排播状态：status、两片取片详情、确认位置、不连续边界、回源计数 |
| POST | `/api/reset` | 重置整场演练（边沿、缓存、计数、掉档/恢复、故障、**备播排播**、事件） |
| GET | `/api/state` | 完整状态：窗口、相位、取片计数、各片状态、故障、掉档与恢复、**`standby` 备播快照** |
| GET | `/api/events?limit=` | 事件流（推进/取片开始/成功/重试/终败/掉档/恢复/故障/**备播排播/取片/确认/中止**） |
| GET | `/api/origin/stats` | 源站视角的每片请求/延迟/错误计数（含 standby 档） |
| GET | `/hls/master.m3u8` | 主清单（健康含两档；备播确认时额外列入 standby.m3u8） |
| GET | `/hls/low.m3u8` | 低档媒体清单（确认替换位置指向备播分片并带不连续标记） |
| GET | `/hls/high.m3u8` | 高档媒体清单（健康 200；dropped 503 JSON；idle 空清单） |
| GET | `/hls/standby.m3u8` | 独立备播清单（确认替换时 200，与低档同窗口同标记；否则 409 说明） |
| GET | `/hls/segments/{rendition}/seg_{index}.ts` | 分片下载：low 实时回源（替换位置返回备播字节，响应头 `X-Drill-Source` 标明来源）；high 取预取缓存；standby 取备播缓存 |

源站自身管理接口（compose 网络内，也映射到宿主 8081）：
`POST /admin/faults`、`GET /admin/faults`、`DELETE /admin/faults/{id}`、
`POST /admin/faults/clear`、`GET /admin/stats`、`GET /healthz`。

---

## 6. 实现要点

### 6.1 两个进程、一条真实取片链路

```
浏览器 / 验收脚本
   │  /docs、/console、/api/*、/hls/*.m3u8、/hls/segments/*
   ▼
drill 服务（FastAPI + uvicorn，app/main.py，端口 8000）
   ├─ 控制面：Drill 状态机（app/engine.py，纯 stdlib，可脱离 FastAPI 测试）
   ├─ 高档预取线程 + 4 worker 池 ──真实 HTTP GET──▶ origin 服务（origin/origin_server.py，:8081）
   │                                              ├─ /low|high/seg_NNN.ts（真实 TS 字节）
   │                                              └─ /admin/faults（delay sleep / error 500）
   ├─ 低档片下载：端点内实时 urllib 回源代理（计数 low_proxy_requests）
   └─ 高档片下载：只从预取缓存 store 发字节（列入清单的片必为 ready）
```

故障放在**源站**而不是演练服务内部模拟，因此“延迟”是真实的响应等待、“读取失败”是
真实的 HTTP 500/传输错误，`high_fetch_count` 统计的是真实发出的源站请求。

### 6.2 状态机与恢复时刻

`Drill.evaluate(trigger, filled_index)` 在每次推进、每次取片完成、每次故障变更后运行：

- `edge` 是低档已推进片数（0–12）；窗口 `[max(0,edge-3), edge)`。
- 窗口内高档片全部 `ready → healthy`；否则 `dropped`，并记录 `dropped_at`、
  `_drop_epoch`、当时缺片集合。
- `dropped → healthy` 时写 `recovery`：
  - 由取片完成触发（或故障清除后的重取成功）→ `reason="gap_filled"`，记录
    `filled_index`；
  - 由推进触发且掉档时的缺片序号已全部 `< window.start` → `reason="gap_aged_out"`。
- 恢复时刻同时给 ISO 字符串、epoch、恢复时的 `recovery_step`（低档边沿）和本次掉档
  持续秒数 `drop_duration_s`。开始新一轮掉档会清空上一段 `recovery`，事件流永久留痕。

控制动作（推进/武装/删除/清空/重试/重置）后会**立即 `_schedule()`**，不等 100 ms 轮询
节拍，保证 /docs 快速连点时预取及时展开；轮询线程只负责重试退避与兜底调度。

### 6.3 清单一致性

`app/playlists.py` 用同一个 `edge` 渲染两档清单：相同 `#EXT-X-TARGETDURATION:2`、
相同 `#EXT-X-MEDIA-SEQUENCE=窗口起点`、相同
`#EXT-X-PROGRAM-DATE-TIME`（节目纪元 `2026-12-07T00:00:00Z + start*2s`）、
相同三片序号与 `#EXTINF:2.000`。片 URI 用相对路径 `segments/{rendition}/seg_NNN.ts`，
相对 `/hls/low.m3u8` 解析到 `/hls/segments/...`，所以只暴露 8000 端口即可完整播放/下载。
主清单里两档的 `BANDWIDTH/RESOLUTION/NAME` 仅为演练标注。

### 6.4 备播出流状态机与不连续序号

`app/standby.py` 的 `StandbyManager` 与引擎同进程但状态独立（自带 2-worker
线程池与 RLock），通过 `get_edge` 回调只读直播边沿、通过 `emit_event` 复用引擎
事件流，锁顺序固定为“引擎锁 → 备播锁”，事件回调在备播锁外触发，避免死锁。

- **排播**：`schedule_replacement(first, fetch_mode, delay_seconds, fail_segment)`
  先做入参校验（范围、两片前后各留一片原节目、每轮一次、`first` 尚未发布），
  然后在 worker 池并行或串行发起两个真实源站 GET；请求线程等待取片结束后由
  `_finalize` 统一裁决。
- **确认条件**：两片都 `ready` 且裁决瞬间 `edge ≤ first` 才 `confirmed`，备播字节
  进入 `store`，边界固定为 `(first, first+2)`。任一失败 → `aborted_read_failure`；
  推进过程中 `note_edge(edge)` 发现 `edge > first` → `aborted_position_published`。
  中止路径会清空已缓存字节，且迟到的取片完成不会推翻已作出的中止裁决。
- **回源次数与耗时**：每片 GET 前 `standby_fetch_count += 1`（失败/强制失败同样
  计入），响应返回 `origin_fetch_count` 与 `preparation_duration_ms`；并行模式下
  两片延迟重叠、串行模式下累加，验收脚本对两种模式的耗时都做了断言。
- **清单渲染**：`render_media_playlist` 接收 `replaced_positions`（替换位置的 URI
  改写为 `segments/standby/...`）与 `discontinuity_boundaries`。不连续序号采用
  RFC 8216 的 `#EXT-X-DISCONTINUITY-SEQUENCE`：其值取“窗口起点之前/之处的边界
  数量”，因此边界标记随窗口滑出后，仍在清单中的分片序号保持不变（见 4b.3 表格）。
- **分片下载**：`/hls/segments/low/seg_N.ts` 对确认替换位置返回备播缓存字节并带
  响应头 `X-Drill-Source: standby`，其余位置照常回源代理（`X-Drill-Source: low`）；
  `/hls/segments/standby/seg_N.ts` 只服务已确认的备播缓存。
- **每轮一次**：排播记录终结后仍占用本轮名额，只有 `/api/reset` 会清空
  排播、备播字节与备播计数。

### 6.5 TS 样例`tools/generate_media.py` 只用标准库生成 188 字节定长 MPEG-TS：

- 每片含 PID 0 的 PAT（节目号 1 → PMT PID `0x1000`）、PID `0x1000` 的 PMT
  （H.264 stream type `0x1B` → 媒体 PID `0x0100`），PSI 带**正确的 MPEG-2 CRC32**；
- 媒体包带连续性计数器、首包 PUSI + PES 头与 PTS，首媒体包含 PCR adaptation field；
- 同 index 的 low/high 使用相同 PTS/PCR（`i*2*90000`），实现节目时间对齐；
- PES 负载写入确定性 magic 记录 `HLSDRILL/1 + 档位 + index + 总长 + PTS` 与确定性
  填充，验收脚本据此做跨服务字节比对。

已执行生成并提交全部 24 个 TS + `media/manifest.json`；可用
`python3 tools/generate_media.py --out media` 重新生成（幂等）。

---

## 7. 验证结果（交付前实测）

### 7.1 验证环境与方式（如实说明）

本工作目录所在的**构建沙箱没有 Docker 守护进程/CLI、没有 root/sudo、也没有
newuidmap**，且默认 PyPI / Docker Hub / debian 镜像域名在该沙箱网络下被重置
（TLS error / fake-ip）。为完成“实测掉档和恢复”，我：

1. 经可达的阿里云 PyPI 镜像引导 pip，把 `requirements.txt` 中**同版本**依赖
   （`fastapi==0.115.6`、`uvicorn[standard]==0.34.0`，pydantic 解析为 2.14.4）
   安装到 `/tmp/pylibs`（仓库外，不污染交付物）；
2. 用与镜像 **完全相同的启动命令**直接拉起真实双进程：
   `python3 -I origin/origin_server.py` 与
   `PYTHONPATH=/tmp/pylibs:/workspace python3 -m uvicorn app.main:app --host … --port …`；
3. 运行 `tools/http_scenario.py` 对真实 HTTP 栈执行 **77 项**断言；另跑 14 项单元测试、
   `scripts/drill_demo.sh` 与 `scripts/standby_demo.sh`；
4. 从阿里云 Docker CE 镜像站下载 `docker-ce 29.0.3` 静态客户端与
   `docker-compose-plugin v2.27.0`（rpm 解包到 `/tmp`），用真实 Compose CLI 执行
   `docker compose config` 校验本仓库 `docker-compose.yml`（无 daemon，
   无法在此沙箱真正 `up --build`；该步由 `scripts/verify_compose.sh` 在有 Docker 的
   目标环境一键完成）。

### 7.2 自动化验收：77/77 通过，且多次复跑稳定

`tools/http_scenario.py` 在原有 56 项高档晚到断言之外，新增 **21 项备播出流断言**，
覆盖：备播排播确认（两片真实回源、`origin_fetch_count=2`、返回准备耗时）、每轮一次
排播拒绝、`/api/standby/state` 状态与边界 `[4,6]`、低档清单两处 `#EXT-X-DISCONTINUITY`
与备播 URI、主清单列入第三档、`standby.m3u8` 与低档同窗口同标记、替换位置字节与源站
`media/standby` 逐字节相同而相邻片仍为原节目、独立备播分片端点、标记滑出后的
`DISCONTINUITY-SEQUENCE` 序号稳定、读取失败中止（清单/主清单无备播、`standby.m3u8=409`）、
慢回源错过切入中止、重置后重新排播。

- 最终代码在真实双进程（端口 18081/18000、轮询 0.05 s、重试上限 2）下连续复跑：
  **`SCENARIO RESULT: 77/77 checks passed`**（三次复跑全绿）。
  机器可读报告：[`docs/verification/acceptance-report.json`](docs/verification/acceptance-report.json)；
  完整输出：[`docs/verification/acceptance-77-checks.log`](docs/verification/acceptance-77-checks.log)。
- 原 56 项高档晚到断言在本次改动后**一条未改、全部保持通过**，无回归。
- 调试期间发现并修复了一个真实缺陷：慢回源期间直播先发布切入位置时，迟到的取片完成
  曾可能覆盖 `note_edge` 已作出的“错过切入”裁决；修复为终结状态不可被取片回调推翻，
  并由单元测试 `test_missed_cut_in_aborts_when_edge_publishes_first` 固化。

### 7.3 备播演练实测关键数字（最终代码）

完整日志：[`docs/verification/standby-demo.log`](docs/verification/standby-demo.log)
（`scripts/standby_demo.sh` 退出码 0）；高档晚到三剧本日志仍见
[`docs/verification/drill-demo.log`](docs/verification/drill-demo.log)。

| 备播剧本 | 裁决 | 实测关键数字 |
| --- | --- | --- |
| A：`first=4` 并行取片，推进到 edge=7/8 | `confirmed`，两片备播替换 4/5，seg6 切回原节目 | `origin_fetch_count=2`，准备耗时约 3 ms；`X-Drill-Source` 在 4/5 为 `standby`、3/6 为 `low`；edge=7 两处不连续标记，edge=8 切入标记滑出后 `DISCONTINUITY-SEQUENCE:1` 保持 |
| B：源站对 standby seg5 武装持续 500 | `aborted_read_failure`，两片都播原节目 | 接口 reason 指明失败位置 5；`standby_fetch_failure=1`、回源 2 次；清单无 `standby`/`DISCONTINUITY`，`standby.m3u8=409` |
| C：串行取片首片延迟 3 s，期间推进到 edge=3 | `aborted_position_published`（first=2 已先发布） | reason 说明 edge=3 已越过位置 2；`preparation_duration_ms≈3000`、实际回源 1 次（中止后不再请求第二片）；窗口保持全原节目 |
| 串行/并行耗时对照 | 均 `confirmed` | 串行 `delay[0.5,0.5]` 准备 ≈1006 ms；并行 `delay[1.0,1.0]` 准备 ≈1004 ms（延迟重叠而非累加） |

单元测试：`python3 -m unittest discover -s tests -v` → **14 tests OK**
（原 5 项窗口/清单一致性 + 新增 9 项：备播确认/每轮一次/边距校验/读取失败中止/
错过切入/串并行指标，以及不连续标记与序号稳定性）。

Compose 校验：`docker compose -f docker-compose.yml config` 通过（CLI v2.27.0），
渲染结果存档于 [`docs/verification/compose-config.rendered.yml`](docs/verification/compose-config.rendered.yml)
（两服务、健康检查、`depends_on: service_healthy`、端口 8000/8081、媒体只读挂载
自动包含新增的 `media/standby/`，均正确）。

---

## 8. 待补项 / 已知限制

1. **TS 是“结构合法的分发样例”，不是真实编码的音视频流**：当前样例有正确 TS 容器/PSI/
   时间戳与确定性负载，但没有 H.264/AAC 编码载荷，未用 ffmpeg/ffplay 或 hls.js 做解码
   播放验证；本沙箱也无 ffmpeg 且无法访问其下载源。若要做真实播放器联调，可用 ffmpeg
   按同一命名与 2 s 网格生成（例如 `ffmpeg -f lavfi -i testsrc=size=1280x720:rate=25 -t 24 …`
   分两档码率切片），保持 `media/manifest.json` 的 index/时间约定即可，控制面无需改动。
2. **本沙箱未实际执行 `docker compose up --build`**（无 dockerd、无 root、无法拉取
   `python:3.12-slim`/PyPI 官方源）。已用相同 Python 版本依赖与相同启动命令完成等价的
   双进程实测，并用真实 Compose CLI 校验了编排文件；在有 Docker 且能访问镜像仓库/PyPI
   的目标环境请跑 `bash scripts/verify_compose.sh` 做最终确认（构建时 pip 默认走
   pypi.org，若目标网络受限可在 Dockerfile 加 `PIP_INDEX_URL` 镜像或配置 daemon 镜像）。
3. **`/docs` 的 Swagger UI 资源已内置（`app/static/swagger`，5.36.0），浏览器无需外网即可
   打开并 Try-it-out**；`/redoc` 仍使用 CDN 资源（非题目要求），另有完全内联的 `/console`
   与 `/openapi.json`、`scripts/` 下的 curl 可供无浏览器环境使用。
4. **故障管理接口无鉴权**，源站 8081 与 `/admin/*` 仅为本地演练设计；请勿把 8081 的
   admin 接口暴露到公网（compose 已将其映射到宿主，便于直连观察；不需要时可删除
   origin 的 `ports: "8081:8081"`，drill 走 compose 内网仍正常）。
5. 可继续增强：接入真实 HLS 客户端（hls.js/ffplay）做“清单可播放”断言；把
   `http_scenario.py` 接成 CI（`verify_compose.sh` 已具备退出码）；增加可配置
   窗口长度/预取超前量；故障规则支持按时间自动过期与按命中率；把 `high_fetch_count`、
   掉档/恢复事件、备播确认/中止事件导出为 Prometheus 指标。
6. 演练是**手动步进的逻辑时钟 + 真实 HTTP 传输/延迟**的混合模型：推进节奏由操作者在
   /docs 控制，延迟故障用源站真实 wall-clock sleep；因此剧本 C 的掉档能否被观察到取决于
   连点速度（脚本用 3 s 延迟保证稳定复现），这与“高码率晚到”的演练意图一致。
7. **备播替换固定为两片、边距固定为前后各一片**（题目约束）；备播 TS 与低档同码率同
   时长但字节独立，未做真实编码器的无缝拼接验证，播放器层面的切换观感需用第 1 条的
   ffmpeg 真实码流复核。高档 `high.m3u8` 保持独立时间线、不输出备播的不连续标记
   （备播是低档的替换流，仅低档与 `standby.m3u8` 携带这些标记）。

---

## 9. 不使用 Docker 的本地复现

```bash
pip install -r requirements.txt          # 或装到任意 PYTHONPATH 目录
export MEDIA_DIR=$PWD/media
python3 origin/origin_server.py &        # :8081（不设 MEDIA_DIR 时也会自动定位 ../media）
ORIGIN_BASE_URL=http://127.0.0.1:8081 \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
python3 -m unittest discover -s tests -v # 单元测试（14 项，含备播）
python3 tools/http_scenario.py           # 77 项端到端验收（默认打 localhost:8000/8081）
bash scripts/drill_demo.sh               # 引导式高档晚到全剧本
bash scripts/standby_demo.sh             # 引导式备播排播全剧本
# 或一条命令自动拉起两个进程并验收（自动使用 /tmp/pylibs，可用 --pylibs 指定）：
python3 tools/verify_local.py
```

## 10. 交付核对

- 改动均在 `/workspace` 工作树：新增 `app/`、`origin/`、`tools/`、`scripts/`、`tests/`、
  `media/`、`docs/verification/` 与 `Dockerfile`、`docker-compose.yml`、`requirements.txt`、
  `.dockerignore`、`.gitignore`、`README.md`；`verify_tmp/`、`__pycache__/`、`*.log`
  已由 `.gitignore` 排除（证据日志按需要放在 `docs/verification/`）。
- 所有 Python 文件 `py_compile` 通过；FastAPI 应用在真实 fastapi 0.115.6 /
  uvicorn 0.34.0 / pydantic 2.14.4（即 `requirements.txt` 锁定版本）下导入成功、
  注册 23 条路由（新增 `/api/standby/schedule`、`/api/standby/state`、
  `/hls/standby.m3u8`）；`docker compose config` 校验通过；77/77 端到端与 14/14
  单元测试实测通过，原 56 项断言零回归。
