FROM python:3.12-slim

ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY server.py oauth.py spotify_user.py ./
RUN mkdir -p /data && chown 65534:65534 /data

LABEL org.opencontainers.image.title="sonos-s1-mcp" \
      org.opencontainers.image.description="Self-hosted MCP connector for Sonos S1 systems" \
      org.opencontainers.image.licenses="MIT"

USER 65534:65534
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/healthz')"
CMD ["python", "server.py"]
