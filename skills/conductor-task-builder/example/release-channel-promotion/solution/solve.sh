#!/usr/bin/env bash
# Reference solution: a relctl that publishes blobs before manifests with create-only and
# compare-and-swap writes, repairs damaged blobs, checks every promotion rule, keeps each channel's
# history in the channel document and finds out from the store whether a write that lost its
# answer took effect (an operation id in each history entry), and lists every page.
set -euo pipefail
cp /solution/files/relctl/relctl.py /app/relctl/relctl.py
chmod +x /app/relctl/relctl.py
find /app -name __pycache__ -type d -prune -exec rm -rf {} +
