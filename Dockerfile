# pavuuk: Montagora participant agent — listener + LLM reverse proxy + egress proxy + FreeHand in bwrap.
# Runtime image; the agent runs as the unprivileged user `pavuuk` (uid 1000).
FROM python:3.14-slim-bookworm

# Baked in by CI (build-args): git sha, version tag, build date; read at runtime by /health, /stats, admin footer.
ARG VCS_REF=unknown
ARG VERSION=dev
ARG BUILD_DATE=unknown
LABEL org.opencontainers.image.revision=$VCS_REF \
      org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.created=$BUILD_DATE
ENV PAVUUK_VERSION=$VERSION \
    PAVUUK_COMMIT=$VCS_REF \
    PAVUUK_BUILD_DATE=$BUILD_DATE

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/home/pavuuk/.local/bin:${PATH}" \
    DATA_DIR=/data \
    PROXY_UDS=/run/pavuuk/proxy.sock \
    LISTEN_ADMIN=0.0.0.0:18768 \
    PAVUUK_HARNESS=freehand

# bubblewrap: the sandbox; git: FreeHand snapshots; tini: reap sandboxed children; curl: healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap git ca-certificates curl tini procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -s /bin/bash pavuuk \
 && mkdir -p /data /run/pavuuk \
 && chown -R pavuuk:pavuuk /data /run/pavuuk

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY pavuuk ./pavuuk
COPY scripts ./scripts
RUN uv sync --frozen --no-dev --no-editable

# FreeHand lives in its own uv tool venv under the agent's home; the sandbox mounts that venv read-only.
USER pavuuk
ENV UV_TOOL_DIR=/home/pavuuk/.local/share/uv/tools \
    UV_TOOL_BIN_DIR=/home/pavuuk/.local/bin
RUN uv tool install freehand-ai --python /usr/local/bin/python3.14

VOLUME ["/data"]
EXPOSE 18768
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS 127.0.0.1:18768/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/.venv/bin/pavuuk"]
