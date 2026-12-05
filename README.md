# 运维手册向量检索服务（FastAPI + NumPy）

一个面向运维手册的向量检索服务，核心目标是支持**在线更换文本编码器**：

- 内置 8 篇中文运维手册样例（磁盘、CPU、K8s Pod、MySQL、VPN、备份、值班升级、TLS 证书）。
- 内置**两套固定权重、输出维度不同**的 NumPy 编码器：`v1`（256 维）与 `v2`（512 维）。
  权重由硬编码种子的确定性矩阵 + 从内置语料确定的 IDF 权重构成，进程重启 / 容器重建后逐字节一致，运行期永不更新。
- 查询使用**预计算的手册向量**做余弦比对，返回命中文档、分数、文档 revision 以及**本次查询实际使用的编码器版本与索引快照 ID**。
- `/api/search` 带**搜索词结果缓存**：LRU 最多保留 **32 个搜索词**；同一个词换 `top_k` 直接复用已算的查询向量与全量手册分数；改稿 / 新建 / 撤稿 / 恢复或索引切换后，缓存中仍保留的词只对**新增或改动的手册补算分数**（撤稿仅移除、按剩余手册排名补位）；换编码器后用新版本重新编码、全量重打分；缓存分数板按快照 ID 不可变保存，在途查询始终只用自己钉住的快照的分数与标题 / 修订号。
- 运维可 `POST /admin/upgrade` 发起升级；后台线程重建期间，改稿（`PUT /api/docs/{id}`）与撤稿（`POST /api/docs/{id}/retract`）照常提交并立即反映到当前在线索引。
- 重建候选必须通过**一致性闸门**：所有在用手册都按最新正文编码、所有撤稿都移出候选后，才原子切换查询指针到新版。
- 一次查询从编码搜索词到比对手册向量，全程持有同一个不可变 `IndexSnapshot`（绑定同一编码器与同一向量矩阵），切换中途不串版本。
- 重建失败则任务标记 `failed`，在线指针从未切换，旧版继续服务；可 `POST /admin/upgrade/retry` 重试。
- 提供 Docker Compose、可运行的 Python/curl 示例和完整 pytest 自测（含重建中改稿、撤稿、查询跨切换、失败重试、并发收敛）。

---

## 1. 快速开始（Docker Compose）

> 本仓库在交付环境中已用原生 uvicorn + pytest 实测；该沙箱没有 Docker 守护进程、
> 没有 docker CLI 且禁止 user namespace，因此未能实际 `docker compose up --build`。
> 已用 Docker Compose v2.32.4 二进制执行 `docker compose config` 完成配置校验
> （构建上下文 / 端口 / healthcheck / 单 worker / `SEARCH_CACHE_MAX_TERMS` 均正确），
> 并用与 Dockerfile CMD 完全相同的
> `uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1`
> 在宿主机真实启动，跑通缓存 walkthrough 与两个 API 示例（实测记录见第 4、8 节）。
> 在装有 Docker / Docker Compose v2 的机器上执行：

```bash
docker compose up --build
# 服务启动后：
curl -s http://127.0.0.1:8080/health
# 交互式 API 文档：http://127.0.0.1:8080/docs
```

Compose 把容器内 8080 映射到宿主机 8080，带 healthcheck；镜像基于 `python:3.11-slim`，
依赖固定版本（见 `requirements.txt`），以非 root 用户运行，且**单 uvicorn worker**
（文档库 / 重建任务 / 在线快照都是进程内状态，多 worker 会破坏切换协议）。

## 2. 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt          # 运行时依赖
# 自测还需要： pip install -r requirements-dev.txt

PYTHONPATH=. uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## 3. 可运行的 API 示例

```bash
# 端到端 Python 示例（仅标准库，自动完成：检索 -> 重建中改稿/撤稿 ->
# 故障注入 -> 失败 -> 重试 -> v2 接管 -> 断言）
python3 examples/api_demo.py
# 或指定地址：
BASE_URL=http://127.0.0.1:8080 python3 examples/api_demo.py

# curl 分步 walkthrough（同样覆盖改稿/撤稿/暂停闸门/失败重试）
bash examples/api_demo.sh

# 搜索缓存专项 walkthrough：改稿前后同一词的请求/响应 + 实际打分手册数核对
# （自动断言：首查打分 8 篇 -> 换 top_k 零重算 -> 改 1 篇只补算 1 篇 ->
#   换 v2 重编码重打分 -> 撤稿后剩余 7 篇补位；需要服务已在 8080 运行）
bash examples/search_cache_walkthrough.sh
```

手工 curl 速查：

```bash
# 健康 / 编码器清单（含维度与权重指纹）
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/api/encoders | python3 -m json.tool

# 检索（GET 或 POST）
curl -s 'http://127.0.0.1:8080/api/search?q=数据库慢查询%20EXPLAIN&top_k=3' | python3 -m json.tool
curl -s -X POST http://127.0.0.1:8080/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"磁盘使用率超过90%怎么处理","top_k":3}' | python3 -m json.tool

# 文档管理
curl -s http://127.0.0.1:8080/api/docs?status=all | python3 -m json.tool
curl -s -X PUT http://127.0.0.1:8080/api/docs/runbook-alert-oncall \
  -H 'Content-Type: application/json' \
  -d '{"body":"……最新正文……"}'
curl -s -X POST http://127.0.0.1:8080/api/docs/runbook-cert-expiry/retract

# 发起升级 / 查看状态 / 重试
curl -s -X POST http://127.0.0.1:8080/admin/upgrade \
  -H 'Content-Type: application/json' -d '{"target":"v2","reason":"换编码器"}'
curl -s http://127.0.0.1:8080/admin/upgrade | python3 -m json.tool
curl -s -X POST http://127.0.0.1:8080/admin/upgrade/retry
```

一次检索响应示例（注意 `encoder_version` / `encoder_dim` / `snapshot_id` 同源）：

```json
{
  "query": "数据库慢查询 EXPLAIN 联合索引",
  "top_k": 3,
  "total": 3,
  "results": [
    {"doc_id": "runbook-db-slow", "title": "数据库慢查询优化", "score": 0.512, "revision": 1}
  ],
  "encoder_version": "v1",
  "encoder_dim": 256,
  "snapshot_id": "snap-xxxxxxxxxxxx",
  "took_ms": 1.23
}
```

## 4. `/api/search` 搜索缓存：32 词 LRU + 增量补算

值班台反复用同一个词查手册、改一篇就要整库重打分是本次优化的出发点。
缓存实现在 `app/search_cache.py`，由 `UpgradeManager.search()` 在**钉住快照之后、
排名之前**调用；评分公式、stable 同分排序、HTTP 响应字段与小数位完全不变。

### 4.1 缓存结构与复用规则

- **词级 LRU，上限 32**：`OrderedDict[查询词, TermCache]`，第 33 个不同词进入时
  淘汰最久未使用的词（计数 `terms_evicted`）。容量可用环境变量
  `SEARCH_CACHE_MAX_TERMS` 覆盖（Compose / Dockerfile 显式设为 32）。
  同一个词换 `top_k` 不产生新词，只刷新 LRU 位置。
- **查询向量按编码器隔离复用**：每个词条目保存
  `query_vectors[编码器键]`，编码器键 = `版本:权重指纹`（如
  `v1:5169999d…` / `v2:1ab6454f…`）。同一词在同一编码器下无论换多少次
  `top_k`，查询向量只编码一次；换编码器后为新版本单独编码。
- **全量分数板按快照不可变保存**：每个词在每份快照上有一块 `ScoreBoard`
  （`doc_id -> 全量余弦分数` + 每篇 `(revision, 正文指纹)` 标记）。
  `top_k` 只是在 `snapshot.doc_ids` 顺序上做
  `np.argsort(-scores, kind="stable")[:k]`，与 `IndexSnapshot.search`
  逐行同构；命中的 `title` / `revision` **始终取自本次查询钉住的快照**，
  缓存只提供分数。每个词最多保留 16 块旧板，超出按插入序淘汰。
- **索引更新后只补算新增 / 改动的手册**：管理器在两类指针推进后调用
  `cache.on_snapshot_published(old, new)`：
  - 文档事件增量快照（改稿 / 新建 / 恢复 / 撤稿，同一编码器）：以上一块
    同编码器板为基底，`(revision, 内容指纹)` 未变的手册直接沿用旧分数
    （其手册向量逐字节相同、查询向量也已缓存），只对新增 / 改动的手册执行
    `手册向量 @ 查询向量` 并计入 `doc_scores_computed`；撤稿文档直接从板中移除，
    **不产生点积**。
  - 升级切换到不同编码器的候选快照：编码器键不同，为每个缓存词用新版编码
    查询向量，并对新快照全部手册重新打分（维度不同，旧版分数结构上不可混用）。
  - 懒构建兜底：若某份钉住的快照没有现成板（例如缓存刚被清空、或查询恰好在
    指针切换的窄窗口内先于预热到达），`cache.search()` 会针对该快照现场
    增量 / 全量构建，正确性不依赖预热时序。
- **失败与在途查询**：重建失败时 `serving` 指针从不替换，缓存的
  `on_snapshot_published` 也不会被调用，旧板继续逐分复用。分数板按
  `snapshot_id` 不可变保存、请求内同步排名，因此即使缓存已被后续更新推进，
  一个在更新前钉住旧快照的查询拿到的仍是旧快照的文档集合、标题、修订号与分数；
  后续查询只可能使用与其当前快照相符的板。
- **可观测**：`GET /admin/search/cache` 返回词表、每词访问次数 / 缓存的编码器
  向量维度 / 最新板的补算与复用篇数，以及累计计数
  （`query_vector_encodes`、`doc_scores_computed`、`doc_scores_reused`、
  `board_hits`、`board_builds_full/incremental`、`terms_evicted`、
  `snapshot_publishes` 等）；`POST /admin/search/cache/clear` 清缓存；
  `POST /admin/reset` 也会清空缓存与计数。`SearchOutcome.cache_info`
  （进程内对象，不进入 HTTP 响应）携带单次查询的命中 / 补算明细。

### 4.2 改稿前后的 API 请求示例（真实实测输出）

以下序列由 `bash examples/search_cache_walkthrough.sh` 对
`uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1`
（即 Dockerfile 的同一 CMD）真实执行，关键输出原样摘录；服务先
`POST /admin/reset` 回到 8 篇种子、v1、空缓存。

**① 改稿前，同一词首次查询 `top_k=3`** —— 编码 1 次查询向量，给 8 篇手册全量打分：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"数据库慢查询 EXPLAIN 联合索引","top_k":3}' | python3 -m json.tool
```

```json
{
  "query": "数据库慢查询 EXPLAIN 联合索引",
  "top_k": 3,
  "total": 3,
  "results": [
    {"doc_id": "runbook-db-slow", "title": "数据库慢查询优化", "score": 0.528789, "revision": 1},
    {"doc_id": "runbook-cpu-high", "title": "CPU 使用率过高排查", "score": 0.087848, "revision": 1},
    {"doc_id": "runbook-backup", "title": "数据备份与恢复演练", "score": 0.082187, "revision": 1}
  ],
  "encoder_version": "v1",
  "encoder_dim": 256,
  "snapshot_id": "snap-9dedb2e6f45d",
  "took_ms": 6.386
}
```

此时 `GET /admin/search/cache` 的计数：`term_count=1`、
`query_vector_encodes=1`、`doc_scores_computed=8`、`board_builds_full=1`。

**② 同一个词换 `top_k=10` / `top_k=1`** —— 两次都命中分数板，计数一动不动
（`doc_scores_computed=8`、`query_vector_encodes=1`、`board_hits=2`）；
`top_k=10` 的前 3 条与 ① 的 `doc_id` / 6 位小数 `score` / `snapshot_id`
逐字一致，`top_k=1` 即全量排名第 1。

**③ 改稿一篇**（给 `runbook-db-slow` 追加唯一标记，revision 1 → 2）：

```bash
curl -sS -X PUT http://127.0.0.1:8080/api/docs/runbook-db-slow \
  -H 'Content-Type: application/json' \
  -d '{"body":"<原正文>\\n【缓存改稿前后示例】值班手册缓存核对标记 CACHE-WALK-2026，专线 6699。"}'
```

提交返回 `"revision": 2`。事件驱动的在线快照增量与缓存推进同步完成，
缓存计数 `doc_scores_computed` 恰好 **8 → 9**；该词最新板明细为
`last_build_computed_docs=1`、`last_build_reused_docs=7`
（只给改动的那 1 篇补算，其余 7 篇分数复用）。

**④ 改稿后，同一个词再查 `top_k=3`** —— 走板命中（计数仍为 9），
但标题 / 修订号取自新快照，分数是按新正文算出的新值：

```json
{
  "results": [
    {"doc_id": "runbook-db-slow", "title": "数据库慢查询优化", "score": 0.461665, "revision": 2},
    {"doc_id": "runbook-cpu-high", "title": "CPU 使用率过高排查", "score": 0.087848, "revision": 1},
    {"doc_id": "runbook-backup", "title": "数据备份与恢复演练", "score": 0.082187, "revision": 1}
  ],
  "encoder_version": "v1",
  "encoder_dim": 256,
  "snapshot_id": "snap-45adc6afbda5",
  "took_ms": 0.111
}
```

（追加的标记引入大量与查询无关的字符特征并参与 L2 归一化，首条余弦分
由 0.528789 变为 0.461665；top1 与既有打分 / 排序逻辑不变。）

**⑤ 换编码器 v1 → v2**（`POST /admin/upgrade {"target":"v2"}` 任务
`succeeded` 后用同一词查询）：响应变为 `encoder_version=v2`、
`encoder_dim=512`、`snapshot_id=snap-d0bf933310c0`，首条
`runbook-db-slow score=0.412604 revision=2`。缓存计数
`query_vector_encodes` 1 → 2、`doc_scores_computed` 9 → **17**
（8 篇 v1 首算 + 1 篇改稿补算 + 8 篇 v2 全量重算）；该词条目同时持有
`v1:5169999d… → 256` 与 `v2:1ab6454f… → 512` 两个查询向量。

**⑥ 撤稿 `runbook-cert-expiry` 后**：撤稿事件推进缓存板时
`doc_scores_computed` 保持 17（只移除、不补算）；证书词
`TLS 证书到期 续签 ACME openssl` 以 `top_k=20` 查询返回
`"total": 7`，结果只含剩余 7 篇并按分数排名补位，不含
`runbook-cert-expiry`；原缓存词 Q 再查 `top_k=20` 同样 `total=7`
且不含撤稿文档。

> 上述每一步的请求、完整 JSON 与断言都可通过
> `bash examples/search_cache_walkthrough.sh` 复现；脚本内置 20 余条
> 不变量断言，任一计数 / 排序 / 契约不符即以非零码退出。

## 5. 在线换编码器的一致性协议（实现要点）

代码在 `app/`：

| 模块 | 职责 |
| --- | --- |
| `app/encoders.py` | 两套固定权重编码器（特征抽取、稳定哈希桶、冻结 `W` 矩阵、确定性 IDF、注册表） |
| `app/seed.py` | 8 篇内置运维手册样例 |
| `app/store.py` | 线程安全文档库：不可变 `Doc`、单调 `revision`/全局 `seq`、提交事件与监听器 |
| `app/index.py` | 不可变 `IndexSnapshot`（编码器+向量矩阵绑定）、revision 守卫的增量事件、`RebuildCandidate` |
| `app/controls.py` | 自测/演示控制面：故障注入（`fail_next`/`fail_always`）、逐篇延迟、编码点/切换前暂停闸门 |
| `app/jobs.py` | 重建任务状态机与结构化日志 |
| `app/manager.py` | 升级管理器：后台重建、追平循环、一致性闸门、原子切换、失败保留旧版、重试 |
| `app/main.py` | FastAPI 路由与依赖组装（`create_app()` 工厂，测试可隔离实例） |
| `app/schemas.py` | Pydantic 请求/响应模型 |
| `app/search_cache.py` | `/api/search` 搜索词 LRU 缓存（≤32 词）：查询向量按编码器复用、快照分数板、`(revision,指纹)` 守卫的增量补算与计数 |

协议时序：

1. **启动**：用 `v1` 对内置手册预计算向量，发布第一份不可变快照 `serving`。
2. **查询**：`manager.search()` 只读取一次 `serving` 引用并在整个请求中持有；
   随后进入 `SearchScoreCache.search(snapshot, query, top_k)`——缓存按该快照
   提供全量分数板（首查或板缺失时用 `snapshot.encoder` 编码查询词、
   `snapshot.vectors` 做矩阵比对；命中板则直接复用分数），排名仍用同一套
   stable 排序，命中的标题 / 修订号取自该快照。
   即使查询途中发生切换，本次请求仍使用同一版本编码器与同一份索引；
   缓存板按 `snapshot_id` 隔离，不会把新一代分数给旧快照查询。
3. **写入**：改稿/撤稿在 `DocumentStore` 锁内原子提交（revision 严格递增），
   锁外发布事件；管理器监听器以 revision 守卫把事件增量应用到**当前** serving 快照，
   生成新快照并原子替换指针，随后调用搜索缓存的 `on_snapshot_published`，
   为仍在 32 词 LRU 中的词只补算新增 / 改动手册的分数。因此重建窗口内的新查询
   始终反映已提交变动，且重复查询不再整库重打分。
4. **后台重建**：目标编码器从发起时刻的 `StoreView` 构建候选；随后进入
   *reconcile 循环*——反复读取最新视图，对 revision/正文指纹变化的文档重新编码，
   移除已撤稿文档。
5. **一致性闸门与切换**：每轮结束在**文档库提交锁**内比对候选清单与最新已提交视图
   （逐篇 `revision` + 正文指纹 + 向量维度）。只有完全一致时，才在索引指针锁内
   把 `serving` 原子替换为候选快照；否则继续追平（带 120s 收敛兜底）。
   锁顺序固定为「提交锁 → 指针锁」，写事件监听器不持有提交锁，无死锁环。
6. **切换竞争的处理**：若某变更已提交、其增量回调尚未执行而切换先发生，
   闸门保证候选已包含该 revision；迟到的回调对新快照做幂等应用时被 revision 守卫跳过；
   若回调先执行，则作用于旧快照，切换后由候选接管——不丢更新、不重复编码副作用。
7. **失败与重试**：编码异常、控制面注入故障、闸门超时等都会把任务置为 `failed`，
   切换只可能发生在闸门通过之后，因此失败时 serving 必定仍是旧版；
   `POST /admin/upgrade`（同目标）或 `POST /admin/upgrade/retry` 可再次发起，
   任务历史保留每次 attempt。

> 设计取舍：重建期的在线旧索引通过**增量维护**保持新鲜（蓝绿式双索引），
> 新编码器候选通过**全量重建 + 追平 + 闸门**保证切换点完全一致；
> 切换是一次指针原子替换，查询天然无锁、无混版。

## 6. 自测 / 故障注入

```bash
bash scripts/run_selftest.sh                 # 用 .venv 或系统 python 跑全部 pytest
# 或：
PYTHONPATH=. .venv/bin/python -m pytest tests -v
```

测试覆盖（`tests/`）：

- `test_encoders.py`：两版本维度不同（256/512）、权重跨实例确定性一致、
  向量归一化、编码不改权重、13 条精选运维查询在**两套编码器**下均把正确手册排第一、
  跨维度向量不可相乘。
- `test_store_and_snapshot.py`：CRUD/revision/seq、撤稿幂等、快照一致性视图、
  事件幂等、6 线程并发提交。
- `test_upgrade_lifecycle.py`（任务要求的四个场景）：
  - `test_edit_and_retract_during_rebuild_then_v2_takes_over`：
    用暂停闸门确定性地把重建停在编码阶段 → API 改稿（写入唯一标记
    `OPS-ZL-7788-TEST`）+ 撤稿 `runbook-cert-expiry` → 断言切换前 v1 查询
    已命中新稿（revision=2）且撤稿不在结果中 → 放行 → 任务成功、v2 接管、
    文档数 7 → v2 查询同样命中新稿、撤稿缺席、日志含 reconcile/cutover。
  - `test_concurrent_searches_observed_both_versions_during_switch` 与
    `test_query_pins_snapshot_for_whole_request_across_cutover`：
    8 线程在切换前后持续查询，断言每个结果的版本/维度与所钉快照一致、
    观测到 v1 与 v2 两代快照；并直接验证切换后旧快照仍可完整服务 v1 查询。
  - `test_encode_failure_keeps_v1_and_retry_succeeds`、
    `test_finalize_failure_after_full_build_does_not_partially_switch`、
    `test_fail_always_then_controls_off_allows_recovery`：
    注入一次性/持续性故障，断言任务 failed、在线仍 v1、查询正常；
    解除故障后 retry 成功切到 v2，任务历史保留失败与成功记录。
  - `test_upgrade_converges_under_churn_and_matches_committed_store`：
    4 个写线程持续改稿/反复撤稿恢复 + 查询线程并发，重建后停写再等切换，
    逐篇断言在线快照的文档集合、revision、正文指纹、向量与文档库最新状态
    **完全一致**（`allclose`），并再做一次 v2→v1 反向切换收敛验证。
- `test_delivery_artifacts.py`：Dockerfile / Compose / 示例 / README / 脚本齐全，
  Compose YAML 可解析且包含单 worker 与端口映射；并核对
  `app/search_cache.py` 与缓存 walkthrough / 测试文件在位。
- `test_search_cache.py`（本次缓存优化的 13 个验收用例）：
  - 同一词换 `top_k=1/3/10`：查询向量只编码 1 次、首查恰好打分 8 篇，
    后续全部板命中、计数零增长，三种 top_k 与钉住快照的 `search()`
    在 id / 顺序 / 标题 / 修订 / 分数上一致且构成前缀；
  - LRU 容量：默认 `max_terms=32`，连续 33 个词淘汰最旧词；
    小容量单元用例验证同词换 top_k 不占新词位、LRU 顺序正确；
  - 改稿一篇后缓存增量板 `computed=1 / reused=7`、累计
    `doc_scores_computed` 仅 +1；新建文档仅 +1；撤稿 `computed=0`
    且结果按剩余 7 篇补位；撤稿后恢复仅为恢复文档补算 1 篇；
  - v1→v2 切换后同一词查询向量编码 1→2、打分数 8→16（v1 8 + v2 8），
    条目同时持有 256/512 维两套向量，旧 v1 快照板仍可完整服务；
  - 编码点一次性故障导致重建 failed 时，serving 快照 id 不变、
    缓存计数不增长、查询逐分复用；重试成功后才 +1 次编码 / +8 次打分；
  - 确定性钉住用例：缓存推进到新快照后，直接对旧快照调缓存仍返回
    revision=1 的旧标题 / 旧分数；8 搜索线程 + 改稿线程 + finalize
    暂停切换的并发用例中，每次缓存结果都与其 `outcome.snapshot.search()`
    强一致，并同时观测到 v1/v2；
  - HTTP 契约：响应 JSON 键集合与 Hit 字段不变；
    `GET /admin/search/cache` 计数正确、`POST /admin/search/cache/clear`
    清零；HTTP 改稿前后同词查询 revision 1→2 且计数 +1、撤稿后 `total=7`。

### 运行时故障注入控制面（也可手工演练失败重试）

```bash
# 让下一次 v2 重建在编码第一篇时失败一次（fail_next 自动解除）
curl -s -X POST http://127.0.0.1:8080/admin/test/controls \
  -H 'Content-Type: application/json' \
  -d '{"fail_mode":"fail_next","fail_point":"encode"}'
curl -s -X POST http://127.0.0.1:8080/admin/upgrade \
  -H 'Content-Type: application/json' -d '{"target":"v2"}'
curl -s http://127.0.0.1:8080/admin/upgrade | python3 -m json.tool   # latest_job.status=failed, current=v1
curl -s -X POST http://127.0.0.1:8080/admin/upgrade/retry           # 重试 -> succeeded -> v2

# 确定性重建窗口：编码完 2 篇后暂停，等待 POST /admin/test/controls/release
curl -s -X POST http://127.0.0.1:8080/admin/test/controls \
  -H 'Content-Type: application/json' -d '{"pause_at":"encode","pause_after_docs":2}'
# 拉长重建节奏：  {"doc_delay_ms": 50}
# 重置演示状态：  curl -s -X POST http://127.0.0.1:8080/admin/reset
```

## 7. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康状态 + 当前版本/维度/文档数 |
| GET | `/` | 服务信息与端点索引 |
| GET | `/docs` | FastAPI 自动交互式文档（Swagger） |
| GET | `/api/encoders` | 两套编码器元数据（维度、种子、权重指纹） |
| GET | `/api/docs?status=active\|retracted\|all` | 手册列表 |
| POST | `/api/docs` | 新建手册 `{title, body}` |
| GET | `/api/docs/{id}` | 手册详情 |
| PUT | `/api/docs/{id}` | 改稿 `{title? , body?}`（至少一个），revision+1 |
| POST | `/api/docs/{id}/retract` | 撤稿 |
| POST | `/api/docs/{id}/restore` | 恢复（重新在用） |
| POST | `/api/search` | 检索 `{query, top_k?}` |
| GET | `/api/search?q=...&top_k=...` | 检索（curl 友好） |
| POST | `/admin/upgrade` | 发起升级 `{target:"v1"\|"v2", reason?}` → 202 任务 |
| POST | `/admin/upgrade/retry` | 重试最近目标 |
| GET | `/admin/upgrade` | 当前快照 + 最近任务与历史 + 控制面状态 |
| GET | `/admin/search/cache` | 搜索词缓存词表 / LRU 容量 / 查询向量与分数板计数（核对复用与增量补算手册数） |
| POST | `/admin/search/cache/clear` | 清空搜索词缓存与计数（不影响文档库 / 在线快照） |
| GET | `/admin/jobs/{id}` | 单个任务详情（含结构化日志） |
| POST | `/admin/reset` | 恢复内置样例并把在线版本重置为 v1（无运行任务时） |
| GET/POST | `/admin/test/controls` | 故障注入/暂停/延迟控制面（自测与演示用） |
| POST | `/admin/test/controls/release` | 释放重建暂停闸门 |

错误约定：文档不存在 → 404；枚举非法 → 422；升级进行中再次发起 → 409；
未知编码器（程序化路径）→ 400。

## 8. 已实现 / 实测 / 未完成项

**本轮（搜索缓存优化）已实现**

- 新增 `app/search_cache.py`：`SearchScoreCache`（线程安全 RLock、
  `OrderedDict` LRU，默认最多 **32 个搜索词**，`SEARCH_CACHE_MAX_TERMS`
  可覆盖）、按编码器键（版本+权重指纹）复用的查询向量、按 `snapshot_id`
  不可变保存的全量 `ScoreBoard`、`(revision, 正文指纹)` 守卫的增量板推导
  （未变手册复用分数，仅新增/改动手册执行点积并计数）、板级 LRU 上限 16、
  完整累计计数与 `stats_dict()`。
- `app/manager.py`：`search()` 改为「钉住快照 → 缓存排名」，返回携带
  `cache_info`（不进 HTTP 响应）；文档事件增量替换指针后调用
  `on_snapshot_published(old, new)`；升级闸门原子切换、锁外同样推进缓存；
  重建失败路径完全不触碰缓存；`/admin/reset` 清空缓存与计数。
- `app/main.py`：新增 `GET /admin/search/cache` 与
  `POST /admin/search/cache/clear`；根端点索引同步登记。
- `app/config.py` / `Dockerfile` / `docker-compose.yml`：新增
  `SEARCH_CACHE_MAX_TERMS=32` 配置（代码默认值同为 32）。
- 新增 `tests/test_search_cache.py`（13 个用例）与
  `examples/search_cache_walkthrough.sh`（改稿前后真实请求 + 计数断言）；
  `tests/test_delivery_artifacts.py` 把新文件纳入交付物核对。
- 既有打分公式、`np.argsort(-scores, kind="stable")` 同分排序、
  `SearchResponse` 字段与 6 位小数格式、标题/修订号取自查询所用快照等
  契约全部保持不变（缓存只替换“算分与排名的数据来源”，排名同构）。

**此前已实现（保持不变）**

- FastAPI + NumPy 完整服务；8 篇内置中文运维手册；两套确定性固定权重编码器
  （v1=256 维 / v2=512 维，不同特征集/桶数/种子/IDF），权重指纹可核验。
- 预计算手册向量索引；检索返回命中文档、分数、revision 与所用版本/快照 ID。
- 线程安全文档库（改稿/撤稿/恢复/新建，revision 与全局 seq，提交事件）。
- 后台重建 + reconcile 追平 + 提交锁内一致性闸门 + 指针原子切换；
  查询钉住不可变快照，保证单次查询编码器与索引同源。
- 重建期间增量维护当前在线索引，新查询反映已提交变动；切换不丢更新（revision 幂等守卫）。
- 重建失败保留旧版、任务日志与错误原因、可重试；支持故障注入与暂停闸门用于确定性自测。
- Dockerfile + docker-compose.yml（健康检查、非 root、单 worker、固定依赖）、
  `examples/api_demo.py`（stdlib 端到端）、`examples/api_demo.sh` 与
  `examples/search_cache_walkthrough.sh`（curl walkthrough）、
  `scripts/run_selftest.sh`、完整 pytest。

**已实测（本交付环境，Python 3.11.2 + 独立 venv：numpy 2.4.6 / fastapi 0.165.1 /
uvicorn 0.55.0 / httpx 0.29 / pydantic 2.14.4 / pytest 9.2.0 / PyYAML）**

- **全量 pytest：46 个用例全部通过（0 failures / 0 errors，JUnit XML 核对）**，
  其中原 33 个用例在缓存接入查询路径后无需修改即全绿（含重建中改稿/撤稿、
  跨切换并发、失败重试、持续写入 v1→v2→v1 收敛逐篇一致性），新增
  `tests/test_search_cache.py` 13 个用例全绿；并发钉住用例重复运行 5 次均通过。
- **实际打分手册数（缓存计数，真实运行）**：专项 walkthrough 对真实 uvicorn
  （Dockerfile 同一 CMD：`uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1`）
  实测得到完整计数账：
  - 首查同一词 `top_k=3`：`query_vector_encodes=1`、`doc_scores_computed=8`
    （8 篇手册全量打分）；
  - 同词换 `top_k=10/1`：`board_hits=2`，编码与打分数均不增长，三种 top_k
    的排名 / 6 位小数分数 / `snapshot_id` 前缀完全一致；
  - 改稿 1 篇后缓存增量板 `computed=1 / reused=7`，累计
    `doc_scores_computed 8 → 9`；改稿后同词查询走板命中（计数仍 9），
    返回 `revision=2`、首条分数 `0.528789 → 0.461665`、新快照 id；
  - v1→v2 切换后同词：查询编码 `1 → 2`，累计打分 `9 → 17`
    （8 v1 首算 + 1 改稿补算 + 8 v2 全量重算），缓存中并存
    `v1:<指纹>→256` 与 `v2:<指纹>→512` 两套查询向量，响应
    `encoder_version=v2 / encoder_dim=512`；
  - 撤稿证书手册：撤稿推进 `doc_scores_computed` 不变（17），证书词
    `top_k=20` 返回 `total=7` 且撤稿文档缺席，原缓存词同样补位为 7 条。
  - `bash examples/search_cache_walkthrough.sh` 退出码 0，内置断言全部通过。
- 同一真实服务上 `python3 examples/api_demo.py`（stdlib 端到端：重建中改稿/撤稿、
  故障注入、失败、重试、v2 接管）与 `bash examples/api_demo.sh` 均退出码 0。
- Compose 文件用 Docker Compose v2.32.4 二进制执行 `docker compose -f docker-compose.yml config`
  通过：服务、构建上下文、`8080:8080` 端口、healthcheck、
  `SEARCH_CACHE_MAX_TERMS="32"`、单 worker（Dockerfile CMD）均正确解析。
- 13 条精选中文运维查询在两套编码器下 top-1 均为正确手册（原有测试）；
  缓存路径在所有这些查询上与 `IndexSnapshot.search` 同序同分（测试内
  `allclose` / 精确 id 顺序断言）。

**未完成 / 已知限制（如实说明）**

- 交付沙箱内**没有 Docker 守护进程、没有 docker CLI、且禁止 user namespace
  （`unshare -Ur` 被拒）、无 sudo**，因此无法实际执行 `docker compose up --build`
  启动容器；本轮已用 Compose v2 做 `config` 级校验，并在宿主机用**与 Dockerfile
  完全相同的 uvicorn 单 worker 命令**真实启动服务完成全部 API 实测。
  在装有 Docker / Compose v2 的机器上 `docker compose up --build` 应可直接运行；
  首次构建会从 PyPI 拉取固定版本依赖（沙箱内已用同版本依赖验证代码）。
- 缓存是**进程内、单实例**结构，与既有单 worker 协议一致；多副本 / 多 worker
  部署时各进程缓存独立（正确性不受影响，只是命中率不共享），未做跨进程缓存同步。
- 缓存的增量复用以 `(revision, 正文指纹)` + 编码器权重指纹为不变量；
  编码器权重在本服务中固定且注册表单例，若未来引入“同版本号热更新权重”
  需要额外的权重版本失效机制（当前 `encoder_cache_key` 已含指纹，换权重即换键）。
- 分数板每词最多保留 16 块快照板、词最多 32 个；极端高频写入下旧板会被淘汰，
  钉住旧快照的查询若板被淘汰会现场针对该快照重建（结果仍正确，仅少一次复用）；
  缓存计数为进程启动 / reset 后的累计值，重启后归零（与内存态服务一致）。
- 编码器是**字符 n-gram 哈希 + 确定性冻结线性矩阵**的轻量实现（无外部模型、
  无分词器、无 GPU），擅长关键词/短语重叠；不是语义向量模型，对同义改写
  （如“磁盘满了” vs “磁盘使用率超过 90%”）的泛化有限。
- 状态全部在进程内存：容器重启后回到内置 8 篇样例（改稿/撤稿/缓存均不持久化）；
  单实例单 worker 是切换协议成立的前提，未做跨进程/多副本索引同步。
- 文档写入没有乐观锁/并发编辑合并（最后提交者胜）；一致性协议保证的是
  “已提交状态”在切换点被完整编码与查询可见。
- 测试控制面 `/admin/test/controls`、`/admin/reset` 与缓存观测端点无鉴权，
  仅供本地/演示；生产部署应移除或加鉴权，并把状态持久化、加指标/鉴权/多副本等
  运维能力补齐。
