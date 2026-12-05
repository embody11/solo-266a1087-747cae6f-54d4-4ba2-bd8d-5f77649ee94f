#!/usr/bin/env python3
"""运维手册向量检索服务 —— 可运行的端到端 API 示例（仅用 Python 标准库）。

演示完整运维流程：
  1. 查看健康状态与两套编码器（v1=256 维 / v2=512 维）；
  2. 在 v1 在线索引上检索内置手册；
  3. 重建窗口内改稿（写入唯一标记）并撤稿一篇手册；
  4. 验证切换前 v1 查询已反映提交的改稿 / 撤稿；
  5. 注入一次重建故障 -> 升级失败 -> 旧版 v1 继续服务；
  6. 重试升级 v2 -> 后台重建追平 -> 一致性闸门通过后接管查询；
  7. 在 v2 上检索到刚改的标记手册，且撤稿手册不再出现。

用法：
    python3 examples/api_demo.py                 # 默认 http://127.0.0.1:8080
    BASE_URL=http://127.0.0.1:9000 python3 examples/api_demo.py
    python3 examples/api_demo.py --base-url http://localhost:8080

前置：先启动服务（Docker Compose 或 uvicorn，见 README）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

MARKER = "【API示例标记】值班联系人变更为林工，工号 OPS-DEMO-2026，专线 6688。"
MARKER_QUERY = "OPS-DEMO-2026 林工 值班联系人"
CERT_QUERY = "TLS 证书到期 续签 ACME openssl"


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict | None = None, *, expect: tuple[int, ...] = (200, 201, 202)):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            status = exc.code
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            if status not in expect:
                raise RuntimeError(f"{method} {path} -> HTTP {status}: {body}") from None
            return status, body
        body = json.loads(raw) if raw else {}
        if status not in expect:
            raise RuntimeError(f"{method} {path} -> HTTP {status}: {body}")
        return status, body

    def get(self, path: str):
        return self.call("GET", path)[1]

    def post(self, path: str, payload: dict | None = None, *, expect=(200, 201, 202)):
        return self.call("POST", path, payload or {}, expect=expect)[1]

    def put(self, path: str, payload: dict):
        return self.call("PUT", path, payload)[1]


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def show_hits(resp: dict, limit: int = 5) -> None:
    print(f"  查询词: {resp['query']!r}")
    print(
        f"  使用编码器: {resp['encoder_version']} "
        f"(dim={resp['encoder_dim']}, snapshot={resp['snapshot_id']}, "
        f"耗时 {resp['took_ms']}ms)"
    )
    for hit in resp["results"][:limit]:
        print(f"    - {hit['doc_id']:<22s} score={hit['score']:+.4f} rev={hit['revision']}  {hit['title']}")


def wait_job(client: ApiClient, job_id: str, timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/admin/jobs/{job_id}")
        if job["status"] in ("succeeded", "failed"):
            return job
        print(f"  ... 重建中 status={job['status']} phase={job['phase']} "
              f"encoded={job['encoded_docs']} rounds={job['reconcile_rounds']}")
        time.sleep(0.25)
    raise TimeoutError(f"任务 {job_id} 超时未结束")


def main() -> int:
    parser = argparse.ArgumentParser(description="运维手册向量检索 API 端到端示例")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--keep-state", action="store_true", help="不先 reset（保留当前服务状态）")
    args = parser.parse_args()

    api = ApiClient(args.base_url)

    try:
        health = api.get("/health")
    except Exception as exc:  # noqa: BLE001
        print(f"无法连接服务 {args.base_url}：{exc}\n请先启动：docker compose up --build 或 "
              f"uvicorn app.main:app --port 8080", file=sys.stderr)
        return 2

    section("0. 服务健康与编码器")
    print(json.dumps(health, ensure_ascii=False, indent=2))
    encoders = api.get("/api/encoders")
    for enc in encoders["encoders"]:
        print(f"  编码器 {enc['version']}: dim={enc['dim']} buckets={enc['buckets']} "
              f"seed={enc['seed']} fp={enc['weight_fingerprint'][:16]}…")
        print(f"    特征: {enc['feature_set']}")

    if not args.keep_state:
        section("1. 重置为内置样例状态（保证示例可重复运行）")
        api.post("/admin/reset")
        print("  已 reset：8 篇内置手册，在线版本 v1")

    section("2. v1 在线检索内置手册")
    resp = api.post("/api/search", {"query": "数据库慢查询 EXPLAIN 联合索引", "top_k": 3})
    show_hits(resp)
    assert resp["encoder_version"] == "v1"
    assert resp["results"][0]["doc_id"] == "runbook-db-slow"

    section("3. 发起 v2 升级，并在重建窗口内改稿 + 撤稿")
    # 用控制面让重建在编码阶段暂停，制造确定性的“重建中”窗口。
    api.post("/admin/test/controls", {"pause_at": "encode", "pause_after_docs": 2})
    job = api.post("/admin/upgrade", {"target": "v2", "reason": "API 示例：在线换编码器"})
    print(f"  升级任务已创建: {job['id']} -> v2 (attempt={job['attempt']})")

    # 等待重建进入暂停闸门。
    for _ in range(100):
        ctrl = api.get("/admin/test/controls")
        if ctrl["paused"]:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("重建未在预期位置暂停")
    print("  重建已在编码闸门暂停，现在提交改稿与撤稿 …")

    alert = api.get("/api/docs/runbook-alert-oncall")
    edited = api.put("/api/docs/runbook-alert-oncall", {"body": alert["body"] + "\n" + MARKER})
    print(f"  改稿提交: {edited['id']} revision={edited['revision']}")
    retracted = api.post("/api/docs/runbook-cert-expiry/retract")
    print(f"  撤稿提交: {retracted['id']} status={retracted['status']} revision={retracted['revision']}")

    section("4. 切换前：v1 查询实时反映已提交变动")
    resp = api.post("/api/search", {"query": MARKER_QUERY, "top_k": 3})
    show_hits(resp)
    assert resp["encoder_version"] == "v1"
    assert resp["results"][0]["doc_id"] == "runbook-alert-oncall"
    assert resp["results"][0]["revision"] == 2

    resp = api.post("/api/search", {"query": CERT_QUERY, "top_k": 10})
    cert_ids = [h["doc_id"] for h in resp["results"]]
    print(f"  撤稿手册检索结果包含 cert-expiry? {'runbook-cert-expiry' in cert_ids}（应为 False）")
    assert "runbook-cert-expiry" not in cert_ids

    # 放行重建。
    api.post("/admin/test/controls/release")
    job = wait_job(api, job["id"])
    print(f"  重建任务结束: status={job['status']} phase={job['phase']} "
          f"rounds={job['reconcile_rounds']}")
    if job["status"] != "succeeded":
        raise RuntimeError(f"重建意外失败: {job.get('error')}")

    section("5. 故障注入：下一次升级在编码点失败 -> 旧版继续服务 -> 重试成功")
    # 当前已是 v2；为了演示失败-重试，先把状态重置回 v1，再注入一次性故障升级 v2。
    api.post("/admin/reset")
    api.post("/admin/test/controls", {"fail_mode": "fail_next", "fail_point": "encode"})
    bad = api.post("/admin/upgrade", {"target": "v2"})
    bad_final = wait_job(api, bad["id"])
    print(f"  故障任务 {bad['id']}: status={bad_final['status']}")
    print(f"  错误信息: {bad_final['error']}")
    assert bad_final["status"] == "failed"
    status = api.get("/admin/upgrade")
    print(f"  失败后在线版本仍为: {status['current']['encoder_version']} "
          f"snapshot={status['current']['snapshot_id']} doc_count={status['current']['doc_count']}")
    assert status["current"]["encoder_version"] == "v1"

    # fail_next 已自动解除；直接重试。
    retry = api.post("/admin/upgrade/retry")
    retry_final = wait_job(api, retry["id"])
    print(f"  重试任务 {retry['id']} (attempt={retry['attempt']}): status={retry_final['status']}")
    if retry_final["status"] != "succeeded":
        raise RuntimeError(f"重试仍失败: {retry_final.get('error')}")
    for _ in range(100):
        status = api.get("/admin/upgrade")
        if status["current"]["encoder_version"] == "v2":
            break
        time.sleep(0.05)
    print(f"  重试成功，在线版本切换为: {status['current']['encoder_version']}")

    section("6. 最终验证：v2 接管，改稿可检索、撤稿已移除")
    # 上面的 reset 清掉了第 3 步的改稿/撤稿；这里重新做一次轻量改稿+撤稿并重建，
    # 以展示最终状态（也可跳过；为了示例自包含，重新走一次写入）。
    alert = api.get("/api/docs/runbook-alert-oncall")
    api.put("/api/docs/runbook-alert-oncall", {"body": alert["body"] + "\n" + MARKER})
    api.post("/api/docs/runbook-cert-expiry/retract")
    # 对当前 v2 发起一次“同版本重建”，让最新提交进入 v2 索引（增量更新其实已实时生效，
    # 这里额外演示升级接口也可用于重建；直接检索即可验证增量路径）。
    resp = api.post("/api/search", {"query": MARKER_QUERY, "top_k": 3})
    show_hits(resp)
    assert resp["encoder_version"] == "v2"
    assert resp["results"][0]["doc_id"] == "runbook-alert-oncall"

    resp = api.post("/api/search", {"query": CERT_QUERY, "top_k": 10})
    cert_ids = [h["doc_id"] for h in resp["results"]]
    print(f"  v2 下撤稿手册仍不在结果中: {'runbook-cert-expiry' not in cert_ids}")
    assert "runbook-cert-expiry" not in cert_ids

    section("示例完成：所有断言通过 ✅")
    print("""
  你可以继续尝试：
    curl -s http://127.0.0.1:8080/api/encoders | python3 -m json.tool
    curl -s -X POST http://127.0.0.1:8080/api/search \\
         -H 'Content-Type: application/json' \\
         -d '{"query":"CPU 使用率过高","top_k":3}' | python3 -m json.tool
    curl -s http://127.0.0.1:8080/admin/upgrade | python3 -m json.tool
    交互式文档: http://127.0.0.1:8080/docs
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
