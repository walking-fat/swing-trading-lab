FROM node:24-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UI_STATIC_DIR=/app/frontend/dist
WORKDIR /app/backend
COPY backend/ ./
RUN pip install --no-cache-dir . && groupadd --system app && useradd --system --gid app app
COPY --from=frontend /build/dist /app/frontend/dist
USER app
CMD ["uvicorn", "swing_trading_assistant.ui_api.app:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
