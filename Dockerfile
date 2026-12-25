# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
# Pinned to a digest: a tag can be re-pointed, a digest cannot (checked 2026-10-14).
# Dependabot (docker ecosystem) proposes new digests; the tag stays for readability.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # metrics.db, budget.json, prices.json: the app user has no home, so keep them in the logs volume.
    TRIODITIS_HOME=/app/logs/trioditis \
    # Where images before 0.9.1 kept them. With both set, `serve` moves the files from here into
    # TRIODITIS_HOME when it starts (a link stays at each old path); on a new volume it does nothing.
    HLIDSKJALV_HOME=/app/logs/hlidskjalv

# Links the published image (ghcr.io/alexb-joat/trioditis) to its repository and licence.
LABEL org.opencontainers.image.source="https://github.com/alexb-joat/trioditis" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.description="Security-first LLM router: one OpenAI-compatible endpoint that picks a route and a model for each prompt."

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY requirements.txt requirements-postgres.txt ./
# --require-hashes: every package must match the lockfile hash, or the build fails.
# requirements-postgres.txt is the driver TRIODITIS_DATABASE_URL needs; without that variable nothing loads it.
RUN pip install --require-hashes --no-deps -r requirements.txt -r requirements-postgres.txt

COPY LICENSE NOTICE ./
COPY trioditis ./trioditis
COPY trioditis_metrics ./trioditis_metrics
RUN mkdir -p /app/logs && chown app /app/logs

USER 10001
EXPOSE 8787

# No proxy for this one: HTTP_PROXY, set for the cloud providers, would get the question and the router look unhealthy.
HEALTHCHECK --interval=30s --timeout=3s \
  CMD python -c "import urllib.request as r; r.build_opener(r.ProxyHandler({})).open('http://127.0.0.1:8787/health', timeout=2)"

# Binding 0.0.0.0 inside the container requires TRIODITIS_API_KEY (enforced at start).
CMD ["python", "-m", "trioditis", "--config", "/config/config.yaml", "serve", "--host", "0.0.0.0", "--port", "8787"]
