FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ARG APP_UID=10001
ARG APP_GID=10001
ARG SOURCE_COMMIT=unknown

LABEL org.opencontainers.image.revision=$SOURCE_COMMIT

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    APP_CONFIG_PATH=/app/config/config.yaml

WORKDIR /app

COPY requirements.txt constraints-v0.23.0.txt /app/
RUN apt-get update \
    && apt-get install -y --no-install-recommends 7zip \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r /app/requirements.txt -c /app/constraints-v0.23.0.txt pip

COPY app /app/app
COPY history_service /app/history_service
COPY admin_service /app/admin_service
COPY scripts/migrate_segmented_history.py /app/scripts/migrate_segmented_history.py
COPY scripts/rotate_segmented_history.py /app/scripts/rotate_segmented_history.py
COPY scripts/query_segmented_history.py /app/scripts/query_segmented_history.py
COPY scripts/seal_history_segment.py /app/scripts/seal_history_segment.py
COPY config/config.example.yaml /app/config/config.example.yaml

RUN groupadd --gid "$APP_GID" app \
    && useradd --uid "$APP_UID" --gid app --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/config /app/data /app/history /app/logs /run/ssh \
    && chown -R app:app /app /run/ssh

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/livez', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
