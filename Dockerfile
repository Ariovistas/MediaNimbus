# syntax=docker/dockerfile:1.7
# Local image: API + dashboard + worker in one process, FFmpeg from Debian.
# Stage 1 rebuilds the web bundle from source so the image never depends on a stale committed build.
FROM node:22-bookworm-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN mkdir -p /src/medianimbus && npm run build

FROM python:3.12-slim-bookworm AS app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 medianimbus
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY --from=web /src/medianimbus/static ./src/medianimbus/static
RUN pip install ".[aws]"
USER medianimbus
ENV MEDIANIMBUS_HOME=/data
VOLUME ["/data"]
EXPOSE 8040
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8040/healthz', timeout=3).status == 200 else 1)"
ENTRYPOINT ["tini", "--"]
# --host 0.0.0.0 inside the container only; compose publishes it on 127.0.0.1 of the host.
CMD ["sh", "-c", "medianimbus --home /data init >/dev/null 2>&1 || true; exec medianimbus --home /data serve --host 0.0.0.0 --port 8040"]
