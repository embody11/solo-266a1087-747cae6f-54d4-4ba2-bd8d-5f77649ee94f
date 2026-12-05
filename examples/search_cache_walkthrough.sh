#!/usr/bin/env bash
# 搜索缓存优化 —— 改稿前后 API 请求示例 + 打分手册数核对。
#
# 演示任务要求的缓存行为（配合 app/search_cache.py），每一步都打印真实
# HTTP 请求 / 响应与 /admin/search/cache 计数，并对关键不变量做断言
# （失败则脚本非零退出）：
#   * 同一个搜索词换 top_k：复用查询向量与全量手册分数（计数不增长）；
#   * 改稿一篇后：缓存中该词只给这 1 篇改动手册补算分数（8 -> 9）；
#   * 换编码器 v1 -> v2：同一词用新版重新编码、8 篇全部重新打分（9 -> 17）；
#   * 撤稿一篇后：结果按剩余 7 篇排名补位，撤稿手册缺席。
#
# 用法：
#   1) 启动服务（任选其一）：
#        docker compose up --build        # 本仓库推荐方式（单 worker）
#        或： PYTHONPATH=. uvicorn app.main:app --host 0.0.0.0 --port 8080
#   2) 运行： bash examples/search_cache_walkthrough.sh
#      可选： BASE_URL=http://127.0.0.1:8080 bash examples/search_cache_walkthrough.sh
#
# 依赖：curl、python3（仅用标准库做 JSON 提取 / 断言）。
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8080}"
PY="${PYTHON:-python3}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

Q="数据库慢查询 EXPLAIN 联合索引"
CERT_Q="TLS 证书到期 续签 ACME openssl"
MARKER="【缓存改稿前后示例】值班手册缓存核对标记 CACHE-WALK-2026，专线 6699。"

say() { printf '\n\033[1;36m########## %s ##########\033[0m\n' "$*"; }

# stdin JSON -> 点路径取值，例如： jget counters.doc_scores_computed
jget() {
  "$PY" -c '
import json, sys
path = sys.argv[1].split(".")
d = json.load(sys.stdin)
for key in path:
    d = d[int(key)] if key.isdigit() else d[key]
print(d)
' "$1"
}

cache_field() { curl -sS "${BASE}/admin/search/cache" | jget "$1"; }
cache_counter() { cache_field "counters.$1"; }

wait_job() {
  local job_id="$1" status
  for _ in $(seq 1 200); do
    status="$(curl -sS "${BASE}/admin/jobs/${job_id}" | jget "status")"
    printf '  job %s: %s\n' "$job_id" "$status"
    [[ "$status" == "succeeded" || "$status" == "failed" ]] && return 0
    sleep 0.25
  done
  echo "等待任务超时" >&2; return 1
}

assert_eq() { # actual expected message
  if [[ "$1" != "$2" ]]; then
    echo "断言失败: $3 —— 实际=$1 期望=$2" >&2
    exit 1
  fi
  echo "  ✅ $3: $1"
}

# ---------------------------------------------------------------------------
say "0. 健康检查并 reset（reset 会清空搜索缓存，保证计数从 0 开始）"
curl -sS "${BASE}/health" | "$PY" -m json.tool --no-ensure-ascii
curl -sS -X POST "${BASE}/admin/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
echo "  已 reset：8 篇内置手册，在线 v1，缓存已清空"

# ---------------------------------------------------------------------------
say "1. 【改稿前】同一搜索词首次查询 top_k=3（编码查询 + 给 8 篇手册打分）"
printf '$ curl -sS -X POST %s/api/search -d {"query":"%s","top_k":3}\n' "$BASE" "$Q"
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":3}" > "$TMP/before_k3.json"
"$PY" -m json.tool --no-ensure-ascii < "$TMP/before_k3.json"
BEFORE_TOP1="$(jget results.0.doc_id < "$TMP/before_k3.json")"
BEFORE_TOP1_REV="$(jget results.0.revision < "$TMP/before_k3.json")"
BEFORE_TOP1_SCORE="$(jget results.0.score < "$TMP/before_k3.json")"
assert_eq "$BEFORE_TOP1" "runbook-db-slow" "改稿前 top1 为数据库慢查询手册"
assert_eq "$BEFORE_TOP1_REV" "1" "改稿前该手册 revision=1"

assert_eq "$(cache_field term_count)" "1" "缓存词数=1"
assert_eq "$(cache_counter query_vector_encodes)" "1" "查询向量编码次数=1"
assert_eq "$(cache_counter doc_scores_computed)" "8" "首次查询实际打分的手册数=8"

# ---------------------------------------------------------------------------
say "2. 【改稿前】同一个词换 top_k=10 / top_k=1：复用查询向量与全量分数"
printf '$ curl -sS -X POST %s/api/search -d {"query":"%s","top_k":10}\n' "$BASE" "$Q"
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":10}" > "$TMP/before_k10.json"
"$PY" -m json.tool --no-ensure-ascii < "$TMP/before_k10.json" | sed -n '1,45p'
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":1}" > "$TMP/before_k1.json"

assert_eq "$(cache_counter doc_scores_computed)" "8" "换 top_k=10 后打分手册数仍=8（无重算）"
assert_eq "$(cache_counter query_vector_encodes)" "1" "换 top_k 后查询向量编码次数仍=1（复用）"
assert_eq "$(cache_counter board_hits)" "2" "两次换 top_k 查询均命中分数板"

"$PY" - "$TMP/before_k3.json" "$TMP/before_k10.json" "$TMP/before_k1.json" <<'PYCHECK'
import json, sys
k3 = json.load(open(sys.argv[1], encoding="utf-8"))
k10 = json.load(open(sys.argv[2], encoding="utf-8"))
k1 = json.load(open(sys.argv[3], encoding="utf-8"))
assert [h["doc_id"] for h in k10["results"][:3]] == [h["doc_id"] for h in k3["results"]]
assert [h["score"] for h in k10["results"][:3]] == [h["score"] for h in k3["results"]]
assert k1["results"][0]["doc_id"] == k3["results"][0]["doc_id"]
assert k3["encoder_version"] == k10["encoder_version"] == k1["encoder_version"] == "v1"
assert k3["snapshot_id"] == k10["snapshot_id"] == k1["snapshot_id"]
print("  ✅ top_k=1/3/10 排名、6 位小数分数、snapshot_id 完全一致（前缀复用）")
PYCHECK

say "缓存状态：GET /admin/search/cache"
curl -sS "${BASE}/admin/search/cache" | "$PY" -m json.tool --no-ensure-ascii

# ---------------------------------------------------------------------------
say "3. 【改稿】PUT /api/docs/runbook-db-slow（追加唯一标记，revision 1 -> 2）"
ALERT="$(curl -sS "${BASE}/api/docs/runbook-db-slow")"
DB_BODY="$(printf '%s' "$ALERT" | jget body)"
NEW_BODY="$(printf '%s\n%s' "$DB_BODY" "$MARKER")"
EDIT_BODY="$("$PY" -c 'import json,sys; print(json.dumps({"body": sys.argv[1]}, ensure_ascii=False))' "$NEW_BODY")"
printf '$ curl -sS -X PUT %s/api/docs/runbook-db-slow -d {"body":"……%s……"}\n' "$BASE" "$MARKER"
curl -sS -X PUT "${BASE}/api/docs/runbook-db-slow" -H 'Content-Type: application/json' \
  -d "$EDIT_BODY" | "$PY" -m json.tool --no-ensure-ascii

assert_eq "$(cache_counter doc_scores_computed)" "9" "改稿后累计打分手册数=9（仅改动的 1 篇补算，其余 7 篇复用）"
curl -sS "${BASE}/admin/search/cache" | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
t = next(x for x in d["terms"] if x["query"] == "'"$Q"'")
print("  该词最新分数板：computed=%s reused=%s boards=%s" % (
    t["last_build_computed_docs"], t["last_build_reused_docs"], t["boards"]))
assert t["last_build_computed_docs"] == 1 and t["last_build_reused_docs"] == 7
print("  ✅ 分数板增量构成：1 篇补算 + 7 篇复用")'

# ---------------------------------------------------------------------------
say "4. 【改稿后】同一个词再次查询 top_k=3：命中新稿 revision=2、使用新分数"
printf '$ curl -sS -X POST %s/api/search -d {"query":"%s","top_k":3}\n' "$BASE" "$Q"
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":3}" > "$TMP/after_k3.json"
"$PY" -m json.tool --no-ensure-ascii < "$TMP/after_k3.json"
AFTER_TOP1="$(jget results.0.doc_id < "$TMP/after_k3.json")"
AFTER_TOP1_REV="$(jget results.0.revision < "$TMP/after_k3.json")"
AFTER_TOP1_SCORE="$(jget results.0.score < "$TMP/after_k3.json")"
assert_eq "$AFTER_TOP1" "runbook-db-slow" "改稿后 top1 仍是该手册"
assert_eq "$AFTER_TOP1_REV" "2" "改稿后返回 revision=2（标题/修订取自本次快照）"
if [[ "$AFTER_TOP1_SCORE" == "$BEFORE_TOP1_SCORE" ]]; then
  echo "  ⚠️  首条 6 位小数分数与改稿前相同（以 revision=2 与计数 +1 证明增量生效）"
else
  echo "  ✅ 首条分数更新：$BEFORE_TOP1_SCORE -> $AFTER_TOP1_SCORE"
fi
assert_eq "$(cache_counter doc_scores_computed)" "9" "改稿后的重复查询走板命中，打分计数仍=9"

# ---------------------------------------------------------------------------
say "5. 【换编码器】POST /admin/upgrade {target:v2}，切换后同一词用新版重编码重打分"
JOB="$(curl -sS -X POST "${BASE}/admin/upgrade" -H 'Content-Type: application/json' \
  -d '{"target":"v2","reason":"缓存 walkthrough：换编码器后重新编码打分"}')"
JOB_ID="$(printf '%s' "$JOB" | jget id)"
echo "  任务已创建: $JOB_ID"
wait_job "$JOB_ID"
curl -sS "${BASE}/admin/upgrade" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("  current:", json.dumps(d["current"], ensure_ascii=False))'

printf '$ curl -sS -X POST %s/api/search -d {"query":"%s","top_k":3}\n' "$BASE" "$Q"
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":3}" > "$TMP/v2_k3.json"
"$PY" -m json.tool --no-ensure-ascii < "$TMP/v2_k3.json"
assert_eq "$(jget encoder_version < "$TMP/v2_k3.json")" "v2" "换版后响应 encoder_version=v2"
assert_eq "$(jget encoder_dim < "$TMP/v2_k3.json")" "512" "换版后 encoder_dim=512"
# 计数账：首算 8（v1）+ 改稿补算 1（v1）+ 换版全量 8（v2）= 17；查询编码 2 次。
assert_eq "$(cache_counter query_vector_encodes)" "2" "同一词在 v2 下重新编码查询向量（编码次数 1 -> 2）"
assert_eq "$(cache_counter doc_scores_computed)" "17" "累计打分手册数=17（8 首算 + 1 改稿补算 + 8 换版重算）"
curl -sS "${BASE}/admin/search/cache" | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
t = next(x for x in d["terms"] if x["query"] == "'"$Q"'")
dims = t["query_vector_dims"]
assert any(k.startswith("v1:") and v == 256 for k, v in dims.items()), dims
assert any(k.startswith("v2:") and v == 512 for k, v in dims.items()), dims
print("  ✅ 同一词同时缓存 v1(256d) 与 v2(512d) 查询向量，按权重指纹隔离：", dims)'

# ---------------------------------------------------------------------------
say "6. 【撤稿】撤下证书手册后，缓存词与新查询都按剩余 7 篇排名补位"
printf '$ curl -sS -X POST %s/api/docs/runbook-cert-expiry/retract\n' "$BASE"
curl -sS -X POST "${BASE}/api/docs/runbook-cert-expiry/retract" \
  -H 'Content-Type: application/json' -d '{}' | "$PY" -m json.tool --no-ensure-ascii

# 缓存中的 Q 词随撤稿事件增量推进：只移除证书，不补算任何分数。
assert_eq "$(cache_counter doc_scores_computed)" "17" "撤稿推进不产生新的分数点积（计数仍=17）"

printf '$ curl -sS -X POST %s/api/search -d {"query":"%s","top_k":20}\n' "$BASE" "$CERT_Q"
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${CERT_Q}\",\"top_k\":20}" > "$TMP/retract.json"
"$PY" -m json.tool --no-ensure-ascii < "$TMP/retract.json"
assert_eq "$(jget total < "$TMP/retract.json")" "7" "撤稿后证书词结果总数=7（8-1），剩余手册排名补位"
if grep -q "runbook-cert-expiry" "$TMP/retract.json"; then
  echo "断言失败: 撤稿手册仍出现在结果中" >&2; exit 1
fi
echo "  ✅ 撤稿手册不在证书词结果中"

# 原缓存词 Q 在撤稿后的 v2 快照上同样返回 7 条且不含撤稿文档。
curl -sS -X POST "${BASE}/api/search" -H 'Content-Type: application/json' \
  -d "{\"query\":\"${Q}\",\"top_k\":20}" > "$TMP/q_after_retract.json"
assert_eq "$(jget total < "$TMP/q_after_retract.json")" "7" "原缓存词 Q 撤稿后 total=7"
if grep -q "runbook-cert-expiry" "$TMP/q_after_retract.json"; then
  echo "断言失败: 缓存词 Q 的结果仍含撤稿手册" >&2; exit 1
fi
echo "  ✅ 原缓存词 Q 的排名已按剩余 7 篇补位"

say "最终缓存状态"
curl -sS "${BASE}/admin/search/cache" | "$PY" -m json.tool --no-ensure-ascii

say "全部缓存核对断言通过 ✅"
cat <<'TIP'

你可以继续手工核对：
  curl -s http://127.0.0.1:8080/admin/search/cache | python3 -m json.tool
  curl -s -X POST http://127.0.0.1:8080/admin/search/cache/clear
  bash examples/api_demo.sh     # 完整重建中改稿/撤稿/故障注入/失败重试端到端
TIP
