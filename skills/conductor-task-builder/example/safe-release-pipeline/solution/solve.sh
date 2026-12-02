#!/usr/bin/env bash
# Reference solution: a release tool that builds reproducible, immutable artifacts, deploys with
# checksum, compatibility and health gates and one atomic switch, and rolls back without down
# migrations; plus an expand-only 0003 migration (with a runner that handles trigger bodies) and
# an api 1.5.0 that keeps the old fullname column written.
set -euo pipefail
cp /solution/files/release/release.py /app/release/release.py
chmod +x /app/release/release.py
cp /solution/files/services/migrate/migrate/__main__.py /app/services/migrate/migrate/__main__.py
cp /solution/files/services/migrate/migrations/0003_display_name.sql /app/services/migrate/migrations/
cp /solution/files/services/migrate/migrations/0003_display_name.down.sql /app/services/migrate/migrations/
cp /solution/files/services/api/api/__main__.py /app/services/api/api/__main__.py
find /app -name __pycache__ -type d -prune -exec rm -rf {} +
