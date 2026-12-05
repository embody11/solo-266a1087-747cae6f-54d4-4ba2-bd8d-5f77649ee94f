"""pytest 公共夹具与轮询辅助。"""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def app():
    application = create_app()
    yield application
    # 测试结束时尽量等待后台任务收尾，避免守护线程跨用例干扰（状态彼此独立）。
    manager = application.state.manager
    deadline = time.time() + 15
    while time.time() < deadline:
        latest = manager._latest_job
        if latest is None or latest.status != "running":
            break
        time.sleep(0.02)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def wait_for_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict[str, Any]:
    """轮询任务直到终态，返回最终 job 字典；超时抛 AssertionError。"""
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        resp = client.get(f"/admin/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["status"] in ("succeeded", "failed"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 在 {timeout}s 内未结束，最后状态：{last}")


def wait_for_upgrade_version(client: TestClient, version: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        resp = client.get("/admin/upgrade")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["current"]["encoder_version"] == version:
            return last
        time.sleep(0.02)
    raise AssertionError(f"在线版本未切换到 {version}；最后状态：{last}")


def wait_controls_paused(client: TestClient, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        resp = client.get("/admin/test/controls")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["paused"]:
            return last
        time.sleep(0.01)
    raise AssertionError(f"重建未在预期闸门暂停；最后控制状态：{last}")


def configure_controls(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    resp = client.post("/admin/test/controls", json=kwargs)
    assert resp.status_code == 200, resp.text
    return resp.json()


def release_pause(client: TestClient) -> dict[str, Any]:
    resp = client.post("/admin/test/controls/release")
    assert resp.status_code == 200, resp.text
    return resp.json()
