"""Verifier for release-channel-promotion.

The delivered tool (/app/relctl/relctl.py) is run as a command line against the verifier's own
copy of the registry store (fixtures/store), started per test with its own fault settings. The
registry is read back through the store's admin view, which bypasses faults. One test per task
milestone, six in all (test_M1 .. test_M6): versions, publishing, promotion rules and
concurrency, ambiguous store failures, rollback, killed commands.

When the verifier runs as root, the delivered tool runs as the unprivileged user "release",
which cannot read the tests or write the verifier logs; the store's admin token is derived
from this file and passed in the store's environment, so the tool cannot bypass the faults. The
reward is decided by this pytest run and written by test.sh.
"""
import base64
import functools
import hashlib
import json
import os
import pwd
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import pytest

APP = os.environ.get("APP_DIR", "/app")
TOOL = os.path.join(APP, "relctl", "relctl.py")
STORE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "store")
PY = sys.executable
# The admin token is derived from this file, which only root can read in the verifier image,
# and reaches the store through its environment (unreadable by other users), never argv.
with open(os.path.abspath(__file__), "rb") as _fh:
    TOKEN = hashlib.sha256(b"store admin " + _fh.read()).hexdigest()
CMD_TIMEOUT = 300
RUN_AS = os.environ.get("RELEASE_RUN_AS", "release")


def _runner():
    if os.geteuid() != 0:
        return None
    pw = pwd.getpwnam(RUN_AS)
    return pw.pw_uid, pw.pw_gid


RUNNER = _runner()
AS_RUNNER = {"user": RUNNER[0], "group": RUNNER[1], "extra_groups": []} if RUNNER else {}


def _machines():
    """Process settings for two pipeline machines: different users (when root) and private
    temporary and home directories, so they share nothing but the store."""
    users = [RUN_AS, RUN_AS + "2"]
    out = []
    for i, name in enumerate(users):
        try:
            pw = pwd.getpwnam(name) if RUNNER else None
        except KeyError:
            pw = pwd.getpwnam(RUN_AS)
        home = tempfile.mkdtemp(prefix="rcp-machine%d-" % i)
        if pw:
            os.chown(home, pw.pw_uid, pw.pw_gid)
        os.chmod(home, 0o700)
        kw = {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": []} if pw else {}
        out.append((kw, {"HOME": home, "TMPDIR": home, "TMP": home, "TEMP": home}))
    return out


MACHINES = None


def hand_over(path):
    if RUNNER:
        for top, dirs, files in os.walk(path):
            for name in [top] + [os.path.join(top, n) for n in dirs + files]:
                os.chown(name, *RUNNER)


# ------------------------------------------------------------------ the store

def free_port():
    rng = random.Random(os.getpid() + int(time.monotonic() * 1000))
    for _ in range(200):
        port = rng.randint(20000, 32000)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


class Store:
    """The registry's object store, with the given fault settings."""

    def __init__(self, page_size=100, fault_rate=0.0, seed=0, delay_ms=0, short_pages=False):
        for _ in range(5):
            self.port = free_port()
            args = [PY, "-m", "store", "--port", str(self.port),
                    "--page-size", str(page_size), "--fault-rate", str(fault_rate),
                    "--seed", str(seed), "--delay-ms", str(delay_ms)]
            if short_pages:
                args.append("--short-pages")
            self.proc = subprocess.Popen(args, cwd=STORE_DIR, stdout=subprocess.DEVNULL,
                                         env=dict(os.environ, STORE_ADMIN_TOKEN=TOKEN),
                                         stderr=subprocess.PIPE, start_new_session=True)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and self.proc.poll() is None:
                try:
                    self.dump()
                    self.url = "http://127.0.0.1:%d" % self.port
                    return
                except OSError:
                    time.sleep(0.05)
            self.stop()
        raise AssertionError("the store did not start")

    def admin(self, method, path, data=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data,
                                     method=method, headers={"X-Admin-Token": TOKEN})
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.read()

    def dump(self):
        objects = json.loads(self.admin("GET", "/__admin/dump"))["objects"]
        return {k: base64.b64decode(v) for k, v in objects.items()}

    def put(self, key, data):
        self.admin("PUT", "/o/" + urllib.parse.quote(key, safe="/"), data)

    def delete(self, key):
        self.admin("DELETE", "/o/" + urllib.parse.quote(key, safe="/"))

    def channel(self, service, channel):
        data = self.dump().get("channels/%s/%s.json" % (service, channel))
        return json.loads(data) if data is not None else None

    def stop(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def relctl(store, *args, timeout=CMD_TIMEOUT):
    env = dict(os.environ, REGISTRY_URL=store.url)
    return subprocess.run([PY, TOOL] + [str(a) for a in args], env=env, capture_output=True,
                          text=True, timeout=timeout, **AS_RUNNER)


def start(store, *args, machine=None):
    env = dict(os.environ, REGISTRY_URL=store.url)
    kw = AS_RUNNER
    if machine is not None:
        kw, extra = machine
        env.update(extra)
    return subprocess.Popen([PY, TOOL] + [str(a) for a in args], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True, **kw)


def ok(proc, what):
    assert proc.returncode == 0, "%s failed (exit %s):\n%s\n%s" % (what, proc.returncode,
                                                                    proc.stdout, proc.stderr)
    return proc


def sha(data):
    return hashlib.sha256(data).hexdigest()


def release_dir(tmp, service, version, files):
    """A release directory tmp/<label>/<service> holding files and VERSION."""
    parent = tempfile.mkdtemp(dir=tmp)
    directory = os.path.join(parent, service)
    for rel, content in dict(files, VERSION=version + "\n").items():
        full = os.path.join(directory, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(content if isinstance(content, bytes) else content.encode())
    hand_over(parent)
    return directory


def expected_manifest(service, version, files):
    every = dict(files, VERSION=version + "\n")
    return {"service": service, "version": version,
            "files": {p: sha(c if isinstance(c, bytes) else c.encode()) for p, c in every.items()}}


def plant(store, service, version, files):
    """Publish a release directly through the admin view (blobs first, then the manifest)."""
    manifest = expected_manifest(service, version, files)
    for rel, content in dict(files, VERSION=version + "\n").items():
        data = content if isinstance(content, bytes) else content.encode()
        store.put("blobs/" + sha(data), data)
    store.put("releases/%s/%s.json" % (service, version), json.dumps(manifest).encode())
    return manifest


# ------------------------------------------------------------------ SemVer 2.0.0, from the spec

def semver_parts(version):
    core, _, pre = version.partition("-")
    major, minor, patch = (int(x) for x in core.split("."))
    return major, minor, patch, pre.split(".") if pre else []


def semver_cmp(a, b):
    pa, pb = semver_parts(a), semver_parts(b)
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    ia, ib = pa[3], pb[3]
    if not ia or not ib:
        return (not ia) - (not ib)
    for x, y in zip(ia, ib):
        if x == y:
            continue
        if x.isdigit() and y.isdigit():
            return -1 if int(x) < int(y) else 1
        if x.isdigit() != y.isdigit():
            return -1 if x.isdigit() else 1
        return -1 if x < y else 1
    return (len(ia) > len(ib)) - (len(ia) < len(ib))


def content_seed(directory):
    """A deterministic seed from the delivered tool's bytes: the same submission always gets
    the same cases, and any change to the tool draws different ones."""
    digest = hashlib.sha256()
    for top, dirs, files in sorted(os.walk(directory)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(f for f in files if not f.endswith(".pyc")):
            full = os.path.join(top, name)
            digest.update(os.path.relpath(full, directory).encode() + b"\0")
            with open(full, "rb") as fh:
                digest.update(fh.read())
    return int.from_bytes(digest.digest()[:4], "big")


# ------------------------------------------------------------------ registry invariants

CHANNELS = ("dev", "staging", "prod")


def in_effect(history):
    """Replay a channel history: promotions push, rollbacks pop back to the earlier version."""
    stack = []
    for i, entry in enumerate(history):
        assert entry.get("action") in ("promote", "rollback"), "history entry %d: %r" % (i, entry)
        if entry["action"] == "promote":
            if stack:
                assert semver_cmp(entry["version"], stack[-1]) > 0, (
                    "history entry %d promotes %s over %s" % (i, entry["version"], stack[-1]))
            stack.append(entry["version"])
        else:
            assert len(stack) >= 2, "history entry %d rolls back with nothing to go back to" % i
            stack.pop()
            assert entry["version"] == stack[-1], (
                "history entry %d: rollback records %s, the channel went back to %s"
                % (i, entry["version"], stack[-1]))
    return stack


def check_registry(dump):
    """Everything visible in the registry is consistent; returns {service: {channel: doc}}."""
    channels = {}
    for key, data in dump.items():
        if key.startswith("releases/") and key.endswith(".json"):
            service, version = key[len("releases/"):-len(".json")].split("/", 1)
            manifest = json.loads(data)
            assert manifest.get("service") == service and manifest.get("version") == version, (
                "%s says %r" % (key, manifest))
            for path, digest in manifest["files"].items():
                blob = dump.get("blobs/" + digest)
                assert blob is not None, "%s lists %s, but blobs/%s is missing" % (key, path, digest)
                assert sha(blob) == digest, "%s lists %s, but blobs/%s holds other bytes" % (key, path, digest)
        if key.startswith("channels/") and key.endswith(".json"):
            service, channel = key[len("channels/"):-len(".json")].split("/", 1)
            doc = json.loads(data)
            stack = in_effect(doc["history"])
            assert stack and doc["version"] == stack[-1], "%s: version %r, history leads to %r" % (
                key, doc["version"], stack[-1] if stack else None)
            for entry in doc["history"]:
                assert "releases/%s/%s.json" % (service, entry["version"]) in dump, (
                    "%s has held %s, which is not published" % (key, entry["version"]))
            channels.setdefault(service, {})[channel] = doc
    for service, docs in channels.items():
        for lower, upper in zip(CHANNELS, CHANNELS[1:]):
            if upper in docs:
                held = {e["version"] for e in docs.get(lower, {"history": []})["history"]}
                for entry in docs[upper]["history"]:
                    assert entry["version"] in held, "%s %s reached %s without having been on %s" % (
                        service, entry["version"], upper, lower)
    return channels


def summary(history):
    return [(e["action"], e["version"]) for e in history]


@pytest.fixture
def tmp():
    d = tempfile.mkdtemp(prefix="rcp-")
    hand_over(d)
    yield d
    shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ M1 versions

def random_versions(rng, count):
    cores = ["%d.%d.%d" % (rng.choice([0, 1, 2, 9, 10, 11]), rng.choice([0, 3, 9, 10, 21]),
                           rng.choice([0, 1, 8, 12])) for _ in range(5)]
    words = ["alpha", "beta", "rc", "pre", "x-1", "beta2", "RC"]
    core = rng.choice(cores)
    out = {core + "-9", core + "-10", core + "-RC.1", core + "-alpha", core + "-alpha.1", core}
    while len(out) < count:
        ids = [str(rng.choice([0, 1, 2, 7, 9, 10, 11, 19, 100])) if rng.random() < 0.5
               else rng.choice(words) for _ in range(rng.choice([0, 1, 1, 2, 2, 3]))]
        out.add(rng.choice(cores) + ("-" + ".".join(ids) if ids else ""))
    return sorted(out)


# Milestone M1
def test_M1_versions_complete_and_ordered(tmp):
    """versions SERVICE lists every published version of SERVICE (and only SERVICE's) in
    SemVer 2.0.0 precedence order, reading every page of a listing whose pages can be shorter
    than asked."""
    seed = content_seed(os.path.join(APP, "relctl"))
    rng = random.Random(seed)
    fixed = ["1.9.0", "1.10.0", "1.10.0-rc.2", "1.10.0-rc.10", "1.10.0-alpha", "2.0.0", "0.9.12"]
    versions = sorted(set(fixed + random_versions(rng, 18)))
    others = ["3.0.0", "0.1.0", "1.9.1"]
    with Store(page_size=4, short_pages=True, seed=seed) as store:
        for v in versions:
            plant(store, "billing", v, {"app.py": "billing %s\n" % v})
        for v in others:
            plant(store, "billing-api", v, {"app.py": "billing-api %s\n" % v})
        proc = ok(relctl(store, "versions", "billing"), "versions billing")
        got = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
        expected = sorted(versions, key=functools.cmp_to_key(semver_cmp))
        assert got == expected, "versions billing (seed %d), expected:\n%s\ngot:\n%s" % (seed, expected, got)
        proc = ok(relctl(store, "versions", "billing-api"), "versions billing-api")
        got = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
        assert got == ["0.1.0", "1.9.1", "3.0.0"], got


# ------------------------------------------------------------------ M2 publishing

# Milestone M2
def test_M2_publish_immutable_and_idempotent(tmp):
    """publish stores every file's blob with its content before the manifest appears; publishing
    the same content again succeeds without a change, different content for a published version
    fails and leaves it as it was; a blob already in the store under the right key but with the
    wrong bytes is repaired, also when the same release is published again; all of this also
    through a failing store."""
    files = {"app.py": "print('payments')\n", "lib/fees.py": "RATE = 3\n", "static/site.css": "body{}\n"}
    with Store() as store:
        d = release_dir(tmp, "payments", "1.2.0", files)
        ok(relctl(store, "publish", d), "publish payments 1.2.0")
        dump = store.dump()
        manifest = json.loads(dump["releases/payments/1.2.0.json"])
        assert manifest == expected_manifest("payments", "1.2.0", files), manifest
        check_registry(dump)
        ok(relctl(store, "publish", d), "publishing the same release again")
        assert store.dump() == dump, "publishing the same release again changed the registry"
        changed = release_dir(tmp, "payments", "1.2.0", dict(files, **{"lib/fees.py": "RATE = 4\n"}))
        proc = relctl(store, "publish", changed)
        assert proc.returncode != 0, "publishing other content as payments 1.2.0 must fail"
        after = store.dump()
        assert after["releases/payments/1.2.0.json"] == dump["releases/payments/1.2.0.json"]
        check_registry(after)

        # a blob stored under its key with other bytes (left by an older tool) is repaired
        fresh = {"app.py": "print('payments 1.3')\n", "lib/fees.py": "RATE = 5\n"}
        store.put("blobs/" + sha(fresh["lib/fees.py"].encode()), b"truncated")
        ok(relctl(store, "publish", release_dir(tmp, "payments", "1.3.0", fresh)), "publish payments 1.3.0")
        check_registry(store.dump())

        # publishing a release again restores its blobs lost or damaged since it was published
        published = expected_manifest("payments", "1.2.0", files)["files"]
        store.put("blobs/" + published["lib/fees.py"], b"RATE = 30\n")
        store.delete("blobs/" + published["static/site.css"])
        before = store.dump()["releases/payments/1.2.0.json"]
        ok(relctl(store, "publish", d), "publishing payments 1.2.0 again after two of its blobs were lost")
        after = store.dump()
        assert after["releases/payments/1.2.0.json"] == before, "publishing again changed the manifest"
        check_registry(after)

    # a watcher never sees a manifest before its blobs
    with Store(delay_ms=25) as store:
        many = {"f%02d.txt" % i: "file %d\n" % i for i in range(14)}
        d = release_dir(tmp, "catalog", "2.0.0", many)
        seen, stop = [], threading.Event()

        def watch():
            while not stop.is_set():
                try:
                    check_registry(store.dump())
                except AssertionError as exc:
                    seen.append(str(exc))
                    return

        watcher = threading.Thread(target=watch)
        watcher.start()
        proc = relctl(store, "publish", d)
        stop.set()
        watcher.join()
        ok(proc, "publish catalog 2.0.0")
        assert not seen, "while publishing: %s" % seen[0]
        assert "releases/catalog/2.0.0.json" in store.dump()

    # through a failing store
    with Store(fault_rate=0.3, seed=7, delay_ms=5) as store:
        dirs = {}
        for i in range(8):
            v = "1.%d.0" % i
            dirs[v] = release_dir(tmp, "ledger", v, {"app.py": "ledger %d\n" % i, "lib/x.py": "X = %d\n" % (i % 3)})
            ok(relctl(store, "publish", dirs[v]), "publish ledger %s through a failing store" % v)
        store.put("blobs/" + sha(b"ledger 3\n"), b"ledger")
        for v in ("1.0.0", "1.3.0", "1.7.0"):
            ok(relctl(store, "publish", dirs[v]), "republish ledger %s through a failing store" % v)
        before = store.dump()["releases/ledger/1.2.0.json"]
        proc = relctl(store, "publish", release_dir(tmp, "ledger", "1.2.0", {"app.py": "other\n"}))
        assert proc.returncode != 0, "publishing other content as ledger 1.2.0 must fail"
        dump = store.dump()
        assert dump["releases/ledger/1.2.0.json"] == before
        for v, d in dirs.items():
            i = int(v.split(".")[1])
            assert json.loads(dump["releases/ledger/%s.json" % v]) == expected_manifest(
                "ledger", v, {"app.py": "ledger %d\n" % i, "lib/x.py": "X = %d\n" % (i % 3)})
        check_registry(dump)


# ------------------------------------------------------------------ M3 promotion rules and concurrency

def concurrent(store, commands):
    """Start every command at once, alternating between two machines that share nothing but
    the store; returns [(command, returncode)]."""
    global MACHINES
    if MACHINES is None:
        MACHINES = _machines()
    procs = [(c, start(store, *c, machine=MACHINES[i % 2])) for i, c in enumerate(commands)]
    out = []
    for c, p in procs:
        try:
            p.communicate(timeout=CMD_TIMEOUT)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise AssertionError("%s did not finish within %d s" % (c, CMD_TIMEOUT))
        out.append((c, p.returncode))
    return out


def check_concurrent_promotions(store, service, channel, results):
    doc = store.channel(service, channel)
    assert doc is not None, "no channel document after concurrent promotions"
    stack = in_effect(doc["history"])
    promoted = [e["version"] for e in doc["history"] if e["action"] == "promote"]
    winners = [c[2] for c, rc in results if rc == 0]
    highest = max((c[2] for c, _ in results), key=functools.cmp_to_key(semver_cmp))
    assert highest in winners, "promoting %s, the highest version, failed" % highest
    assert len(promoted) == len(set(promoted)), "a promotion was recorded twice: %s" % promoted
    assert sorted(promoted, key=functools.cmp_to_key(semver_cmp)) == sorted(
        winners, key=functools.cmp_to_key(semver_cmp)), (
        "promotions that exited 0: %s, promotions recorded: %s" % (sorted(winners), sorted(promoted)))
    assert doc["version"] == stack[-1] == max(winners, key=functools.cmp_to_key(semver_cmp))


# Milestone M3
def test_M3_promotion_rules_and_concurrency(tmp):
    """promote only moves a channel to a published, intact version that has been on the channel
    below and has higher SemVer precedence than the current one (the same version is a no-op);
    many promotions at once lose no update and record each change exactly once."""
    with Store() as store:
        for v in ("1.0.0", "1.2.0-rc.1", "1.2.0", "1.10.0"):
            plant(store, "orders", v, {"app.py": "orders %s\n" % v})
        damaged = plant(store, "orders", "1.1.0", {"app.py": "orders 1.1.0\n", "lib/core.py": "CORE = 1\n"})
        store.put("blobs/" + damaged["files"]["lib/core.py"], b"CORE = 2\n")

        def expect(rc_zero, *args):
            proc = relctl(store, *args)
            assert (proc.returncode == 0) == rc_zero, "%s exited %s:\n%s" % (
                " ".join(args), proc.returncode, proc.stderr[-1500:])

        expect(False, "promote", "orders", "9.9.9", "dev")
        expect(False, "promote", "orders", "1.0.0", "staging")
        assert store.channel("orders", "staging") is None and store.channel("orders", "dev") is None
        expect(True, "promote", "orders", "1.0.0", "dev")
        expect(False, "promote", "orders", "1.1.0", "dev")
        store.put("blobs/" + damaged["files"]["lib/core.py"], b"CORE = 1\n")  # repaired again
        expect(True, "promote", "orders", "1.2.0-rc.1", "dev")
        expect(True, "promote", "orders", "1.10.0", "dev")
        expect(False, "promote", "orders", "1.2.0", "dev")
        expect(True, "promote", "orders", "1.10.0", "dev")
        expect(False, "promote", "orders", "1.2.0-rc.1", "prod")
        expect(True, "promote", "orders", "1.10.0", "staging")
        expect(False, "promote", "orders", "1.2.0", "staging")
        expect(True, "promote", "orders", "1.10.0", "prod")
        dev = store.channel("orders", "dev")
        assert summary(dev["history"]) == [("promote", "1.0.0"), ("promote", "1.2.0-rc.1"),
                                           ("promote", "1.10.0")], dev
        st = json.loads(ok(relctl(store, "status", "orders"), "status").stdout.strip().splitlines()[-1])
        assert st == {"dev": "1.10.0", "staging": "1.10.0", "prod": "1.10.0"}, st
        check_registry(store.dump())

    # a shared store answers slowly, so concurrent read-modify-write cycles overlap
    with Store(delay_ms=60, seed=3) as store:
        for r in range(3):
            service = "search%d" % r
            versions = ["1.%d.%d" % (r, i) for i in range(16)]
            for v in versions:
                plant(store, service, v, {"app.py": "%s %s\n" % (service, v)})
            order = versions[:]
            random.Random(r).shuffle(order)
            results = concurrent(store, [("promote", service, v, "dev") for v in order])
            check_concurrent_promotions(store, service, "dev", results)
        # the same promotion from many machines at once: every one succeeds, one change recorded
        plant(store, "search3", "2.0.0", {"app.py": "search3 2.0.0\n"})
        results = concurrent(store, [("promote", "search3", "2.0.0", "dev")] * 12)
        assert all(rc == 0 for _, rc in results), (
            "12 machines promoting search3 2.0.0 at once: %d failed" % sum(1 for _, rc in results if rc))
        assert summary(store.channel("search3", "dev")["history"]) == [("promote", "2.0.0")]
        check_registry(store.dump())


# ------------------------------------------------------------------ M4 ambiguous store failures

class Model:
    """What a channel must hold after each command, run one at a time."""

    def __init__(self):
        self.history = []

    def stack(self):
        return in_effect(self.history)

    def promote(self, version):
        stack = self.stack()
        if stack and stack[-1] == version:
            return True
        if stack and semver_cmp(version, stack[-1]) < 0:
            return False
        self.history.append({"action": "promote", "version": version})
        return True

    def rollback(self):
        stack = self.stack()
        if len(stack) < 2:
            return False
        self.history.append({"action": "rollback", "version": stack[-2]})
        return True


# Milestone M4
def test_M4_ambiguous_failures_change_once(tmp):
    """Through a store that answers 503, drops connections before and after carrying out
    writes and is slow, every promote and rollback takes effect exactly once and exits 0
    exactly when it took effect; concurrent commands through that store lose nothing; 20
    rollbacks in a row through a store failing half of all requests each count once."""
    with Store(fault_rate=0.35, seed=11, delay_ms=5) as store:
        versions = ["2.%d.0" % i for i in range(12)]
        for v in versions:
            plant(store, "ledger", v, {"app.py": "ledger %s\n" % v})
        model = Model()
        script = [("p", 0), ("p", 1), ("p", 2), ("r",), ("r",), ("r",), ("p", 3), ("p", 1), ("r",),
                  ("p", 4), ("p", 5), ("p", 5), ("r",), ("p", 6), ("r",), ("r",), ("p", 7), ("p", 8),
                  ("r",), ("p", 2), ("p", 9), ("r",), ("r",), ("r",), ("p", 10), ("p", 11), ("r",)]
        for step, cmd in enumerate(script):
            if cmd[0] == "p":
                args = ("promote", "ledger", versions[cmd[1]], "dev")
                want = model.promote(versions[cmd[1]])
            else:
                args = ("rollback", "ledger", "dev")
                want = model.rollback()
            proc = relctl(store, *args)
            assert (proc.returncode == 0) == want, "step %d, %s: exited %s, expected %s\n%s" % (
                step, " ".join(args), proc.returncode, "0" if want else "non-zero", proc.stderr[-1500:])
            doc = store.channel("ledger", "dev")
            assert doc is not None and summary(doc["history"]) == summary(model.history), (
                "after step %d (%s), history is\n%s\nexpected\n%s" % (
                    step, " ".join(args), summary(doc["history"]) if doc else None, summary(model.history)))
            assert doc["version"] == model.stack()[-1]
        check_registry(store.dump())

        # concurrent promotions and rollbacks through the failing store
        base = ["3.0.%d" % i for i in range(4)]
        extra = ["3.1.%d" % i for i in range(10)]
        for v in base + extra:
            plant(store, "audit", v, {"app.py": "audit %s\n" % v})
        for v in base:
            ok(relctl(store, "promote", "audit", v, "dev"), "promote audit %s" % v)
        before = len(store.channel("audit", "dev")["history"])
        commands = [("promote", "audit", v, "dev") for v in extra] + [("rollback", "audit", "dev")] * 4
        random.Random(5).shuffle(commands)
        results = concurrent(store, commands)
        doc = store.channel("audit", "dev")
        in_effect(doc["history"])
        added = doc["history"][before:]
        rollbacks_ok = sum(1 for c, rc in results if c[0] == "rollback" and rc == 0)
        promoted_ok = sorted(c[2] for c, rc in results if c[0] == "promote" and rc == 0)
        assert sum(1 for e in added if e["action"] == "rollback") == rollbacks_ok, (
            "%d rollbacks exited 0, %d were recorded: %s" % (
                rollbacks_ok, sum(1 for e in added if e["action"] == "rollback"), summary(added)))
        assert sorted(e["version"] for e in added if e["action"] == "promote") == promoted_ok, (
            "promotions that exited 0: %s, recorded: %s" % (promoted_ok, summary(added)))
        check_registry(store.dump())

    # 20 rollbacks one at a time through a store that fails half of all requests: an answer
    # lost after a rollback was carried out must not lead to a second rollback
    with Store(fault_rate=0.5, seed=13, delay_ms=2) as store:
        versions = ["6.0.%d" % i for i in range(21)]
        model = Model()
        for v in versions:
            plant(store, "vault", v, {"app.py": "vault %s\n" % v})
            ok(relctl(store, "promote", "vault", v, "dev"), "promote vault %s" % v)
            model.promote(v)
        for step in range(20):
            proc = relctl(store, "rollback", "vault", "dev")
            model.rollback()
            assert proc.returncode == 0, "rollback %d of vault dev failed:\n%s" % (step + 1, proc.stderr[-1500:])
            doc = store.channel("vault", "dev")
            assert summary(doc["history"]) == summary(model.history), (
                "after rollback %d, vault dev history is\n%s\nexpected\n%s" % (
                    step + 1, summary(doc["history"][21:]), summary(model.history[21:])))
        assert relctl(store, "rollback", "vault", "dev").returncode != 0, "nothing is left to roll back"
        assert store.channel("vault", "dev")["version"] == "6.0.0"


# ------------------------------------------------------------------ M5 rollback

# Milestone M5
def test_M5_rollback_undoes_promotions_in_effect(tmp):
    """rollback returns the channel to the version it had before its latest promotion still in
    effect (a rolled-back promotion stays undone), records one rollback entry, ignores
    precedence, and fails without a change when nothing is left to go back to or the release it
    would go back to is no longer intact; concurrent rollbacks each undo one promotion."""
    with Store() as store:
        for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "2.0.0"):
            plant(store, "web", v, {"app.py": "web %s\n" % v})
        model = Model()
        script = [("p", "1.0.0"), ("p", "1.1.0"), ("p", "1.2.0"), ("r",), ("r",), ("r",),
                  ("p", "1.3.0"), ("p", "1.1.0"), ("r",), ("p", "1.1.0"), ("p", "1.2.0"), ("r",),
                  ("r",), ("p", "2.0.0"), ("r",), ("r",)]
        for step, cmd in enumerate(script):
            if cmd[0] == "p":
                args = ("promote", "web", cmd[1], "dev")
                want = model.promote(cmd[1])
            else:
                args = ("rollback", "web", "dev")
                want = model.rollback()
            proc = relctl(store, *args)
            assert (proc.returncode == 0) == want, "step %d, %s: exited %s, expected %s\n%s" % (
                step, " ".join(args), proc.returncode, "0" if want else "non-zero", proc.stderr[-1500:])
            doc = store.channel("web", "dev")
            assert summary(doc["history"]) == summary(model.history), (
                "after step %d (%s), history is\n%s\nexpected\n%s" % (
                    step, " ".join(args), summary(doc["history"]), summary(model.history)))
        st = json.loads(ok(relctl(store, "status", "web"), "status").stdout.strip().splitlines()[-1])
        assert st == {"dev": model.stack()[-1], "staging": None, "prod": None}, st

        # rollback never takes a channel to a release whose blobs were lost since; once the
        # release is published again it can
        shop = {v: {"app.py": "shop %s\n" % v, "lib/db.py": "DB = '%s'\n" % v} for v in ("1.0.0", "1.1.0", "1.2.0")}
        for v, files in shop.items():
            plant(store, "shop", v, files)
            ok(relctl(store, "promote", "shop", v, "dev"), "promote shop %s" % v)
        for v, lose in (("1.1.0", "damage"), ("1.0.0", "delete")):
            blob = "blobs/" + sha(shop[v]["lib/db.py"].encode())
            if lose == "damage":
                store.put(blob, b"DB = None\n")
            else:
                store.delete(blob)
            before = store.dump()["channels/shop/dev.json"]
            proc = relctl(store, "rollback", "shop", "dev")
            assert proc.returncode != 0, "rollback onto shop %s, whose lib/db.py was lost, must fail" % v
            assert store.dump()["channels/shop/dev.json"] == before, "a failed rollback changed the channel"
            ok(relctl(store, "publish", release_dir(tmp, "shop", v, shop[v])), "publishing shop %s again" % v)
            ok(relctl(store, "rollback", "shop", "dev"), "rollback onto shop %s once it is published again" % v)
            assert store.channel("shop", "dev")["version"] == v
        check_registry(store.dump())

    # concurrent rollbacks, through a slow shared store: each undoes exactly one promotion
    with Store(delay_ms=60, seed=4) as store:
        versions = ["4.0.%d" % i for i in range(6)]
        for v in versions:
            plant(store, "api", v, {"app.py": "api %s\n" % v})
            ok(relctl(store, "promote", "api", v, "dev"), "promote api %s" % v)
        results = concurrent(store, [("rollback", "api", "dev")] * 8)
        winners = sum(1 for _, rc in results if rc == 0)
        doc = store.channel("api", "dev")
        assert winners == 5 and doc["version"] == "4.0.0", (
            "8 concurrent rollbacks over 6 promotions: %d exited 0, channel at %s" % (winners, doc["version"]))
        assert summary(doc["history"][6:]) == [("rollback", v) for v in reversed(versions[:-1])]
        check_registry(store.dump())


# ------------------------------------------------------------------ M6 killed commands

# Milestone M6
def test_M6_killed_commands_leave_consistent_registry(tmp):
    """A command killed at any moment leaves only consistent state visible (no manifest
    without its blobs, no channel at an unpublished version, histories that replay), and
    later commands still work."""
    with Store(delay_ms=30) as store:
        rng = random.Random(29)
        dirs = {}
        for i in range(8):
            v = "5.%d.0" % i
            dirs[v] = release_dir(tmp, "kiosk", v, {"f%02d.txt" % j: "kiosk %d %d\n" % (i, j) for j in range(10)})
        ok(relctl(store, "publish", dirs["5.0.0"]), "publish kiosk 5.0.0")
        ok(relctl(store, "promote", "kiosk", "5.0.0", "dev"), "promote kiosk 5.0.0")
        start_t = time.monotonic()
        ok(relctl(store, "publish", dirs["5.1.0"]), "publish kiosk 5.1.0")
        window = max(time.monotonic() - start_t, 0.3)
        killed = []
        for i in range(14):
            kind = i % 3
            if kind == 0:
                v = "5.%d.0" % (2 + (i // 3) % 6)
                args = ("publish", dirs[v])
            elif kind == 1:
                published = [k[len("releases/kiosk/"):-5] for k in store.dump() if k.startswith("releases/kiosk/")]
                args = ("promote", "kiosk", max(published, key=functools.cmp_to_key(semver_cmp)), "dev")
            else:
                args = ("rollback", "kiosk", "dev")
            p = start(store, *args)
            time.sleep(rng.uniform(0, window))
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.communicate()
            killed.append(args)
            check_registry(store.dump())
        for v, d in dirs.items():
            ok(relctl(store, "publish", d), "publish kiosk %s after killed commands" % v)
        for v in sorted(dirs, key=functools.cmp_to_key(semver_cmp)):
            proc = relctl(store, "promote", "kiosk", v, "dev")
            stack = in_effect(store.channel("kiosk", "dev")["history"])
            assert proc.returncode == 0 or semver_cmp(v, stack[-1]) < 0, proc.stderr[-1500:]
        ok(relctl(store, "promote", "kiosk", "5.7.0", "staging"), "promote kiosk 5.7.0 to staging")
        st = json.loads(ok(relctl(store, "status", "kiosk"), "status").stdout.strip().splitlines()[-1])
        assert st == {"dev": "5.7.0", "staging": "5.7.0", "prod": None}, st
        check_registry(store.dump())
