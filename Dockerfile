FROM python:3.13-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./

FROM base AS dev
RUN uv sync --frozen --no-install-project --all-extras
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1

FROM base AS build
COPY src src
RUN uv sync --frozen --no-dev --no-editable --extra otel

FROM python:3.13-slim
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
RUN useradd --system signoff
USER signoff
EXPOSE 8000
ENTRYPOINT ["pg-signoff"]
CMD ["serve", "--host", "0.0.0.0"]
