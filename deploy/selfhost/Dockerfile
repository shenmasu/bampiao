FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BAMPIAO_CLOUD_DATA=/data \
    BAMPIAO_CLOUD_SRC=/app \
    BAMPIAO_VAULT_KEY=/data/state/vault.key \
    BAMPIAO_VAULT_USE_MK=1 \
    BAMPIAO_GATEWAY_URL=http://127.0.0.1:8790 \
    BAMPIAO_SELFHOST_MODE=1 \
    GW_ADMIN_HOST=0.0.0.0 \
    GW_ADMIN_PORT=8791

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir -r deploy/selfhost/requirements.txt \
    && useradd --create-home --uid 10001 bampiao \
    && mkdir -p /data \
    && chown -R bampiao:bampiao /app /data

USER bampiao
VOLUME ["/data"]
EXPOSE 8790 8791 8792

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "deploy/selfhost/run_stack.py"]
