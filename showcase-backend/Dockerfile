FROM python:3.13-slim AS builder
WORKDIR /build
COPY showcase-backend/requirements.txt ./requirements.txt
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.13-slim
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8080
WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY showcase-backend/ ./showcase-backend/
COPY 04-FastApi-Guide/awesome-project/ ./04-FastApi-Guide/awesome-project/
COPY docs/banking-stats.json ./docs/banking-stats.json

RUN useradd --create-home --shell /bin/sh appuser && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request, os; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8080') + '/health', timeout=2)"
CMD ["sh", "-c", "exec uvicorn app:app --app-dir /app/showcase-backend --host 0.0.0.0 --port ${PORT:-8080} --limit-concurrency 40 --limit-max-requests 5000 --timeout-keep-alive 5"]
