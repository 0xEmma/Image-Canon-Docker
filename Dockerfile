# syntax=docker/dockerfile:1

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md LICENSE ./
COPY image_canon ./image_canon
RUN pip install --no-cache-dir . && useradd --create-home --uid 1000 app

# ---------------------------------------------------------------------------
# Runtime: no browser, just the sync daemon.
# ---------------------------------------------------------------------------
FROM base AS runtime

USER app

ENTRYPOINT ["image-canon-sync"]
CMD ["sync"]

# ---------------------------------------------------------------------------
# Login: includes a headful-capable Chromium for interactive Canon ID login.
# ---------------------------------------------------------------------------
FROM base AS login

USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

COPY requirements.txt requirements-login.txt /tmp/
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -r /tmp/requirements-login.txt \
    && playwright install --with-deps chromium \
    && chmod -R 755 /ms-playwright

USER app
ENTRYPOINT ["image-canon-login"]

# ---------------------------------------------------------------------------
# Test target: builds the runtime plus test dependencies and runs pytest.
# ---------------------------------------------------------------------------
FROM base AS test

USER root
RUN pip install --no-cache-dir pytest botocore
COPY tests ./tests
RUN mkdir -p downloads

ENV PYTHONPATH=/app
ENTRYPOINT ["python", "-m", "pytest", "-q"]