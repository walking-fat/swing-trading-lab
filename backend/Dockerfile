# Base pinned by digest to the running Paper image's base (Python 3.12.14, bookworm, built
# 2026-09-01; RootFS layers match). Changing it is a reviewed base change (stage_release.py).
FROM python:3.12.14-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app/backend

# Dependencies come only from the hash-locked backend/requirements*.lock (`make lock`);
# pyproject.toml ranges are the input to the lock, never resolved at build time.

RUN groupadd --system app && useradd --system --gid app --home /app app

COPY compose.yaml compose.cloud-paper.yaml .dockerignore .gitignore /app/
COPY deploy /app/deploy
COPY backend/ ./

FROM base AS dev
RUN python -m pip install --no-cache-dir --require-hashes --no-deps -r requirements-dev.lock \
 && python -m pip install --no-cache-dir --require-hashes --no-deps --target /tmp/build-deps \
      -r requirements-build.lock \
 && PYTHONPATH=/tmp/build-deps python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
 && rm -rf /tmp/build-deps \
 && python -m pip check
USER app

FROM base AS runtime
RUN python -m pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock \
 && python -m pip install --no-cache-dir --require-hashes --no-deps --target /tmp/build-deps \
      -r requirements-build.lock \
 && PYTHONPATH=/tmp/build-deps python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
 && rm -rf /tmp/build-deps \
 && python -m pip check

USER app

CMD ["uvicorn", "swing_trading_assistant.api:app", "--host", "0.0.0.0", "--port", "8000"]
