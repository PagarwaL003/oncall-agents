FROM python:3.12.16-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
# Dependencies first, so a code change doesn't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# The shop's own code is run from /app rather than installed, so a code change rebuilds
# without a network (installing it would fetch the build backend each time).
COPY shop ./shop
ENV PYTHONPATH=/app

RUN useradd --create-home --uid 10001 shop
USER shop
EXPOSE 8000
# Compose picks the service with its own command, for example: uvicorn shop.orders:app ...
CMD ["uvicorn", "shop.gateway:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
