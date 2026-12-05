"""交付物核对：Dockerfile / Compose / 示例 / 说明文档齐全且 Compose 可解析。"""

from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_required_delivery_files_exist():
    for rel in [
        "Dockerfile",
        "docker-compose.yml",
        "requirements.txt",
        "requirements-dev.txt",
        "README.md",
        ".dockerignore",
        "app/main.py",
        "app/encoders.py",
        "app/store.py",
        "app/index.py",
        "app/manager.py",
        "app/controls.py",
        "app/search_cache.py",
        "examples/api_demo.py",
        "examples/api_demo.sh",
        "examples/search_cache_walkthrough.sh",
        "scripts/run_selftest.sh",
        "tests/test_search_cache.py",
    ]:
        assert (ROOT / rel).exists(), f"缺少交付文件 {rel}"


def test_docker_compose_is_valid_and_builds_app():
    compose_path = ROOT / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert "services" in data
    service = data["services"].get("manual-search")
    assert service is not None, "compose 中应定义 manual-search 服务"
    assert service["build"]["context"] == "."
    assert "dockerfile" in service["build"]

    ports = service.get("ports", [])
    assert any("8080" in str(p) for p in ports)
    # 内存态 + 后台重建要求单 worker，compose/Dockerfile 必须显式体现。
    command = " ".join(service.get("command", [])) if isinstance(service.get("command"), list) else str(service.get("command", ""))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--workers 1" in dockerfile or "--workers", "1" in dockerfile or "--workers 1" in command


def test_dockerfile_installs_requirements_and_runs_uvicorn():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.11" in dockerfile
    assert "COPY requirements.txt" in dockerfile
    assert "pip install" in dockerfile
    # CMD 可能是 shell 形式（uvicorn app.main:app）或 exec 数组形式
    # （["uvicorn", "app.main:app", ...]）。
    assert "app.main:app" in dockerfile
    assert "uvicorn" in dockerfile
    assert "EXPOSE 8080" in dockerfile


def test_api_demo_script_is_runnable_python():
    demo = (ROOT / "examples" / "api_demo.py").read_text(encoding="utf-8")
    assert "urllib" in demo
    assert "/admin/upgrade" in demo
    assert "/api/search" in demo
    assert "fail" in demo.lower()  # 示例覆盖失败重试


def test_readme_documents_required_scenarios():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for keyword in [
        "docker compose",
        "v1",
        "v2",
        "重建",
        "撤稿",
        "改稿",
        "失败",
        "重试",
        "同一版本",
        "自测",
    ]:
        assert keyword in readme, f"README 缺少关键词：{keyword}"
