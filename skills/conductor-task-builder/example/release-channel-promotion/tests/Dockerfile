# Verifier image (separate mode). Runs the delivered /app/relctl/relctl.py against its own copy of
# the registry store (fixtures/store), started per test with its own fault settings. Installs
# nothing at verify time.
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
ENV DEBIAN_FRONTEND=noninteractive

# Canonical CTRF toolchain
RUN pip install --no-cache-dir pytest==9.1.1 pytest-json-ctrf==0.5.2
# Unprivileged users that run the delivered tool (two, so concurrent commands act as two
# machines that share nothing but the store)
RUN useradd --system --no-create-home --shell /usr/sbin/nologin release && \
    useradd --system --no-create-home --shell /usr/sbin/nologin release2

COPY . /tests/
# only root reads the tests (the store's admin token is derived from them)
RUN chmod -R go-rwx /tests && mkdir -p /app /logs/verifier
