FROM ghcr.io/astral-sh/uv:0.12.7 AS uv
FROM python:3.13-slim-bookworm AS base
COPY --from=uv /uv /uvx /usr/local/bin/
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy PYTHONUNBUFFERED=1

FROM base AS test
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project
COPY src ./src
COPY tests ./tests
RUN uv sync --locked
CMD ["uv", "run", "--frozen", "pytest"]

FROM base AS build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-bookworm
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY tests/fixtures/smoke_doc.md /app/fixtures/smoke_doc.md
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 KB_HOST=0.0.0.0 KB_PORT=8095
USER 10001:10001
EXPOSE 8095
ENTRYPOINT ["vigil-kb"]
CMD ["serve"]
