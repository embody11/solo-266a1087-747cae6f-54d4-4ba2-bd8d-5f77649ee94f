"""运行配置（全部可通过环境变量覆盖，便于 Docker Compose 使用）。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    host: str = os.environ.get("APP_HOST", "0.0.0.0")
    port: int = int(os.environ.get("APP_PORT", "8080"))
    # 初始重建每篇文档的编码延迟（毫秒），默认 0；仅用于演示拉长窗口。
    default_doc_delay_ms: float = _env_float("REBUILD_DOC_DELAY_MS", 0.0)
    # /api/search 搜索词缓存最多保留的不同搜索词数量（任务要求 32）。
    search_cache_max_terms: int = max(1, _env_int("SEARCH_CACHE_MAX_TERMS", 32))


settings = Settings()
