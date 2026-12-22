# syntax=docker/dockerfile:1.7

# === Stage 1: dependencies =====================================================
# Installs only the locked dependencies, so a source change reuses this layer.
FROM python:3.12-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
# speech = faster-whisper for voice notes (about 300 MB). Build with
# --build-arg EXTRAS="postgres" for a smaller image without voice support.
ARG EXTRAS="postgres speech"
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project \
      $(for extra in $EXTRAS; do printf -- '--extra %s ' "$extra"; done)

# === Stage 2: runtime ==============================================================
# No uv, no build tools, no tests: the virtualenv and the application only.
FROM python:3.12-slim AS runtime
# /practice-data is created owned by the app user so a volume mounted there
# (lab results) is writable without running as root.
RUN useradd --create-home --uid 10001 app \
 && mkdir -p /practice-data && chown app:app /practice-data
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    HF_HOME=/opt/hf-cache \
    HF_HUB_DISABLE_TELEMETRY=1
WORKDIR /app
COPY --from=deps /opt/venv /opt/venv

# Bake the speech model into the image (about 460 MB for "small") so no
# instance downloads it on its first voice note. Empty = download on first use.
ARG SPEECH_MODEL=small
RUN if [ -n "$SPEECH_MODEL" ] && python -c "import faster_whisper" 2>/dev/null; then \
      python -c "from faster_whisper.utils import download_model; download_model('$SPEECH_MODEL')" \
      && chmod -R a+rX /opt/hf-cache; \
    fi
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
COPY config ./config

# Build provenance, shown at GET /version. Set by CI; empty for local builds.
# Last, so a new commit only invalidates this small layer.
ARG GIT_SHA=""
ARG BUILD_TIME=""
ENV GIT_SHA=${GIT_SHA} \
    BUILD_TIME=${BUILD_TIME}

USER app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://localhost:{os.environ[\"PORT\"]}/health', timeout=2)"

# Migrations are not run here: several instances starting together would race.
# They run once per deploy as a separate job: `alembic upgrade head`.
CMD ["sh", "-c", "exec uvicorn --factory app.main:app_factory --host 0.0.0.0 --port ${PORT} --proxy-headers"]
