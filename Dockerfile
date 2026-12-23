FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PF_CACHE=/state/pf-cache \
    HF_HOME=/tmp/hf \
    HOME=/state

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY seeder /app/seeder

RUN pip install --no-cache-dir . && \
    mkdir -p /library /pirateface-seeds /state && \
    chown 1000:1000 /library /pirateface-seeds /state

USER 1000:1000

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import json,os,sys,time; d=json.load(open(os.environ.get('SEEDER_STATE_DIR','/state')+'/health.json')); sys.exit(0 if d.get('ok') and time.time()-d.get('updated_ts',0)<600 else 1)"]

ENTRYPOINT ["python", "-m", "seeder"]
