# insiderdesk in a container: the five bots plus the terminal on port 8765.
#
#   cd insiderdesk
#   docker build -f deploy/Dockerfile -t insiderdesk .
#   docker run --rm --env-file .env -v insiderdesk-data:/data -p 127.0.0.1:8765:8765 insiderdesk
#
# The terminal has no login. Publish the port on 127.0.0.1 (as above) or put your own
# authenticating proxy in front of it; do not expose it to the internet. A proxy that passes on
# the name it is reached by needs that name in INSIDERDESK_ALLOWED_HOSTS: the terminal refuses
# a Host header it does not know.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

RUN useradd --create-home --uid 10001 desk \
    && mkdir -p /data \
    && chown desk:desk /data \
    && chmod 700 /data
USER desk

# Settings come from the environment (--env-file .env); see .env.example for every variable.
ENV INSIDERDESK_DB=/data/insiderdesk.db \
    INSIDERDESK_HOST=0.0.0.0 \
    INSIDERDESK_PORT=8765
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["insiderdesk"]
CMD ["run"]
