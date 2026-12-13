FROM docker.io/library/python:3.13-slim-bookworm AS base

FROM base AS build
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir .

FROM base
ENV METROLIMA_DB=/data/catalog.sqlite3 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --gid 10001 metrolima \
    && useradd --uid 10001 --gid metrolima --create-home metrolima \
    && install -d -o metrolima -g metrolima /data
COPY --from=build /opt/venv /opt/venv
USER metrolima:metrolima
WORKDIR /home/metrolima
ENTRYPOINT ["/opt/venv/bin/metrolima-mcp"]
