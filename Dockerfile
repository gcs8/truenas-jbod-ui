FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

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

COPY requirements.txt /app/requirements.txt
COPY requirements.lock /app/requirements.lock
RUN apt-get update \
    # nfs-common provides mount.nfs for opt-in NFS archive targets
    # (docker-compose.backup-nfs.yml); about 1.1 MB plus small libraries.
    # Request these base packages explicitly so signed security updates are
    # installed even when the pinned Python base predates them.
    && apt-get install -y --no-install-recommends 7zip nfs-common \
        openssl libssl3t64 openssl-provider-legacy libzstd1 \
        libc6 libc-bin login.defs passwd \
    && rm -rf /var/lib/apt/lists/* \
    # requirements.lock pins every package, direct and transitive, by version
    # and hash, so the image never resolves a dependency at build time. It is
    # generated from requirements.txt (CONTRIBUTING.md, "Things that must move
    # together").
    && env -u PYTHONDONTWRITEBYTECODE pip install --no-cache-dir --require-hashes -r /app/requirements.lock

COPY app /app/app
COPY history_service /app/history_service
COPY admin_service /app/admin_service
COPY scripts/migrate_segmented_history.py /app/scripts/migrate_segmented_history.py
COPY scripts/rotate_segmented_history.py /app/scripts/rotate_segmented_history.py
COPY scripts/query_segmented_history.py /app/scripts/query_segmented_history.py
COPY scripts/seal_history_segment.py /app/scripts/seal_history_segment.py
COPY config/config.example.yaml /app/config/config.example.yaml

# The scheduler can run as a different UID with no DAC override. Normalize only
# shipped files, not runtime state, secrets, or the deployment's fence mount.
RUN groupadd --gid "$APP_GID" app \
    && useradd --uid "$APP_UID" --gid app --no-create-home --shell /usr/sbin/nologin app \
    && python -m compileall -q /app/app /app/admin_service /app/history_service /app/scripts \
    && chmod -R u=rwX,go=rX app admin_service history_service scripts \
        config/config.example.yaml requirements.txt requirements.lock \
    && mkdir -p /app/config /app/data /app/history /app/logs /run/ssh \
    && chown -R app:app /app /run/ssh

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/livez', timeout=4)"

# Hold the deployment writer fence (shared flock on the ./writer-fence mount)
# for the container's whole life, then exec the command (#884).
ENTRYPOINT ["python", "-I", "/app/app/writer_fence.py", "--"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
