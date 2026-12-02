# Verifier image (separate mode). Runs the delivered /app gateway against its own redis-server,
# with faketime to give instances wrong clocks. test.sh installs nothing at verify time.
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends redis-server faketime && rm -rf /var/lib/apt/lists/*
# Canonical CTRF toolchain, plus the Redis client the gateway imports (same pin as the agent image)
RUN pip install --no-cache-dir pytest==9.1.1 pytest-json-ctrf==0.5.2 redis==6.4.0
# Unprivileged user that runs the delivered gateway code
RUN useradd --system --no-create-home --shell /usr/sbin/nologin gateway

COPY . /tests/
RUN mkdir -p /app /logs/verifier
