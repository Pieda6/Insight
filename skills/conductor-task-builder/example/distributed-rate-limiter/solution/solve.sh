#!/usr/bin/env bash
# Reference solution: replace the in-process limiter with the Redis-backed one and
# return 503 when Redis cannot decide for an endpoint whose policy is "deny".
set -euo pipefail
cp /solution/limiter.py /app/gateway/limiter.py
cp /solution/app.py /app/gateway/app.py
find /app -name __pycache__ -type d -prune -exec rm -rf {} +
echo "limiter moved to Redis"
