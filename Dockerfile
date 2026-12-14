FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS workspace
WORKDIR /opt/tools
COPY requirements/package.json requirements/package-lock.json ./
RUN npm ci --ignore-scripts --include=optional --no-audit --no-fund \
    && node_modules/.bin/codex --version \
    && cd node_modules/dingtalk-workspace-cli/assets \
    && archive="dws-linux-$(dpkg --print-architecture).tar.gz" \
    && grep -F "  $archive" checksums.txt | sha256sum -c - \
    && mkdir -p /opt/dws \
    && tar -xzf "$archive" -C /opt/dws dws LICENSE NOTICE \
    && chmod 0755 /opt/dws/dws

FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS api
COPY --from=workspace /opt/dws/ /opt/dws/
ARG REVISION=local
LABEL org.opencontainers.image.revision=$REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY customer360/ customer360/
COPY requirements/api.txt requirements/api.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements/api.txt \
    && pip install --no-cache-dir --no-build-isolation --no-deps . && pip check \
    && useradd -m -u 10001 -s /usr/sbin/nologin customer360 \
    && install -d -m 0700 -o customer360 -g customer360 /var/lib/customer360-evidence /var/lib/customer360-dws
USER customer360
CMD ["customer360-api","serve","--host","0.0.0.0"]

FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS worker
COPY --from=workspace /opt/dws/ /opt/dws/
ARG REVISION=local
LABEL org.opencontainers.image.revision=$REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CODEX_HOME=/var/lib/customer360-agent/codex
WORKDIR /app
COPY pyproject.toml ./
COPY customer360/ customer360/
COPY requirements/worker.txt requirements/worker.txt
COPY --from=workspace /opt/tools/node_modules/@openai/ /opt/tools/node_modules/@openai/
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3 python3-venv tini unzip fonts-noto-core poppler-utils \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements/worker.txt \
    && /opt/venv/bin/pip install --no-cache-dir --no-build-isolation --no-deps '.[worker]' \
    && /opt/venv/bin/pip check \
    && ln -s /opt/tools/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex \
    && useradd -m -u 10001 -s /usr/sbin/nologin customer360 \
    && install -d -m 0700 -o customer360 -g customer360 /var/lib/customer360-agent /var/lib/customer360-agent/codex /var/lib/customer360-agent/runtime /var/lib/customer360-agent/state /var/lib/customer360-dws
ENV PATH="/opt/venv/bin:${PATH}" CUSTOMER360_CODEX_COMMAND=/usr/local/bin/codex
USER customer360
ENTRYPOINT ["/usr/bin/tini","--"]
CMD ["customer360-worker","stream"]
