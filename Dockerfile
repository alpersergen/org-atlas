# syntax=docker/dockerfile:1
# Org Atlas reference image: MCP + REST server, also usable for `org-atlas sync` jobs.
#
#   docker build -t org-atlas .
#   docker build --build-arg EXTRAS="postgres,oidc" -t org-atlas:slim .
#   docker run -p 8765:8765 -v org-atlas-data:/data org-atlas
#   docker run --rm -v org-atlas-data:/data org-atlas token create --handle you@corp.com --label laptop

ARG PYTHON_VERSION=3.12

FROM ghcr.io/astral-sh/uv:python${PYTHON_VERSION}-bookworm-slim AS build
# Comma-separated optional extras from pyproject.toml.
ARG EXTRAS="postgres,azure,oidc,openai,azure-monitor"
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN extra_flags=""; \
    for e in $(echo "$EXTRAS" | tr ',' ' '); do extra_flags="$extra_flags --extra $e"; done; \
    uv sync --frozen --no-editable $extra_flags

FROM python:${PYTHON_VERSION}-slim-bookworm
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    ORG_ATLAS_HOST=0.0.0.0 \
    ORG_ATLAS_PORT=8765 \
    ORG_ATLAS_SQLITE_PATH=/data/org_atlas.db
RUN useradd --system --uid 10001 --no-create-home orgatlas \
    && mkdir /data && chown orgatlas /data
COPY --from=build /opt/venv /opt/venv
USER 10001
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"ORG_ATLAS_PORT\"]}/health', timeout=4)"
ENTRYPOINT ["org-atlas"]
CMD ["serve"]
