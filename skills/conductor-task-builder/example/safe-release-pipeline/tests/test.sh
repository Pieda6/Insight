#!/usr/bin/env bash
# Verifier entrypoint. Runs the pytest suite with CTRF output and writes the binary reward.
# Do NOT install/fetch anything here; everything is baked into tests/Dockerfile.
set -uo pipefail
mkdir -p /logs/verifier
cd /tests
python3 -m pytest test_outputs.py --ctrf /logs/verifier/ctrf.json -rA
rc=$?
# binary reward: exactly 0 or 1
[ $rc -eq 0 ] && echo -n 1 > /logs/verifier/reward.txt || echo -n 0 > /logs/verifier/reward.txt
exit 0
