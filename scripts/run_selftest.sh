#!/usr/bin/env bash
# 交付前自测：运行全部 pytest 用例（含重建中改稿/撤稿、跨切换查询、失败重试）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON:-python3}"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT/.venv/bin/python"
fi

echo "==> 使用 Python: $PYTHON_BIN"
"$PYTHON_BIN" -c "import fastapi, numpy, pytest, httpx" 2>/dev/null || {
  echo "依赖缺失，正在安装 requirements-dev.txt ..."
  "$PYTHON_BIN" -m pip install -r "$ROOT/requirements-dev.txt"
}

echo "==> 运行 pytest"
PYTHONPATH="$ROOT" "$PYTHON_BIN" -m pytest tests "$@"

echo "==> 全部自测通过"
