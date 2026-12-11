# artex-jadx-mcp — remote MCP server for ARTEX
#
# Build:   docker build -t artex-jadx-mcp:local .
# Run:     docker run --rm -p 9876:9876 \
#            -e ARTEX_JADX_HTTP_TOKEN="$(cat token.txt)" \
#            -v /path/to/jars:/workspace/inputs:ro \
#            -v jadx-mcp-data:/workspace \
#            artex-jadx-mcp:local
#
# The container runs as a non-root user. Mount the directory holding your .jar
# archives read-only under /workspace/inputs; set ARTEX_JADX_WORKSPACE if you
# want decompiled trees and indexes to live somewhere other than /workspace.

FROM python:3.12-slim-bookworm

ARG JADX_VERSION=1.5.0

# jadx needs a JRE. default-jre-headless pulls OpenJDK 17 on bookworm.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl unzip default-jre-headless; \
    rm -rf /var/lib/apt/lists/*

# Fetch and install jadx.
RUN set -eux; \
    curl -fsSLo /tmp/jadx.zip \
        "https://github.com/skylot/jadx/releases/download/v${JADX_VERSION}/jadx-${JADX_VERSION}.zip"; \
    mkdir -p /opt/jadx; \
    unzip -q /tmp/jadx.zip -d /opt/jadx; \
    rm /tmp/jadx.zip; \
    ln -s /opt/jadx/bin/jadx /usr/local/bin/jadx; \
    jadx --version

# Non-root user with a fixed uid, writable workspace.
RUN set -eux; \
    groupadd -g 10001 mcp; \
    useradd -u 10001 -g 10001 -d /home/mcp -m -s /bin/bash mcp; \
    mkdir -p /workspace; \
    chown -R 10001:10001 /workspace

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY artex_jadx_mcp ./artex_jadx_mcp

RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir ".[http]"

USER 10001:10001
ENV ARTEX_JADX_WORKSPACE=/workspace \
    ARTEX_JADX_BIN=/usr/local/bin/jadx \
    ARTEX_JADX_LOG_LEVEL=INFO \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
VOLUME ["/workspace"]
EXPOSE 9876

# ARTEX_JADX_HTTP_TOKEN MUST be provided at runtime; the server refuses to
# start in HTTP mode without one.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:9876/health || exit 1

ENTRYPOINT ["artex-jadx-mcp"]
CMD ["--http", "--host", "0.0.0.0", "--port", "9876"]
