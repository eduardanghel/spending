FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.9.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --group acceptance --no-install-project
COPY . .
RUN uv sync --frozen --no-dev --group acceptance && DJANGO_SECRET_KEY=build .venv/bin/python manage.py collectstatic --noinput
ARG APP_VERSION=dev
ENV PATH="/app/.venv/bin:$PATH" PORT=8080 APP_VERSION=$APP_VERSION
RUN useradd --uid 10001 app && chown -R app /app
USER app
CMD exec gunicorn spending.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120
