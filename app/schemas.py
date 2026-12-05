"""API 请求 / 响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class DocOut(BaseModel):
    id: str
    title: str
    body: str
    status: Literal["active", "retracted"]
    revision: int
    created_at: float
    updated_at: float


class DocCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200, description="手册标题")
    body: str = Field(min_length=1, max_length=20000, description="手册正文（支持中文）")


class DocUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, min_length=1, max_length=20000)

    @model_validator(mode="after")
    def _at_least_one(self) -> "DocUpdate":
        if self.title is None and self.body is None:
            raise ValueError("title 与 body 至少提供一个字段")
        return self


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="搜索词")
    top_k: int = Field(default=5, ge=1, le=20)


class HitOut(BaseModel):
    doc_id: str
    title: str
    score: float
    revision: int


class SearchResponse(BaseModel):
    query: str
    top_k: int
    total: int
    results: list[HitOut]
    # 本次查询实际使用的编码器版本与索引快照 —— 同一查询二者同源。
    encoder_version: str
    encoder_dim: int
    snapshot_id: str
    took_ms: float


class EncoderInfoOut(BaseModel):
    version: str
    dim: int
    buckets: int
    seed: int
    feature_set: str
    description: str
    weight_shape: list[int]
    weight_fingerprint: str
    frozen: bool


class UpgradeRequest(BaseModel):
    target: Literal["v1", "v2"] = Field(description="目标编码器版本（两套维度不同的固定权重编码器）")
    reason: str | None = Field(default=None, max_length=500)


class JobLogEntry(BaseModel):
    ts: float
    phase: str
    message: str


class JobOut(BaseModel):
    id: str
    target_version: str
    attempt: int
    status: Literal["running", "succeeded", "failed"]
    phase: str
    started_at: float
    finished_at: float | None
    duration_s: float
    error: str | None
    encoded_docs: int
    active_docs_total: int
    reconcile_rounds: int
    cutover_seq: int | None
    old_version: str | None
    new_version: str | None
    cutover_snapshot_id: str | None
    logs: list[dict]


class SnapshotStatusOut(BaseModel):
    snapshot_id: str
    encoder_version: str
    dim: int
    doc_count: int
    watermark_seq: int
    built_at: float


class UpgradeStatusOut(BaseModel):
    current: SnapshotStatusOut
    available_versions: list[str]
    latest_job: JobOut | None
    recent_jobs: list[JobOut]
    controls: dict


class ControlsRequest(BaseModel):
    fail_mode: Literal["off", "fail_next", "fail_always"] | None = None
    fail_point: Literal["encode", "finalize"] | None = None
    doc_delay_ms: float | None = Field(default=None, ge=0, le=60000)
    pause_at: Literal["none", "encode", "finalize"] | None = None
    pause_after_docs: int | None = Field(default=None, ge=0, le=10000)


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
    current_encoder: str
    encoder_dim: int
    doc_count: int
    time: float
