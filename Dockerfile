FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app --home /app app

COPY pyproject.toml README.md Dockerfile compose.yaml ./
COPY compose.cloud-paper.yaml ./
COPY docs ./docs
COPY deploy ./deploy
COPY config ./config
COPY src ./src
COPY migrations ./migrations
COPY scripts ./scripts
COPY tests ./tests
COPY alembic.ini ./

FROM base AS dev
RUN python -m pip install --no-cache-dir ".[dev]"
USER app

FROM base AS runtime
RUN python -m pip install --no-cache-dir .

USER app

CMD ["uvicorn", "swing_trading_assistant.api:app", "--host", "0.0.0.0", "--port", "8000"]
