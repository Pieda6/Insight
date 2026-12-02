# Agent image: the API gateway source in /app, Python with the Redis client, and redis-server
# plus redis-cli for running a local cluster (scripts/dev-cluster.sh). No solution or tests here.
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72

WORKDIR /app
ENV REDIS_CLUSTER_NODES=127.0.0.1:7000,127.0.0.1:7001,127.0.0.1:7002,127.0.0.1:7003,127.0.0.1:7004,127.0.0.1:7005
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates redis-server && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir redis==6.4.0

COPY app/ /app/
