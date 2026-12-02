# Dockerfile — service image (API + worker + web dashboard)
# Multi-stage build: Stage 1 builds React web frontend, Stage 2 packages Python API/worker

FROM node:20-slim AS web-builder
WORKDIR /app/web
COPY web/package*.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim-trixie AS base

LABEL maintainer="janus-team" \
      description="Adversarial code-review service (API + worker + web dashboard)"

# Install the Docker CLI used by workers to talk to the host daemon.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git docker-cli \
    && docker --version \
    && rm -rf /var/lib/apt/lists/*

# Non-root user
RUN groupadd --gid 1000 janus \
    && useradd --uid 1000 --gid janus --create-home janus

WORKDIR /app

# Install Python deps first (layer caching)
COPY requirements.txt .
# The service runs embeddings on CPU. Install the official CPU wheel first
# so resolving sentence-transformers does not pull a CUDA runtime.
RUN pip install --no-cache-dir --no-deps --index-url https://download.pytorch.org/whl/cpu 'torch==2.7.1+cpu' \
    && pip install --no-cache-dir -r requirements.txt \
    && pip check \
    && rm -rf /root/.cache

# Copy project code
COPY --chown=janus:janus . .
# Copy compiled web frontend build
COPY --from=web-builder --chown=janus:janus /app/web/dist ./web/dist

RUN install -d -o janus -g janus /app/repos /app/chroma_store

USER janus

EXPOSE 8000

# Default: run the API server
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]
