FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SONORA_DATA_DIR=/data \
    SONORA_MUSIC_DIR=/music \
    SONORA_BIND=0.0.0.0 \
    SONORA_PORT=8780

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Optional: install Hiro CLI at build time if a wheel/git source is supplied via build arg.
ARG HIRO_INSTALL_SPEC=""
RUN if [ -n "$HIRO_INSTALL_SPEC" ]; then pip install --no-cache-dir "$HIRO_INSTALL_SPEC"; fi

COPY backend /app/backend
COPY frontend /app/frontend

RUN useradd -m -u 10001 sonora && mkdir -p /data /music && chown -R 10001:10001 /data /app
USER 10001:10001

EXPOSE 8780
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8780/api/health || exit 1

CMD ["uvicorn", "backend.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8780"]
