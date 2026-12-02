# Agent image: the release tool (relctl) and a local copy of the registry's object store in /app
# (standard-library Python only). No solution or tests here.
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*

COPY app/ /app/
