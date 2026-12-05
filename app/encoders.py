"""两套固定权重的 NumPy 文本编码器。

设计要点
--------
* 不依赖任何模型下载 / 网络 / 第三方分词器：中文按字符 n-gram、英文按
  词（保留 ``a-b`` / ``a_b`` 形式的技术标识，如 ``OPS-ZL-7788``）。
* 特征经稳定的 blake2b 哈希落到固定数量的桶（feature hashing），再乘以
  编码器自带的**冻结权重矩阵** ``W``（形状 ``(buckets, dim)``），最后
  L2 归一化。``W`` 由硬编码随机种子生成，进程重启 / 容器重建后逐字节一致，
  运行期永不更新 —— 这就是“固定权重编码器”。
* 每套编码器还带一份从内置手册语料离线确定的确定性 IDF 权重
  （``idf`` 向量），用于压低跨文档高频的字符片段、抬升罕见标识，
  使余弦检索对“独特短语”敏感。未见过的哈希桶使用平滑的最大 IDF。
* 两套编码器的特征集合、桶数、种子、输出维度都不同（v1=256 维，
  v2=512 维），因此：
  - 维度不同，向量绝不能跨版本直接比较；
  - 同一查询在两套编码器下可能得到略有差异的排序，正好用于演示换版。

IDF 权重做了次线性增强（``idf ** 1.5``），让罕见的独特标识
（如工号 ``OPS-DEMO-2026``）在短查询中也能压过通用字符片段。

线程安全：编码过程只读取冻结的 ``W`` / ``idf``，所有中间数组都是
线程局部的，可被多个查询线程并发调用。
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Protocol

import numpy as np

from .seed import SeedDoc

# CJK 统一表意文字基本区（含常用汉字）。
_CJK_CHAR_RE = re.compile(r"[一-鿿]")
# 英文/数字技术词：允许内部含连字符/下划线（OPS-ZL-7788、slow_query_log），
# 同时退化为普通字母数字串。
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9\-_]*[a-z0-9]|[a-z0-9]+")

TITLE_BOOST = 3.0


def stable_hash_int(text: str) -> int:
    """跨进程稳定的字符串哈希（不使用 Python 内置 hash，其对字符串加盐）。"""
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="little")


def _fingerprint_array(arr: np.ndarray) -> str:
    return hashlib.blake2b(np.ascontiguousarray(arr).tobytes(), digest_size=16).hexdigest()


# ---------------------------------------------------------------------------
# 特征抽取：两个版本使用不同的 n-gram 集合
# ---------------------------------------------------------------------------

def features_v1(text: str) -> Counter[str]:
    """v1 特征：英文词 + 汉字 unigram + 汉字 bigram。"""
    lowered = text.lower()
    feats: Counter[str] = Counter(f"w:{w}" for w in _WORD_RE.findall(lowered))
    chars = _CJK_CHAR_RE.findall(lowered)
    feats.update(f"c1:{ch}" for ch in chars)
    feats.update(f"c2:{a}{b}" for a, b in zip(chars, chars[1:]))
    return feats


def features_v2(text: str) -> Counter[str]:
    """v2 特征：英文词 + 英文词二元组 + 汉字 unigram/bigram/trigram。

    特征更丰富、桶更多、输出维度更高，权重矩阵种子也不同。
    """
    lowered = text.lower()
    words = _WORD_RE.findall(lowered)
    feats: Counter[str] = Counter(f"w:{w}" for w in words)
    feats.update(f"wb:{a}~{b}" for a, b in zip(words, words[1:]))
    chars = _CJK_CHAR_RE.findall(lowered)
    feats.update(f"c1:{ch}" for ch in chars)
    feats.update(f"c2:{a}{b}" for a, b in zip(chars, chars[1:]))
    feats.update(f"c3:{a}{b}{c}" for a, b, c in zip(chars, chars[1:], chars[2:]))
    return feats


# ---------------------------------------------------------------------------
# 编码器
# ---------------------------------------------------------------------------

class Encoder(Protocol):
    version: str
    dim: int
    buckets: int
    seed: int
    weight_fingerprint: str

    def encode(self, text: str) -> np.ndarray: ...

    def encode_document(self, title: str, body: str) -> np.ndarray: ...

    def info(self) -> dict: ...


@dataclass(frozen=True)
class EncoderSpec:
    version: str
    dim: int
    buckets: int
    seed: int
    feature_name: str
    description: str


V1_SPEC = EncoderSpec(
    version="v1",
    dim=256,
    buckets=4096,
    seed=101,
    feature_name="word + cjk-unigram + cjk-bigram",
    description="初代编码器：汉字二元组特征，256 维冻结权重矩阵。",
)

V2_SPEC = EncoderSpec(
    version="v2",
    dim=512,
    buckets=8192,
    seed=202,
    feature_name="word + word-bigram + cjk-unigram/bigram/trigram",
    description="新一代编码器：多阶 n-gram 特征，512 维冻结权重矩阵。",
)

# IDF 对比度增强指数（固定权重的一部分）。
IDF_POWER = 1.5


class FixedWeightEncoder:
    """固定权重线性编码器：``normalized(idf(tf_hash(text)) @ W)``。"""

    def __init__(self, spec: EncoderSpec, corpus: Iterable[SeedDoc]):
        self.spec = spec
        self.version = spec.version
        self.dim = spec.dim
        self.buckets = spec.buckets
        self.seed = spec.seed
        self.feature_name = spec.feature_name
        self.description = spec.description
        self._features = features_v1 if spec.version == "v1" else features_v2

        corpus = list(corpus)
        # --- 确定性 IDF：按“哈希桶被多少篇手册命中”统计文档频率 ----------
        doc_freq = np.zeros(self.buckets, dtype=np.float64)
        for doc in corpus:
            doc_feats = self._features(doc.body)
            title_feats = self._features(doc.title)
            for feat, count in title_feats.items():
                doc_feats[feat] += count * TITLE_BOOST
            touched_buckets = {stable_hash_int(feat) % self.buckets for feat in doc_feats}
            for bucket in touched_buckets:
                doc_freq[bucket] += 1.0
        n_docs = max(len(corpus), 1)
        # 平滑 IDF；未在种子语料出现的桶 df=0 -> 最高权重（罕见特征）。
        # 再做固定的次线性增强，拉大罕见标识与通用片段的权重差距。
        idf_base = np.log((n_docs + 1.0) / (doc_freq + 1.0)) + 1.0
        self.idf = idf_base ** IDF_POWER

        # --- 冻结权重矩阵 W：硬编码种子的确定性高斯矩阵，行范数约为 1 ------
        rng = np.random.default_rng(self.seed)
        w = rng.standard_normal((self.buckets, self.dim)).astype(np.float64)
        self.W = w / math.sqrt(self.dim)

        self.weight_fingerprint = _fingerprint_array(
            np.concatenate([self.W.ravel(), self.idf.ravel()])
        )

    # -- 核心编码 -----------------------------------------------------------

    def _weighted_counts(self, text: str, title: str | None = None) -> np.ndarray:
        feats = self._features(text)
        if title:
            for feat, count in self._features(title).items():
                feats[feat] += count * TITLE_BOOST

        counts = np.zeros(self.buckets, dtype=np.float64)
        for feat, raw_count in feats.items():
            bucket = stable_hash_int(feat) % self.buckets
            # 次线性 TF，削弱重复词的主导作用。
            counts[bucket] += 1.0 + math.log(raw_count)
        return counts * self.idf

    def _project_normalize(self, weighted_counts: np.ndarray) -> np.ndarray:
        vector = weighted_counts @ self.W
        norm = float(np.linalg.norm(vector))
        if norm > 0.0:
            vector = vector / norm
        return vector.astype(np.float64, copy=False)

    def encode(self, text: str) -> np.ndarray:
        """编码搜索词（查询侧）。"""
        return self._project_normalize(self._weighted_counts(text))

    def encode_document(self, title: str, body: str) -> np.ndarray:
        """编码手册正文（索引侧）；标题特征按 TITLE_BOOST 加权。"""
        return self._project_normalize(self._weighted_counts(body, title=title))

    def info(self) -> dict:
        return {
            "version": self.version,
            "dim": self.dim,
            "buckets": self.buckets,
            "seed": self.seed,
            "feature_set": self.feature_name,
            "description": self.description,
            "weight_shape": list(self.W.shape),
            "weight_fingerprint": self.weight_fingerprint,
            "frozen": True,
        }


class EncoderRegistry:
    """版本 -> 编码器的固定注册表；服务内只存在这两套编码器。"""

    def __init__(self, encoders: list[FixedWeightEncoder]):
        self._by_version = {enc.version: enc for enc in encoders}
        if len(self._by_version) != len(encoders):
            raise ValueError("encoder versions must be unique")

    def get(self, version: str) -> FixedWeightEncoder:
        try:
            return self._by_version[version]
        except KeyError:
            raise UnknownEncoderError(
                f"未知编码器版本 {version!r}；可用版本：{sorted(self._by_version)}"
            ) from None

    def versions(self) -> list[str]:
        return sorted(self._by_version)

    def all(self) -> list[FixedWeightEncoder]:
        return [self._by_version[v] for v in self.versions()]

    def infos(self) -> list[dict]:
        return [enc.info() for enc in self.all()]


class UnknownEncoderError(KeyError):
    """请求了不存在的编码器版本。"""


def build_default_registry(corpus: Iterable[SeedDoc] = None) -> EncoderRegistry:
    """用内置种子手册构造默认注册表（v1 + v2）。"""
    if corpus is None:
        from .seed import SEED_DOCS

        corpus = SEED_DOCS
    return EncoderRegistry(
        [
            FixedWeightEncoder(V1_SPEC, corpus),
            FixedWeightEncoder(V2_SPEC, corpus),
        ]
    )
