# checkov:skip=CKV_DOCKER_2:Run-to-completion Job, nothing to health-check; Kubernetes ignores Docker HEALTHCHECK anyway
# Smoke-test image: scripts/smoke.py (and scripts/load.py, D-035) plus httpx and pillow, run in-cluster as a Job so the
# owner API key stays in Key Vault + the CSI mount (D-030). Build context = repo root:
#   docker build -f app/smoke/Dockerfile -t gyazo-smoke .
# Base images are pinned by tag + digest, the same as app/api and app/worker (Dependabot
# bumps both); CI scans with Trivy (build.yml).

FROM ghcr.io/astral-sh/uv:0.13.3@sha256:bee0a2a458fd956c5df7b8b4c5fed2257b0af34866e3da7b51db0be3acb375d1 AS uv

FROM python:3.13-slim@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50
# Security: same as the api/worker images. Take Debian fixes published since the base
# digest was built, and drop pip (unused; its vendored packages were Trivy HIGH findings).
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY app/smoke/pyproject.toml app/smoke/uv.lock ./
RUN uv sync --frozen --no-dev
COPY scripts/smoke.py ./smoke.py
# Failure-experiment load generator (D-035): same two dependencies, same key handling, so it
# shares this image. Run with command ["python", "load.py"] (deploy/manifests/experiments).
COPY scripts/load.py ./load.py
RUN useradd --uid 10001 --no-create-home app
USER 10001
# Arguments are the base URL (see smoke.py); PUBLIC_BASE_URL and OWNER_API_KEY_FILE come
# from the environment.
ENTRYPOINT ["python", "smoke.py"]
