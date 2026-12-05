FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Dependencies first, for layer caching
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY fixtures ./fixtures
COPY prompts ./prompts
COPY benchmark/results ./benchmark/results
COPY REPORT.md ./
RUN uv sync --frozen --no-dev && mkdir -p data

ENV PATH="/app/.venv/bin:$PATH" \
    DATABASE_PATH=/app/data/trustdesk.db \
    PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uvicorn trustdesk.web.app:app --host 0.0.0.0 --port ${PORT}"]
