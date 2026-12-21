# Entra ID Secrets Notification System
# Stages: builder (locked venv), development (tests), production (default)

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv


FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS builder

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1

WORKDIR /app

COPY pyproject.toml uv.lock ./

# Versions and hashes come from uv.lock; --locked fails if it is out of date
RUN uv sync --locked --no-install-project


# Run tests: docker build --target development -t entra-dev . && docker run --rm entra-dev
FROM builder AS development

RUN uv sync --locked --no-install-project --extra dev \
    && useradd --create-home --shell /usr/sbin/nologin --uid 1000 appuser

COPY src/ ./src/
COPY tests/ ./tests/

ENV PATH="/opt/venv/bin:$PATH"
USER appuser

ENTRYPOINT ["python", "-m", "pytest", "-p", "no:cacheprovider"]


FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS production

WORKDIR /app

RUN useradd --no-create-home --shell /usr/sbin/nologin --uid 1000 appuser

# Code and venv stay root-owned, so the running process cannot modify them
COPY --from=builder /opt/venv /opt/venv
COPY src/ ./src/

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONFAULTHANDLER=1

USER appuser

# Only used when API_ENABLED=true (configurable via API_PORT)
EXPOSE 8080

# Health check - verify the application can be imported
HEALTHCHECK --interval=5m --timeout=30s --start-period=10s --retries=3 \
    CMD python -c "from src.main import main; print('OK')" || exit 1

ENTRYPOINT ["python", "-m", "src.main"]
