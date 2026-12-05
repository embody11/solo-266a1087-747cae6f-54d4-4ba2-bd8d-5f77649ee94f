"""FastAPI 应用：运维手册向量检索与编码器在线升级。

启动（开发 / 容器内）::

    uvicorn app.main:app --host 0.0.0.0 --port 8080

交互式文档：http://localhost:8080/docs
"""

from __future__ import annotations

import logging
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import __version__
from .config import settings
from .controls import RebuildControls
from .encoders import UnknownEncoderError, build_default_registry
from .jobs import UpgradeInProgress
from .manager import UpgradeManager
from .schemas import (
    ControlsRequest,
    DocCreate,
    DocOut,
    DocUpdate,
    EncoderInfoOut,
    HealthOut,
    SearchRequest,
    SearchResponse,
    UpgradeRequest,
    UpgradeStatusOut,
)
from .seed import SEED_DOCS
from .store import DocumentNotFound, DocumentStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("manual_search.api")


def create_app() -> FastAPI:
    app = FastAPI(
        title="运维手册向量检索服务",
        description=(
            "FastAPI + NumPy 实现的运维手册向量检索；支持两套不同维度固定权重编码器"
            "的在线后台重建、一致性闸门切换、重建期间改稿/撤稿与失败重试。"
        ),
        version=__version__,
    )

    # -- 组装核心组件（每个 app 实例一套独立内存状态，便于测试隔离） ----------
    store = DocumentStore(SEED_DOCS)
    registry = build_default_registry(SEED_DOCS)
    controls = RebuildControls()
    if settings.default_doc_delay_ms > 0:
        controls.configure(doc_delay_ms=settings.default_doc_delay_ms)
    manager = UpgradeManager(store, registry, controls)

    app.state.store = store
    app.state.registry = registry
    app.state.controls = controls
    app.state.manager = manager

    # -- 异常映射 -----------------------------------------------------------

    @app.exception_handler(DocumentNotFound)
    async def _doc_not_found(_request: Request, exc: DocumentNotFound):
        return JSONResponse(status_code=404, content={"detail": f"手册不存在: {exc.args[0]}"})

    @app.exception_handler(UnknownEncoderError)
    async def _unknown_encoder(_request: Request, exc: UnknownEncoderError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(UpgradeInProgress)
    async def _upgrade_busy(_request: Request, exc: UpgradeInProgress):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    async def _value_error(_request: Request, exc: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    # -- 基础 ---------------------------------------------------------------

    @app.get("/", tags=["meta"])
    def root() -> dict:
        snap = manager.serving
        return {
            "service": "manual-vector-search",
            "version": __version__,
            "endpoints": {
                "health": "GET /health",
                "encoders": "GET /api/encoders",
                "docs": "GET /api/docs",
                "create_doc": "POST /api/docs",
                "update_doc": "PUT /api/docs/{doc_id}",
                "retract": "POST /api/docs/{doc_id}/retract",
                "restore": "POST /api/docs/{doc_id}/restore",
                "search_post": "POST /api/search",
                "search_get": "GET /api/search?q=...",
                "upgrade": "POST /admin/upgrade",
                "retry": "POST /admin/upgrade/retry",
                "upgrade_status": "GET /admin/upgrade",
                "search_cache_stats": "GET /admin/search/cache",
                "search_cache_clear": "POST /admin/search/cache/clear",
                "test_controls": "POST /admin/test/controls",
                "reset": "POST /admin/reset",
                "docs_ui": "/docs",
            },
            "current_encoder": snap.encoder.version,
            "encoder_dim": snap.encoder.dim,
        }

    @app.get("/health", response_model=HealthOut, tags=["meta"])
    def health() -> HealthOut:
        snap = manager.serving
        return HealthOut(
            status="ok",
            service="manual-vector-search",
            version=__version__,
            current_encoder=snap.encoder.version,
            encoder_dim=snap.encoder.dim,
            doc_count=len(snap.doc_ids),
            time=time.time(),
        )

    @app.get("/api/encoders", tags=["encoders"], response_model=dict)
    def list_encoders() -> dict:
        return {
            "encoders": [EncoderInfoOut(**info).model_dump() for info in registry.infos()],
            "current_version": manager.serving.encoder.version,
        }

    # -- 手册文档管理（改稿 / 撤稿） ----------------------------------------

    @app.get("/api/docs", tags=["docs"], response_model=list[DocOut])
    def list_docs(
        status: Literal["active", "retracted", "all"] = Query(
            default="active",
            description="active=仅在用；retracted=仅已撤稿；all=全部",
        ),
    ) -> list[DocOut]:
        return [DocOut(**doc.to_dict()) for doc in store.list_docs(status)]

    @app.post("/api/docs", response_model=DocOut, status_code=201, tags=["docs"])
    def create_doc(payload: DocCreate) -> DocOut:
        doc = store.create(payload.title, payload.body)
        logger.info("新建手册 %s revision=%s", doc.id, doc.revision)
        return DocOut(**doc.to_dict())

    @app.get("/api/docs/{doc_id}", response_model=DocOut, tags=["docs"])
    def get_doc(doc_id: str) -> DocOut:
        return DocOut(**store.require(doc_id).to_dict())

    @app.put("/api/docs/{doc_id}", response_model=DocOut, tags=["docs"])
    def update_doc(doc_id: str, payload: DocUpdate) -> DocOut:
        doc = store.edit(doc_id, title=payload.title, body=payload.body)
        logger.info("改稿提交 %s revision=%s", doc.id, doc.revision)
        return DocOut(**doc.to_dict())

    @app.post("/api/docs/{doc_id}/retract", response_model=DocOut, tags=["docs"])
    def retract_doc(doc_id: str) -> DocOut:
        doc = store.retract(doc_id)
        logger.info("撤稿提交 %s revision=%s", doc.id, doc.revision)
        return DocOut(**doc.to_dict())

    @app.post("/api/docs/{doc_id}/restore", response_model=DocOut, tags=["docs"])
    def restore_doc(doc_id: str) -> DocOut:
        doc = store.restore(doc_id)
        logger.info("恢复手册 %s revision=%s", doc.id, doc.revision)
        return DocOut(**doc.to_dict())

    # -- 检索（查询钉住单一快照 / 编码器版本） -------------------------------

    def _search_response(query: str, top_k: int) -> SearchResponse:
        outcome = manager.search(query, top_k)
        return SearchResponse(
            query=outcome.query,
            top_k=top_k,
            total=len(outcome.hits),
            results=[
                {
                    "doc_id": hit.doc_id,
                    "title": hit.title,
                    "score": round(hit.score, 6),
                    "revision": hit.revision,
                }
                for hit in outcome.hits
            ],
            encoder_version=outcome.encoder_version,
            encoder_dim=outcome.dim,
            snapshot_id=outcome.snapshot.snapshot_id,
            took_ms=round(outcome.took_ms, 3),
        )

    @app.post("/api/search", response_model=SearchResponse, tags=["search"])
    def search_post(payload: SearchRequest) -> SearchResponse:
        return _search_response(payload.query, payload.top_k)

    @app.get("/api/search", response_model=SearchResponse, tags=["search"])
    def search_get(
        q: str = Query(min_length=1, max_length=500, description="搜索词"),
        top_k: int = Query(default=5, ge=1, le=20),
    ) -> SearchResponse:
        return _search_response(q, top_k)

    # -- 运维：编码器升级 ----------------------------------------------------

    @app.post("/admin/upgrade", status_code=202, tags=["admin"])
    def start_upgrade(payload: UpgradeRequest) -> dict:
        job = manager.start_upgrade(payload.target)
        if payload.reason:
            job.note(f"升级原因：{payload.reason}")
        return job.as_dict()

    @app.post("/admin/upgrade/retry", status_code=202, tags=["admin"])
    def retry_upgrade() -> dict:
        job = manager.retry_latest()
        return job.as_dict()

    @app.get("/admin/upgrade", response_model=UpgradeStatusOut, tags=["admin"])
    def upgrade_status() -> dict:
        return manager.status()

    @app.get("/admin/jobs/{job_id}", tags=["admin"])
    def get_job(job_id: str) -> dict:
        job = manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
        return job.as_dict(log_limit=200)

    @app.get("/admin/search/cache", tags=["admin"])
    def search_cache_stats() -> dict:
        """搜索词缓存状态与打分计数（核对复用 / 增量补算手册数用）。"""
        return manager.search_cache.stats_dict()

    @app.post("/admin/search/cache/clear", tags=["admin"])
    def clear_search_cache() -> dict:
        """清空搜索词缓存与计数（不影响文档库与在线快照）。"""
        return manager.search_cache.clear()

    @app.post("/admin/reset", tags=["admin"])
    def reset_state() -> dict:
        return manager.reset()

    # -- 自测 / 演示控制面（故障注入与重建闸门） -----------------------------

    @app.get("/admin/test/controls", tags=["test-control"])
    def get_controls() -> dict:
        return controls.status()

    @app.post("/admin/test/controls", tags=["test-control"])
    def set_controls(payload: ControlsRequest) -> dict:
        return controls.configure(
            fail_mode=payload.fail_mode,
            fail_point=payload.fail_point,
            doc_delay_ms=payload.doc_delay_ms,
            pause_at=payload.pause_at,
            pause_after_docs=payload.pause_after_docs,
        )

    @app.post("/admin/test/controls/release", tags=["test-control"])
    def release_controls() -> dict:
        return controls.release_pause()

    return app


# 供 `uvicorn app.main:app` 使用的默认应用实例。
app = create_app()
