# Verifier image (separate mode). Runs the delivered release tool from /app against its own
# RELEASE_ROOT directories, with faketime for building at another date. Installs nothing at
# verify time. fixtures/previous is the production release (api 1.4.0, web 2.0.0, migrate 1.0.0).
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends faketime && rm -rf /var/lib/apt/lists/*
# Canonical CTRF toolchain
RUN pip install --no-cache-dir pytest==9.1.1 pytest-json-ctrf==0.5.2
# Unprivileged user that runs the delivered code (release tool, services, migrations)
RUN useradd --system --no-create-home --shell /usr/sbin/nologin release

COPY . /tests/
RUN mkdir -p /app /logs/verifier
