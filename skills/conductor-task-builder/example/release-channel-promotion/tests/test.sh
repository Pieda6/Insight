#!/usr/bin/env bash
# Verifier entrypoint. Runs the pytest suite with CTRF output and writes the binary reward.
# Do NOT install/fetch anything here; everything is baked into tests/Dockerfile.
# When this runs as root, the delivered tool (relctl) is started by
# the tests as the unprivileged user "release", which cannot write /tests or /logs/verifier;
# the reward is decided here from pytest's exit status, after every process of that user is gone.
# /logs/verifier stays root-owned 755 rather than 700: on remote sandboxes the harness may
# collect it as a non-root user, and a 700 directory there loses the reward entirely.
set -uo pipefail
mkdir -p /logs/verifier
chown root:root /logs/verifier 2>/dev/null || true
chmod 755 /logs/verifier 2>/dev/null || true
chmod -R a+rX /app 2>/dev/null || true
# only root reads the tests: the store's admin token is derived from them
[ "$(id -u)" -eq 0 ] && chmod -R go-rwx /tests 2>/dev/null || true
cd /tests
python3 -m pytest test_outputs.py --ctrf /logs/verifier/ctrf.json -rA
rc=$?
# anything the delivered code left running (as "release" or "release2") is stopped before the reward is written
if [ "$(id -u)" -eq 0 ] && id release >/dev/null 2>&1; then
    python3 - <<'PY'
import os, pwd, signal
uids = set()
for name in ("release", "release2"):
    try:
        uids.add(pwd.getpwnam(name).pw_uid)
    except KeyError:
        pass
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        if os.stat("/proc/" + pid).st_uid in uids:
            os.kill(int(pid), signal.SIGKILL)
    except OSError:
        pass
PY
fi
# binary reward: exactly 0 or 1
[ $rc -eq 0 ] && echo -n 1 > /logs/verifier/reward.txt || echo -n 0 > /logs/verifier/reward.txt
exit 0
