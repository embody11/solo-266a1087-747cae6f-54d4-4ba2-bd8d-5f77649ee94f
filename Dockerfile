# 运维手册向量检索服务 —— 固定权重双编码器在线升级演示
FROM python:3.11-slim

# 避免 .pyc、pip 缓存，镜像更小且日志直接输出
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8080 \
    SEARCH_CACHE_MAX_TERMS=32

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 再拷贝应用代码
COPY app /app/app

# 非 root 运行
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# 必须单 worker：文档库、重建任务与在线快照都是进程内状态，
# 多 worker 会各自持有一份状态，切换协议无法跨进程生效。
# 重建在独立守护线程中进行，不阻塞事件循环 / 请求线程。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
