#!/usr/bin/env bash
# 运维手册向量检索服务 —— 可运行的 curl API 示例。
#
# 用法：
#   1) 先启动服务：  docker compose up --build        （或 scripts/run_selftest.sh 之外：
#                    pip install -r requirements.txt && uvicorn app.main:app --port 8080）
#   2) 再运行本脚本： bash examples/api_demo.sh
#
# 依赖：curl、python3（仅用于 JSON 美化/取字段）。
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8080}"
PY="${PYTHON:-python3}"

# 带 JSON 美化的 curl 封装：req METHOD PATH [JSON_BODY]
req() {
  local method="$1" path="$2" body="${3:-}"
  echo "\$ curl -sS -X ${method} '${BASE}${path}'${body:+ -d '${body}'}"
  if [[ -n "${body}" ]]; then
    curl -sS -X "${method}" -H 'Content-Type: application/json' -d "${body}" "${BASE}${path}" \
      | "$PY" -m json.tool --no-ensure-ascii 2>/dev/null || true
  else
    curl -sS -X "${method}" "${BASE}${path}" \
      | "$PY" -m json.tool --no-ensure-ascii 2>/dev/null || true
  fi
  echo
}

# 从 JSON 中取字段：jget FILE/STDIN 用 python
jget() { "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d'$1')'; }

wait_job() {
  local job_id="$1" status
  for _ in $(seq 1 200); do
    status="$(curl -sS "${BASE}/admin/jobs/${job_id}" | jget "['status']")"
    echo "  job ${job_id}: ${status}"
    [[ "${status}" == "succeeded" || "${status}" == "failed" ]] && return 0
    sleep 0.25
  done
  echo "等待任务超时" >&2; return 1
}

echo "########## 0. 健康检查 / 编码器 ##########"
req GET /health
req GET /api/encoders

echo "########## 1. 重置为内置样例（便于重复演示） ##########"
req POST /admin/reset '{}'

echo "########## 2. v1 检索 ##########"
req POST /api/search '{"query":"磁盘使用率超过90%怎么处理","top_k":3}'
req GET '/api/search?q=VPN%20%E6%8B%A8%E5%8F%B7%E5%A4%B1%E8%B4%A5&top_k=3'

echo "########## 3. 发起 v2 升级（编码点暂停，制造重建窗口） ##########"
req POST /admin/test/controls '{"pause_at":"encode","pause_after_docs":2}'
JOB="$(curl -sS -X POST -H 'Content-Type: application/json' \
  -d '{"target":"v2","reason":"curl 示例"}' "${BASE}/admin/upgrade")"
echo "${JOB}" | "$PY" -m json.tool --no-ensure-ascii
JOB_ID="$(echo "${JOB}" | jget "['id']")"

# 等暂停
for _ in $(seq 1 100); do
  PAUSED="$(curl -sS "${BASE}/admin/test/controls" | jget "['paused']")"
  [[ "${PAUSED}" == "True" ]] && break
  sleep 0.05
done
echo "重建已暂停，执行改稿与撤稿 …"

echo "########## 4. 重建期间改稿 + 撤稿 ##########"
ALERT="$(curl -sS "${BASE}/api/docs/runbook-alert-oncall")"
NEW_BODY="$(echo "${ALERT}" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["body"] + "\n【curl示例标记】工号 OPS-CURL-8899")')"
# 用 python 构造安全 JSON，避免中文/换行转义问题
EDIT_BODY="$("$PY" -c 'import json,sys; print(json.dumps({"body": sys.argv[1]}, ensure_ascii=False))' "${NEW_BODY}")"
req PUT /api/docs/runbook-alert-oncall "${EDIT_BODY}"
req POST /api/docs/runbook-cert-expiry/retract '{}'

echo "########## 5. 切换前 v1 查询已反映变动 ##########"
req POST /api/search '{"query":"curl示例标记 OPS-CURL-8899","top_k":3}'
req POST /api/search '{"query":"TLS 证书到期 续签","top_k":10}'

echo "########## 6. 放行重建并等待切换 ##########"
req POST /admin/test/controls/release '{}'
wait_job "${JOB_ID}"
req GET /admin/upgrade

echo "########## 7. 故障注入 + 失败后重试 ##########"
req POST /admin/reset '{}'
req POST /admin/test/controls '{"fail_mode":"fail_next","fail_point":"encode"}'
BAD="$(curl -sS -X POST -H 'Content-Type: application/json' -d '{"target":"v2"}' "${BASE}/admin/upgrade")"
BAD_ID="$(echo "${BAD}" | jget "['id']")"
wait_job "${BAD_ID}"
req GET /admin/upgrade
echo "--- 旧版 v1 仍可查询 ---"
req POST /api/search '{"query":"备份恢复演练 RTO","top_k":2}'
echo "--- 重试 ---"
RETRY="$(curl -sS -X POST "${BASE}/admin/upgrade/retry")"
RETRY_ID="$(echo "${RETRY}" | jget "['id']")"
wait_job "${RETRY_ID}"
req GET /admin/upgrade

echo "########## 完成 ##########"
echo "交互式文档: ${BASE}/docs"
