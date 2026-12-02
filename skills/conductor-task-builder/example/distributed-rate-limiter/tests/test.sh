#!/usr/bin/env bash
# Verifier entrypoint. Runs the pytest suite with CTRF output and writes the binary reward.
# Do NOT install/fetch anything here; everything is baked into tests/Dockerfile.
# When this runs as root, the delivered gateway is started as the unprivileged user
# "gateway", which cannot write the tests or the verifier logs; the reward is decided here.
# /logs/verifier stays root-owned 755 rather than 700: on remote sandboxes the harness may
# collect it as a non-root user, and a 700 directory there loses the reward entirely.
set -uo pipefail
mkdir -p /logs/verifier
chmod -R a+rX /app 2>/dev/null || true
cd /tests
python3 -m pytest test_outputs.py --ctrf /logs/verifier/ctrf.json -rA
rc=$?
# binary reward: exactly 0 or 1
[ $rc -eq 0 ] && echo -n 1 > /logs/verifier/reward.txt || echo -n 0 > /logs/verifier/reward.txt
exit 0
