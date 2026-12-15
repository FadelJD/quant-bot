# kestrel paper loop image: paper and sandbox endpoints only, no live mode (docs/runbook.md).
# Build:   docker build --tag kestrel .        (or `docker compose build`, see docker-compose.yml)
# Run:     docker compose up -d                 (needs .env and a full verdict in reports/)
#
# Two stages. The builder turns this checkout into a wheel and installs it, with exactly the
# versions in uv.lock (hash-checked), into /opt/kestrel. The final image holds that environment
# and nothing else from the checkout: no sources, no tests, no .env (.dockerignore allowlists the
# build context). Plan 04b; scripts/checks/04b.py mirrors these steps without Docker.

ARG PYTHON_IMAGE=python:3.12-slim

# uv, pinned to the version CI uses (setup-uv in .github/workflows/ci.yml).
FROM ghcr.io/astral-sh/uv:0.11.32 AS uv

# ------------------------------------------------------------------------------ builder
FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/

# Extras in the image: [ml] so every strategy runs (xs_rank), [ai] so the optional narrative can
# be switched on in the config. [research] (yfinance) is for backtests only and stays out.
RUN uv build --wheel --out-dir /dist \
    && uv export --frozen --no-dev --no-emit-project --extra ml --extra ai \
        --output-file /dist/requirements.txt \
    && uv venv --python /usr/local/bin/python3 /opt/kestrel \
    && uv pip install --python /opt/kestrel/bin/python --require-hashes \
        --requirement /dist/requirements.txt \
    && uv pip install --python /opt/kestrel/bin/python --no-deps /dist/kestrel-*.whl \
    && uv pip check --python /opt/kestrel/bin/python

# ------------------------------------------------------------------------------ runtime
FROM ${PYTHON_IMAGE} AS runtime

# libgomp1: the OpenMP runtime that LightGBM's Linux wheel links against ([ml] extra). Not pinned:
# Debian replaces old package versions on security updates, so a pin would break the build.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Non-root user with a fixed uid and gid (1000), matching docker-compose.yml's default `user:`.
RUN groupadd --gid 1000 kestrel \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/kestrel \
        --shell /usr/sbin/nologin kestrel

COPY --from=builder /opt/kestrel /opt/kestrel
COPY deploy/healthcheck.py /opt/kestrel/healthcheck.py

ENV PATH="/opt/kestrel/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    NO_COLOR=1 \
    KESTREL_CONFIG=configs/paper_crypto.yaml

# The project folder: the packaged default configs (docker-compose.yml mounts the checkout's
# configs/ over them, read-only) and the folders the loop writes, owned by the kestrel user.
# `kestrel init` also writes .env and an offline doctor report; neither belongs in an image.
WORKDIR /app
RUN kestrel init --path /app \
    && rm -f /app/.env /app/reports/doctor.json \
    && mkdir -p /app/artifacts \
    && chown -R 1000:1000 /app

USER 1000:1000

# Healthy while the loop keeps completing cycles: heartbeat age against live.dead_man_bars bars
# on the market calendar (I6). Reads $KESTREL_CONFIG; see deploy/healthcheck.py.
HEALTHCHECK --interval=5m --timeout=30s --start-period=2m --retries=3 \
    CMD ["python", "/opt/kestrel/healthcheck.py"]

ENTRYPOINT ["kestrel"]
CMD ["run", "--config", "configs/paper_crypto.yaml"]
