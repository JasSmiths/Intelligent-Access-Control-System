FROM python:3.12.16-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=131072

WORKDIR /app

RUN printf 'Acquire::Retries "5";\nAcquire::http::Timeout "30";\nAcquire::https::Timeout "30";\n' > /etc/apt/apt.conf.d/80-retries \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock README.md ./
RUN pip install pip==26.2.1 \
    && pip install uv==0.13.9 \
    && uv sync --locked --no-dev --no-install-project --compile-bytecode

# Reports use the locked Python Playwright browser in every final image.
# Installing in shared ancestry supplies Chromium and its native libraries to
# runtime as well as development; browser files remain readable by iacs.
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system iacs \
    && useradd --system --gid iacs --home-dir /app --shell /usr/sbin/nologin iacs \
    && mkdir -p /app/data /app/logs \
    && chown -R iacs:iacs /app/data /app/logs

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY tools ./tools

# Copied source may retain owner-only host permissions; runtime is non-root.
RUN chmod -R a+rX /app/app /app/alembic /app/tools \
    && chmod a+r /app/pyproject.toml /app/uv.lock /app/README.md /app/alembic.ini

RUN uv sync --locked --no-dev --no-editable --compile-bytecode

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

FROM base AS development

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && uv sync --locked --extra dev --no-editable --compile-bytecode

USER iacs
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM development AS test

CMD ["python", "-m", "pytest"]

FROM base AS runtime

USER iacs
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
