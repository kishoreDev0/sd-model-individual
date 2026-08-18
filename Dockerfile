# --- stage 1: build the React console ---------------------------------------
# Kept in its own stage so Node and node_modules never reach the runtime image.
FROM node:22-alpine AS ui

WORKDIR /build/ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci

COPY ui/ ./
# vite.config.ts writes to ../app/static, i.e. /build/app/static
RUN npm run build


# --- stage 2: the Python service ---------------------------------------------
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libpq-dev curl \
 && rm -rf /var/lib/apt/lists/*

# requirements-ml.txt is deliberately NOT installed: torch would add ~1 GB for
# code the API never imports. Those models run on the host. See docs/ML_SETUP.md.
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY config ./config

# The built SPA, copied after ./app so it wins over any stale local build.
COPY --from=ui /build/app/static ./app/static

# data/ holds the manual-offer store, the encrypted secrets file and kill-switch
# artefacts. It is a volume in compose so nothing survives only inside the image.
RUN mkdir -p data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
