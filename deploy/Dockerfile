# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0
# AX Launchpad: one image for server, workers and demo sites.
# Build from the repo root:  docker build -f deploy/Dockerfile -t ax-launchpad .
FROM python:3.13-slim

# Chromium's own sandbox needs user namespaces, which most container runtimes block. The container is the
# isolation boundary here; run workers with a restrictive network policy (see docs/SECURITY.md).
# If your runtime allows it (e.g. a seccomp profile permitting unshare), set AXL_BROWSER_SANDBOX=true.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AXL_DATA_DIR=/data PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright AXL_BROWSER_SANDBOX=false
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# Dependencies come from uv.lock (pinned, hash-checked), so every build of a tag is the same.
RUN pip install "uv>=0.5" \
    && uv export --frozen --no-dev --extra postgres --no-emit-project -o /tmp/requirements.txt \
    && pip install --require-hashes -r /tmp/requirements.txt \
    && pip install --no-deps . \
    && python -m playwright install --with-deps chromium \
    && useradd --create-home --uid 10001 axl && mkdir -p /data && chown axl /data \
    && rm -rf /var/lib/apt/lists/*
USER axl
VOLUME /data
EXPOSE 8700
# For the control plane (`axl serve`); docker-compose.yml overrides it for workers and demo sites.
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8700/api/health')" || exit 1
ENTRYPOINT ["axl"]
CMD ["serve", "--host", "0.0.0.0"]
