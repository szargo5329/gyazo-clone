# checkov:skip=CKV_DOCKER_2:Kubernetes ignores Docker HEALTHCHECK; liveness/readiness probes are set in the manifests (M3), compose has its own healthcheck
# Worker image. Build context = repo root:
#   docker build -f app/worker/Dockerfile -t gyazo-worker .

FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
# Security: take Debian fixes published since the base digest was built, and drop pip
# (the app runs from the uv venv; pip's vendored urllib3/msgpack/pkg_resources were the
# Trivy HIGH findings). Dependabot's digest bumps make the upgrade a no-op over time.
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY app/api/pyproject.toml app/api/pyproject.toml
COPY app/worker/pyproject.toml app/worker/pyproject.toml
RUN uv sync --frozen --no-dev --package gyazo-worker --no-install-workspace
COPY app/worker/gyazo_worker app/worker/gyazo_worker
RUN uv sync --frozen --no-dev --package gyazo-worker
RUN useradd --uid 10001 --no-create-home app
USER 10001
# Prometheus /metrics, in-cluster scrape only (docs/metrics.md). METRICS_PORT=0 turns it off.
ENV METRICS_PORT=9100 \
    PROMETHEUS_DISABLE_CREATED_SERIES=True
EXPOSE 9100
CMD ["python", "-m", "gyazo_worker.worker"]
