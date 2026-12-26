ARG DOCKERHUB_PREFIX=
FROM ${DOCKERHUB_PREFIX}python:3.12-slim

ARG DEBIAN_MIRROR=
ARG DEBIAN_SECURITY_MIRROR=
ARG PYPI_INDEX_URL=

ENV APIVE_CONTAINER=1
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    APIVE_SECRET_KEY_STORAGE=file \
    APIVE_BASE_DIR=/data \
    APIVE_ADMIN_API_PORT=8765 \
    APIVE_CORS_ORIGINS=http://localhost:5174,http://127.0.0.1:5174 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

RUN if [ -n "$DEBIAN_SECURITY_MIRROR" ]; then \
        sed -i "s#URIs: http://deb.debian.org/debian-security#URIs: ${DEBIAN_SECURITY_MIRROR%/}#g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && if [ -n "$DEBIAN_MIRROR" ]; then \
        sed -i "s#URIs: http://deb.debian.org/debian#URIs: ${DEBIAN_MIRROR%/}#g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN if [ -n "$PYPI_INDEX_URL" ]; then \
        PIP_INDEX_URL="$PYPI_INDEX_URL" pip install --root-user-action=ignore --no-cache-dir uv==0.11.17; \
    else \
        pip install --root-user-action=ignore --no-cache-dir uv==0.11.17; \
    fi

COPY pyproject.toml uv.lock README.md LICENSE hatch_build.py ./

RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$PYPI_INDEX_URL" ]; then \
        UV_DEFAULT_INDEX="$PYPI_INDEX_URL" uv sync --frozen --no-dev --no-install-project; \
    else \
        uv sync --locked --no-dev --no-install-project; \
    fi

COPY src ./src

RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$PYPI_INDEX_URL" ]; then \
        UV_DEFAULT_INDEX="$PYPI_INDEX_URL" uv sync --frozen --no-dev; \
    else \
        uv sync --locked --no-dev; \
    fi

RUN useradd --create-home --uid 10001 apive \
    && mkdir -p /data \
    && chown -R apive:apive /data

USER apive

EXPOSE 8765

# The container listens on its network interface. Compose restricts host access to loopback.
CMD ["uvicorn", "apive.main:create_container_app", "--factory", "--host", "0.0.0.0", "--port", "8765"]
