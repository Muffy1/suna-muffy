FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim

ENV ENV_MODE=production PYTHONPATH=/app UV_LINK_MODE=copy
WORKDIR /app

# The locked backend dependencies publish glibc wheels. Include the native
# libraries for document rendering and wget for the Compose health check.
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl git build-essential pkg-config libfreetype6-dev libjpeg62-turbo-dev \
        libpango-1.0-0 libpangoft2-1.0-0 libcairo2 libgdk-pixbuf-2.0-0 libffi8 \
        fontconfig fonts-dejavu-core fonts-liberation wget \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked

COPY . .
EXPOSE 8000

# WORKERS and TIMEOUT can be overridden by the ECS task definition.
CMD ["sh", "-c", "uv run gunicorn api:app -w ${WORKERS:-4} -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:8000 --timeout ${TIMEOUT:-75} --graceful-timeout 30 --keep-alive 65"]
