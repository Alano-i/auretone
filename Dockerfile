FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/anlostyle/auretone" \
      org.opencontainers.image.description="Auretone — Self-hosted multi-region Apple Music lossless music server"

ARG HIRO_REF=66683851702b6b3660b2b15ea63a2a1fa48b213a
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/data \
    AURETONE_DATA_DIR=/data \
    AURETONE_MUSIC_DIR=/music \
    AURETONE_BIND=0.0.0.0 \
    AURETONE_PORT=8780

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      ffmpeg \
      git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && pip install --no-cache-dir "git+https://github.com/SyngUp/Hiro.git@${HIRO_REF}"

# Declared after the dependency layers so a version bump does not invalidate their cache.
ARG AURETONE_VERSION=0.8.4
ENV AURETONE_VERSION=${AURETONE_VERSION}
LABEL org.opencontainers.image.title="Auretone" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${AURETONE_VERSION}"

COPY LICENSE /app/LICENSE
COPY backend /app/backend
COPY frontend /app/frontend

RUN useradd --uid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin auretone \
    && mkdir -p /data /music \
    && chown -R 10001:10001 /data /app \
    && chmod -R a+rX /app

USER 10001:10001
VOLUME ["/data", "/music"]
EXPOSE 8780

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8780/api/health || exit 1

CMD ["uvicorn", "backend.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8780"]
