# The agentbus hub as a container image. Build from the repo root:
#   podman build -t agentbus-hub .        (or: docker build -t agentbus-hub -f Containerfile .)
# Run (see docs/guide.md, "In a container"):
#   podman run -d --name agentbus-hub -p 127.0.0.1:8765:8765 -v agentbus-data:/data \
#     -e ADMIN_TOKEN="$(cat ~/.agentbus/admin-token)" agentbus-hub

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first (cached unless the lockfile changes), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 agentbus \
    && mkdir /data && chown agentbus:agentbus /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    BUS_HOST=0.0.0.0 \
    BUS_PORT=8765 \
    BUS_DB_PATH=/data/hub.sqlite \
    BUS_BLOB_DIR=/data/blobs \
    BUS_ARCHIVE_DIR=/data/archive
# The database (SQLite, WAL), blobs and archives all live here. Use a named volume: SQLite's
# locking is not reliable on some host bind mounts (e.g. macOS file sharing into a VM).
VOLUME /data
USER agentbus
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/v1/health', timeout=4)"]
# ADMIN_TOKEN (or ADMIN_TOKEN_FILE, e.g. a mounted secret) must be provided at `run`.
CMD ["agentbus-hub"]
