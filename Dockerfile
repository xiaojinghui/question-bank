# Hugging Face Spaces single-container image.
# Builds the Nuxt SPA and bundles it with the FastAPI backend so one process
# serves the API, the background worker, and the frontend on one port.
# Uses SQLite + embedded ChromaDB (no external database required).

# --- Stage 1: build the Nuxt SPA -----------------------------------------
FROM node:22-trixie-slim AS frontend-build

ENV PNPM_HOME="/pnpm"
ENV PATH="$PNPM_HOME:$PATH"
RUN corepack enable && corepack prepare pnpm@9.15.1 --activate

WORKDIR /app
COPY frontend/pnpm-lock.yaml frontend/package.json ./
RUN --mount=type=cache,id=pnpm,target=/pnpm/store pnpm install --frozen-lockfile --ignore-scripts
COPY frontend/ ./
RUN pnpm run generate

# --- Stage 2: install Python dependencies ---------------------------------
FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim AS backend-deps

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

# --- Stage 3: runtime ------------------------------------------------------
FROM python:3.13-slim-trixie AS runtime

# Runtime system deps for PDF/Office conversion, ChromaDB and native wheels.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl dos2unix libpangocairo-1.0-0 libpangoft2-1.0-0 \
    libgomp1 pkg-config && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid 999 nonroot \
 && useradd --system --gid 999 --uid 999 --create-home nonroot
ENV USER=nonroot

COPY --from=backend-deps --chown=nonroot:nonroot /app/.venv /app/.venv
COPY --chown=nonroot:nonroot backend/ /app/

# Bundle the built SPA; the backend serves it when FRONTEND_DIST is set.
COPY --from=frontend-build --chown=nonroot:nonroot /app/.output/public /app/frontend-dist

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    FRONTEND_DIST="/app/frontend-dist" \
    DATA_DIR="/data" \
    HOST="0.0.0.0" \
    PORT="7860" \
    OPEN_UI="0" \
    QB_ROLE="server" \
    AUTO_SEED_SCHOOL_DATA="1"

USER nonroot
EXPOSE 7860

CMD ["python", "run.py", "--server"]
