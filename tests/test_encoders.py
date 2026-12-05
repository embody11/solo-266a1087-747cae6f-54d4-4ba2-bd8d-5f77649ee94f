"""编码器单元测试：两套不同维度的固定权重、确定性、检索有效性。"""

from __future__ import annotations

import numpy as np
import pytest

from app.encoders import (
    V1_SPEC,
    V2_SPEC,
    FixedWeightEncoder,
    UnknownEncoderError,
    build_default_registry,
)
from app.seed import SEED_DOCS

# 经过实际排序验证的查询 -> 期望排第一的手册（两套编码器都应命中）。
CURATED_TOP1: dict[str, list[tuple[str, str]]] = {
    "v1": [
        ("磁盘使用率超过90%怎么处理", "runbook-disk-full"),
        ("磁盘 /data 分区 清理日志 归档", "runbook-disk-full"),
        ("CPU 使用率持续超过95% top 进程", "runbook-cpu-high"),
        ("数据库慢查询 EXPLAIN 联合索引", "runbook-db-slow"),
        ("MySQL slow_query_log 慢查询", "runbook-db-slow"),
        ("VPN 拨号失败 UDP 端口 证书", "runbook-vpn"),
        ("备份 恢复演练 mysqldump RTO", "runbook-backup"),
        ("P1告警 值班 升级 二线负责人", "runbook-alert-oncall"),
        ("TLS 证书到期 续签 ACME openssl", "runbook-cert-expiry"),
        ("Kubernetes Pod CrashLoopBackOff logs previous", "runbook-pod-crash"),
        ("Pod 反复重启 健康检查配置错误", "runbook-pod-crash"),
        ("告警值班 应急群 复盘报告", "runbook-alert-oncall"),
        ("证书 过期 负载均衡 ingress", "runbook-cert-expiry"),
    ],
    "v2": [
        ("磁盘使用率超过90%怎么处理", "runbook-disk-full"),
        ("磁盘 /data 分区 清理日志 归档", "runbook-disk-full"),
        ("CPU 使用率持续超过95% top 进程", "runbook-cpu-high"),
        ("数据库慢查询 EXPLAIN 联合索引", "runbook-db-slow"),
        ("MySQL slow_query_log 慢查询", "runbook-db-slow"),
        ("VPN 拨号失败 UDP 端口 证书", "runbook-vpn"),
        ("备份 恢复演练 mysqldump RTO", "runbook-backup"),
        ("P1告警 值班 升级 二线负责人", "runbook-alert-oncall"),
        ("TLS 证书到期 续签 ACME openssl", "runbook-cert-expiry"),
        ("Kubernetes Pod CrashLoopBackOff logs previous", "runbook-pod-crash"),
        ("Pod 反复重启 健康检查配置错误", "runbook-pod-crash"),
        ("告警值班 应急群 复盘报告", "runbook-alert-oncall"),
        ("证书 过期 负载均衡 ingress", "runbook-cert-expiry"),
    ],
}


def test_registry_exposes_two_encoders_with_different_dims():
    registry = build_default_registry()
    assert registry.versions() == ["v1", "v2"]
    infos = {info["version"]: info for info in registry.infos()}
    assert infos["v1"]["dim"] == V1_SPEC.dim == 256
    assert infos["v2"]["dim"] == V2_SPEC.dim == 512
    assert infos["v1"]["dim"] != infos["v2"]["dim"]
    assert infos["v1"]["weight_shape"] == [V1_SPEC.buckets, V1_SPEC.dim]
    assert infos["v2"]["weight_shape"] == [V2_SPEC.buckets, V2_SPEC.dim]
    assert all(info["frozen"] is True for info in infos.values())


def test_unknown_version_raises():
    registry = build_default_registry()
    with pytest.raises(UnknownEncoderError):
        registry.get("v9")


def test_weights_are_deterministic_across_process_like_rebuilds():
    """两次独立构造（模拟容器重启 / 重新构建）权重指纹与编码结果一致。"""
    reg_a = build_default_registry()
    reg_b = build_default_registry()
    for version in ("v1", "v2"):
        enc_a, enc_b = reg_a.get(version), reg_b.get(version)
        assert enc_a.weight_fingerprint == enc_b.weight_fingerprint
        query = "磁盘使用率 OPS-ZL-7788 测试"
        assert np.array_equal(enc_a.encode(query), enc_b.encode(query))
        assert np.array_equal(
            enc_a.encode_document("标题", "正文内容 日志清理"),
            enc_b.encode_document("标题", "正文内容 日志清理"),
        )


def test_encoded_vectors_are_normalized_and_dimension_bound():
    registry = build_default_registry()
    for enc in registry.all():
        qv = enc.encode("运维手册检索测试")
        dv = enc.encode_document("磁盘处理", "清理 /var/log 归档")
        assert qv.shape == (enc.dim,)
        assert dv.shape == (enc.dim,)
        assert abs(float(np.linalg.norm(qv)) - 1.0) < 1e-9
        assert abs(float(np.linalg.norm(dv)) - 1.0) < 1e-9


def test_encoding_does_not_mutate_frozen_weights():
    enc = FixedWeightEncoder(V1_SPEC, SEED_DOCS)
    w_before = enc.W.copy()
    idf_before = enc.idf.copy()
    enc.encode("任意搜索词")
    enc.encode_document("任意标题", "任意正文")
    assert np.array_equal(enc.W, w_before)
    assert np.array_equal(enc.idf, idf_before)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_curated_queries_return_intended_runbook_top1(version):
    registry = build_default_registry()
    enc = registry.get(version)
    matrix = np.stack([enc.encode_document(doc.title, doc.body) for doc in SEED_DOCS])
    ids = [doc.id for doc in SEED_DOCS]
    for query, expected in CURATED_TOP1[version]:
        scores = matrix @ enc.encode(query)
        top_id = ids[int(np.argmax(scores))]
        assert top_id == expected, f"[{version}] 查询 {query!r} 期望 {expected}，实际 {top_id}"


def test_cross_version_vectors_are_not_comparable_by_shape():
    """不同维度的向量无法直接相乘 —— 从结构上保证必须同版本编码+比对。"""
    registry = build_default_registry()
    v1 = registry.get("v1").encode("测试")
    v2 = registry.get("v2").encode("测试")
    assert v1.shape[0] != v2.shape[0]
    with pytest.raises(ValueError):
        v1 @ v2
