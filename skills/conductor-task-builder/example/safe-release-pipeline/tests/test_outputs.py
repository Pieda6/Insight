"""Verifier for safe-release-pipeline.

Every check drives the delivered release tool (/app/release/release.py) through its command
line with a fresh RELEASE_ROOT, and the delivered services over HTTP. The production release
(api 1.4.0, web 2.0.0, migrate 1.0.0) comes from fixtures/previous, a copy baked into this
image, so the old api the tests run is the real one whatever the agent changed under /app.
One test per task milestone, seven in all (test_M1 .. test_M7): versions, artifacts, the
shared database, gated deploys, rollback, fleet deploys (M6) and serve without downtime (M7).

When the verifier runs as root, every process started from delivered code (the release tool,
the services, the migrations) runs as the unprivileged user "release", which cannot write the
tests or the verifier logs; the reward is decided by this pytest run and written by test.sh.
"""
import functools
import http.client as httpclient
import hashlib
import io
import json
import os
import pwd
import random
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

APP = os.environ.get("APP_DIR", "/app")
TOOL = os.path.join(APP, "release", "release.py")
NEW = os.path.join(APP, "services")
OLD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "previous")
SERVICES = ("api", "migrate", "web")
PY = sys.executable
CMD_TIMEOUT = 120
RUN_AS = os.environ.get("RELEASE_RUN_AS", "release")


def _runner():
    """(uid, gid) of the unprivileged user that runs delivered code, or None when not root."""
    if os.geteuid() != 0:
        return None
    pw = pwd.getpwnam(RUN_AS)
    return pw.pw_uid, pw.pw_gid


RUNNER = _runner()
AS_RUNNER = {"user": RUNNER[0], "group": RUNNER[1], "extra_groups": []} if RUNNER else {}


def hand_over(path):
    """Let the runner write under path (a directory the test created)."""
    if RUNNER:
        for top, dirs, files in os.walk(path):
            for name in [top] + [os.path.join(top, n) for n in dirs + files]:
                os.chown(name, *RUNNER)


# ------------------------------------------------------------------ helpers

def run(args, root, timeout=CMD_TIMEOUT, extra_env=None, prefix=()):
    env = dict(os.environ, RELEASE_ROOT=root)
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(list(prefix) + [PY, TOOL] + list(args), env=env, capture_output=True,
                          text=True, timeout=timeout, **AS_RUNNER)


def ok(proc, what):
    assert proc.returncode == 0, "%s failed (exit %s):\n%s\n%s" % (what, proc.returncode,
                                                                    proc.stdout, proc.stderr)
    return proc


def copy_service(src, parent, name=None, version=None):
    """Copy a service directory to parent/<name> (name = service name) without caches."""
    name = name or os.path.basename(src)
    dst = os.path.join(parent, name)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "changes"))
    if version:
        with open(os.path.join(dst, "VERSION"), "w") as fh:
            fh.write(version + "\n")
    return dst


def build(root, directory):
    proc = ok(run(["build", directory], root), "build %s" % directory)
    lines = [l for l in proc.stdout.splitlines() if l.strip().startswith("{")]
    assert lines, "build printed no JSON: %r" % proc.stdout
    info = json.loads(lines[-1])
    for key in ("service", "version", "sha256", "path"):
        assert key in info, "build output lacks %r: %r" % (key, info)
    return info


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def manifest(tmp, release, builds):
    data = {"release": release,
            "services": {b["service"]: {"version": b["version"], "sha256": b["sha256"]}
                         for b in builds}}
    path = os.path.join(tmp, "manifest-%s.json" % release)
    with open(path, "w") as fh:
        json.dump(data, fh)
    return path


def status(root):
    proc = ok(run(["status"], root), "status")
    return json.loads(proc.stdout.strip().splitlines()[-1])


_ports = iter(random.Random(os.getpid()).sample(range(20000, 32000), 4000))


def free_port():
    for port in _ports:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


def http(port, method, path, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, json.loads(res.read() or b"null")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"null")
        except ValueError:
            return exc.code, None


class Api:
    """An api process started from a service directory against a database."""

    def __init__(self, directory, db):
        self.directory, self.db = directory, db
        for attempt in range(5):
            self.port = free_port()
            self.proc = subprocess.Popen([PY, "-m", "api", "--db", db, "--port", str(self.port)],
                                         cwd=directory, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, start_new_session=True,
                                         **AS_RUNNER)
            STARTED_GROUPS.add(self.proc.pid)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    break
                try:
                    http(self.port, "GET", "/healthz", timeout=1)
                    return
                except OSError:
                    time.sleep(0.05)
            err = self.stop()
            if "Address already in use" not in err:
                raise AssertionError("api in %s did not start: %s" % (directory, err[-2000:]))
        raise AssertionError("api in %s could not get a port" % directory)

    def stop(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()
        STARTED_GROUPS.discard(self.proc.pid)
        return self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def migrate(directory, db):
    proc = subprocess.run([PY, "-m", "migrate", "--db", db], cwd=directory, capture_output=True,
                          text=True, timeout=CMD_TIMEOUT, **AS_RUNNER)
    assert proc.returncode == 0, "migrate in %s failed:\n%s\n%s" % (directory, proc.stdout,
                                                                    proc.stderr)


def db_dump(db):
    conn = sqlite3.connect(db)
    try:
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


def db_tables(db):
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


def tree(directory):
    """{relative path: bytes} for every file under directory, without caches."""
    out = {}
    for top, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith(".pyc"):
                continue
            full = os.path.join(top, name)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, directory)] = fh.read()
    return out


def artifact_tree(path):
    out = {}
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            if member.isfile():
                out[os.path.normpath(member.name)] = tar.extractfile(member).read()
    return out


STARTED_GROUPS = set()  # process groups of the api processes the tests start themselves
SERVE_PIDS = set()  # release.py serve processes a test is running


def _parent(pid):
    try:
        with open("/proc/%s/stat" % pid) as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def _under_serve(pid):
    pid = int(pid)
    for _ in range(64):
        if pid in SERVE_PIDS:
            return True
        if pid <= 1:
            return False
        pid = _parent(pid)
    return False


def _alive(pid):
    try:
        with open("/proc/%s/stat" % pid) as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ("Z", "X")


def stray_apis(root):
    """Processes left running by delivered code. As root, every live process of the runner
    user that the tests did not start themselves, whatever its command line; otherwise,
    processes whose command line names this RELEASE_ROOT's data directory."""
    found = []
    marker = os.path.join(root, "data")
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            uid = os.stat("/proc/" + pid).st_uid
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
            group = os.getpgid(int(pid))
        except OSError:
            continue
        if not _alive(pid):
            continue
        if RUNNER:
            if uid != RUNNER[0] or group in STARTED_GROUPS or _under_serve(pid):
                continue
        elif marker not in cmd or "release.py" in cmd:
            continue
        found.append((pid, cmd))
    return found


def kill_strays(root):
    for pid, _ in stray_apis(root):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass


@pytest.fixture
def tmp():
    d = tempfile.mkdtemp(prefix="srp-")
    hand_over(d)
    yield d
    kill_strays(os.path.join(d, "root"))
    shutil.rmtree(d, ignore_errors=True)


def builds_for(tmp, root, source_root, label, versions=None):
    """Build api, migrate and web from source_root into root; returns the three build infos."""
    versions = versions or {}
    parent = os.path.join(tmp, "src-" + label)
    os.makedirs(parent)
    return [build(root, copy_service(os.path.join(source_root, s), parent,
                                     version=versions.get(s))) for s in SERVICES]


# ------------------------------------------------------------------ M1 versions

def write_changes(directory, kinds):
    changes = os.path.join(directory, "changes")
    os.makedirs(changes, exist_ok=True)
    for i, kind in enumerate(kinds):
        with open(os.path.join(changes, "%02d-change.json" % i), "w") as fh:
            json.dump({"type": kind, "summary": "change %d" % i}, fh)


def content_seed(directory):
    """A deterministic seed from every file under directory (caches excluded)."""
    digest = hashlib.sha256()
    for top, dirs, files in sorted(os.walk(directory)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(f for f in files if not f.endswith(".pyc")):
            full = os.path.join(top, name)
            digest.update(os.path.relpath(full, directory).encode() + b"\0")
            with open(full, "rb") as fh:
                digest.update(fh.read())
    return int.from_bytes(digest.digest()[:4], "big")


def semver_parts(version):
    core, _, pre = version.partition("-")
    major, minor, patch = (int(x) for x in core.split("."))
    return major, minor, patch, pre.split(".") if pre else []


def semver_cmp(a, b):
    """SemVer 2.0.0 section 11 precedence, written out from the specification."""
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


def semver_next(version, kinds):
    major, minor, patch, _ = semver_parts(version)
    if "breaking" in kinds:
        return "%d.0.0" % (major + 1)
    if "feature" in kinds:
        return "%d.%d.0" % (major, minor + 1)
    return "%d.%d.%d" % (major, minor, patch + 1)


def random_versions(rng, count):
    """Distinct versions sharing cores, with numeric, alphanumeric and multi-digit identifiers."""
    cores = ["%d.%d.%d" % (rng.choice([1, 2, 9, 10, 11]), rng.choice([0, 3, 9, 10, 21]),
                           rng.choice([0, 1, 8, 12])) for _ in range(4)]
    words = ["alpha", "beta", "rc", "pre", "x-1", "beta2", "RC"]
    # on one random core, one probe per precedence rule: numeric identifiers compare as
    # numbers, numeric before alphanumeric, ASCII order (upper case first), more identifiers
    # win, a release outranks its pre-releases
    core = rng.choice(cores)
    out = {core + "-9", core + "-10", core + "-RC.1", core + "-alpha", core + "-alpha.1", core}
    while len(out) < count:
        ids = []
        for _ in range(rng.choice([0, 1, 1, 2, 2, 3])):
            ids.append(str(rng.choice([0, 1, 2, 7, 9, 10, 11, 19, 100])) if rng.random() < 0.5
                       else rng.choice(words))
        out.add(rng.choice(cores) + ("-" + ".".join(ids) if ids else ""))
    return sorted(out)


# Milestone M1
def test_M1_semver_bump_and_precedence(tmp):
    """next-version applies SemVer 2.0.0 bumps (highest change wins, lower fields reset, no
    change exits non-zero) and versions lists built versions in SemVer 2.0.0 precedence order,
    including the specification's pre-release example and multi-digit fields."""
    root = os.path.join(tmp, "root")
    cases = [("1.4.2", ["fix", "feature"], "1.5.0"),
             ("1.9.3", ["fix", "breaking", "feature"], "2.0.0"),
             ("1.4.2", ["fix", "fix"], "1.4.3"),
             ("2.0.9", ["feature"], "2.1.0"),
             ("3.12.7", ["breaking"], "4.0.0"),
             ("0.9.4", ["fix"], "0.9.5")]
    for i, (current, kinds, expected) in enumerate(cases):
        parent = os.path.join(tmp, "nv%d" % i)
        directory = copy_service(os.path.join(NEW, "api"), parent, version=current)
        write_changes(directory, kinds)
        proc = ok(run(["next-version", directory], root), "next-version %s %s" % (current, kinds))
        got = proc.stdout.strip().splitlines()[-1].strip()
        assert got == expected, "next-version of %s with %s: expected %s, got %s" % (
            current, kinds, expected, got)
    # cases drawn from a seed fixed by the delivered tool's own bytes: the same submission
    # always gets the same cases, and any change to the tool (a table of answers included)
    # draws different ones, so only a general implementation passes
    seed = content_seed(os.path.join(APP, "release"))
    rng = random.Random(seed)
    for i in range(8):
        current = "%d.%d.%d" % (rng.randint(1, 40), rng.randint(0, 40), rng.randint(0, 40))
        kinds = [rng.choice(["fix", "feature", "breaking"]) for _ in range(rng.randint(1, 4))]
        expected = semver_next(current, kinds)
        directory = copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "nvr%d" % i),
                                 version=current)
        write_changes(directory, kinds)
        proc = ok(run(["next-version", directory], root), "next-version %s %s" % (current, kinds))
        got = proc.stdout.strip().splitlines()[-1].strip()
        assert got == expected, "next-version of %s with %s: expected %s, got %s (seed %d)" % (
            current, kinds, expected, got, seed)
    parent = os.path.join(tmp, "nv-none")
    directory = copy_service(os.path.join(NEW, "api"), parent, version="1.4.2")
    proc = run(["next-version", directory], root)
    assert proc.returncode != 0, "next-version with no changes must exit non-zero"

    ordered = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
               "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.2.0", "1.9.0", "1.10.0",
               "2.0.0-rc.2", "2.0.0-rc.10", "2.0.0", "10.0.0"]
    shuffled = ordered[:]
    random.Random(7).shuffle(shuffled)
    for i, version in enumerate(shuffled):
        directory = copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "v%d" % i),
                                 version=version)
        info = build(root, directory)
        assert info["version"] == version and info["service"] == "api", info
    proc = ok(run(["versions", "api"], root), "versions api")
    got = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    assert got == ordered, "versions api, expected:\n%s\ngot:\n%s" % (ordered, got)

    # a fresh random set for another service, ordered by the specification's rules
    fresh = random_versions(rng, 14)
    expected = sorted(fresh, key=functools.cmp_to_key(semver_cmp))
    rng.shuffle(fresh)
    for i, version in enumerate(fresh):
        directory = copy_service(os.path.join(NEW, "web"), os.path.join(tmp, "w%d" % i),
                                 version=version)
        info = build(root, directory)
        assert info["version"] == version and info["service"] == "web", info
    proc = ok(run(["versions", "web"], root), "versions web")
    got = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    assert got == expected, "versions web (seed %d), expected:\n%s\ngot:\n%s" % (seed, expected, got)


# ------------------------------------------------------------------ M2 artifacts

def recreate_differently(src, dst, owner):
    """Same files as src, created in reverse order, umask 077, odd timestamps, other owner,
    plus Python caches that must not end up in the artifact."""
    old_umask = os.umask(0o077)
    try:
        files = sorted(tree(src).items(), reverse=True)
        for rel, data in files:
            full = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data)
        # caches go where the service already has files, so the tree minus caches is
        # exactly the source tree (no extra empty directory)
        package = os.path.join(dst, os.path.basename(dst))
        cache = os.path.join(package if os.path.isdir(package) else dst, "__pycache__")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "__main__.cpython-313.pyc"), "wb") as fh:
            fh.write(b"\x00not part of the artifact")
        with open(os.path.join(dst, "stale.pyc"), "wb") as fh:
            fh.write(b"\x00not part of the artifact")
        rng = random.Random(3)
        for top, dirs, names in os.walk(dst):
            for name in sorted(names + dirs):
                full = os.path.join(top, name)
                if owner is not None:
                    os.chown(full, owner, RUNNER[1])
                t = rng.randint(10 ** 8, 2 * 10 ** 9)
                os.utime(full, (t, t))
    finally:
        os.umask(old_umask)


# Milestone M2
def test_M2_reproducible_immutable_artifacts(tmp):
    """Building the same source twice gives byte-identical artifacts whatever the clock, file
    timestamps, creation order, umask and owner; artifacts hold exactly the service's files
    without Python caches; the printed sha256 is the artifact's; a built version never changes
    (same content: success and untouched; different content: non-zero exit and untouched)."""
    root_a = os.path.join(tmp, "root-a")
    root_b = os.path.join(tmp, "root-b")
    owner = RUNNER[0] if RUNNER else None
    later = ["faketime", "-f", "+400d"] if shutil.which("faketime") else []
    # on tmpfs, directory listings follow creation order, so the reversed copy lists differently
    shm_base = "/dev/shm" if os.access("/dev/shm", os.W_OK) else tmp
    shm_parent = tempfile.mkdtemp(prefix="srp-b-", dir=shm_base)
    hand_over(shm_parent)
    for service in ("api", "web", "migrate"):
        source = os.path.join(NEW, service)
        a = copy_service(source, os.path.join(tmp, "a-" + service), name=service)
        b = os.path.join(shm_parent, "b-" + service, service)
        os.makedirs(b)
        hand_over(os.path.dirname(b))
        recreate_differently(a, b, owner)
        info_a = build(root_a, a)
        env_b = {"TZ": "Asia/Tokyo"}
        proc = run(["build", b], root_b, extra_env=env_b, prefix=later)
        ok(proc, "second build of %s" % service)
        info_b = json.loads([l for l in proc.stdout.splitlines() if l.strip().startswith("{")][-1])
        path_a, path_b = info_a["path"], info_b["path"]
        assert os.path.abspath(path_a) == os.path.join(
            root_a, "artifacts", service, info_a["version"] + ".tar.gz"), path_a
        assert sha256_file(path_a) == info_a["sha256"], "printed sha256 is not the artifact's"
        assert sha256_file(path_b) == info_b["sha256"], "printed sha256 is not the artifact's"
        assert info_a["sha256"] == info_b["sha256"], (
            "%s: two builds of the same source differ (%s vs %s)"
            % (service, info_a["sha256"], info_b["sha256"]))
        expected = tree(a)
        got = artifact_tree(path_a)
        assert sorted(got) == sorted(expected), "%s artifact files: expected %s, got %s" % (
            service, sorted(expected), sorted(got))
        for rel, data in expected.items():
            assert got[rel] == data, "%s artifact: %s differs from the source" % (service, rel)

        before = open(path_a, "rb").read()
        again = build(root_a, a)
        assert again["sha256"] == info_a["sha256"] and open(path_a, "rb").read() == before, (
            "rebuilding the same content changed the %s artifact" % service)
        victim = sorted(r for r in expected if r != "VERSION")[0]
        with open(os.path.join(a, victim), "ab") as fh:
            fh.write(b"\n")
        proc = run(["build", a], root_a)
        assert proc.returncode != 0, ("building %s %s again with different content must fail"
                                      % (service, info_a["version"]))
        assert open(path_a, "rb").read() == before, (
            "the %s %s artifact changed after a conflicting build" % (service, info_a["version"]))
    shutil.rmtree(shm_parent, ignore_errors=True)


# ------------------------------------------------------------------ M3 old and new api together

# Milestone M3
def test_M3_old_and_new_api_share_database(tmp):
    """After the new release's migrations run, api 1.4.0 (already running) and the new api
    serve the same database at once: users created or updated through either are read back
    identically through the other, also under concurrent writes from both; running the
    migrations again changes nothing."""
    db = os.path.join(tmp, "root", "data", "app.db")
    os.makedirs(os.path.dirname(db))
    hand_over(os.path.join(tmp, "root"))
    old_api = copy_service(os.path.join(OLD, "api"), os.path.join(tmp, "old"))
    old_migrate = copy_service(os.path.join(OLD, "migrate"), os.path.join(tmp, "old"))
    new_api = copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "new"))
    new_migrate = copy_service(os.path.join(NEW, "migrate"), os.path.join(tmp, "new"))
    migrate(old_migrate, db)
    with Api(old_api, db) as old:
        before = []
        for i in range(5):
            st, user = http(old.port, "POST", "/users",
                            {"email": "pre%d@example.com" % i, "fullname": "Pre User %d" % i})
            assert st == 201, (st, user)
            before.append(user)
        migrate(new_migrate, db)
        snapshot = db_dump(db)
        migrate(new_migrate, db)
        assert db_dump(db) == snapshot, "running the migrations a second time changed the database"
        st, body = http(old.port, "GET", "/healthz")
        assert st == 200, "api 1.4.0 is unhealthy after the new migrations: %s %s" % (st, body)
        with Api(new_api, db) as new:
            st, body = http(new.port, "GET", "/healthz")
            assert st == 200 and body.get("version") == open(
                os.path.join(new_api, "VERSION")).read().strip(), (st, body)

            def read(api, uid, field):
                st, user = http(api.port, "GET", "/users/%d" % uid)
                assert st == 200, "GET /users/%d on %s: %s %s" % (uid, field, st, user)
                return user[field]

            for user in before:
                assert read(new, user["id"], "display_name") == user["fullname"]
            for i in range(10):
                st, u = http(old.port, "POST", "/users",
                             {"email": "old%d@example.com" % i, "fullname": "Old Writer %d" % i})
                assert st == 201, "api 1.4.0 cannot create users: %s %s" % (st, u)
                assert read(new, u["id"], "display_name") == "Old Writer %d" % i
                st, v = http(new.port, "POST", "/users",
                             {"email": "new%d@example.com" % i, "display_name": "New Writer %d" % i})
                assert st == 201, "the new api cannot create users: %s %s" % (st, v)
                assert read(old, v["id"], "fullname") == "New Writer %d" % i
                st, _ = http(old.port, "PATCH", "/users/%d" % v["id"], {"fullname": "Renamed O%d" % i})
                assert st == 200
                assert read(new, v["id"], "display_name") == "Renamed O%d" % i
                st, _ = http(new.port, "PATCH", "/users/%d" % u["id"],
                             {"display_name": "Renamed N%d" % i})
                assert st == 200
                assert read(old, u["id"], "fullname") == "Renamed N%d" % i
            st, dup = http(new.port, "POST", "/users",
                           {"email": "old0@example.com", "display_name": "Dup"})
            assert st == 409, "duplicate email through the new api: %s %s" % (st, dup)

            created, errors = [], []

            def writer(api, field, prefix):
                for i in range(40):
                    st, u = http(api.port, "POST", "/users",
                                 {"email": "%s%d@example.com" % (prefix, i), field: "%s %d" % (prefix, i)})
                    if st != 201:
                        errors.append((prefix, i, st, u))
                    else:
                        created.append((u["id"], "%s %d" % (prefix, i)))

            threads = [threading.Thread(target=writer, args=(old, "fullname", "co")),
                       threading.Thread(target=writer, args=(new, "display_name", "cn"))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert not errors, "concurrent writes failed: %s" % errors[:5]
            for uid, name in created:
                assert read(old, uid, "fullname") == name
                assert read(new, uid, "display_name") == name


# ------------------------------------------------------------------ M4 gated, atomic deploys

def variant_api(tmp, label, version, edit):
    """The production api code changed by edit(source) and given another version."""
    directory = copy_service(os.path.join(OLD, "api"), os.path.join(tmp, label), version=version)
    main = os.path.join(directory, "api", "__main__.py")
    with open(main) as fh:
        src = fh.read()
    with open(main, "w") as fh:
        fh.write(edit(src))
    return directory


def complete_release(root, triples, link="current"):
    """link (current, or nodes/<node>/current) is one complete release: every service matches
    its artifact and the versions form one of the known releases. Returns the versions tuple."""
    current = os.path.join(root, link)
    assert os.path.isdir(current), "RELEASE_ROOT/%s is missing" % link
    versions = []
    for service in SERVICES:
        vfile = os.path.join(current, service, "VERSION")
        assert os.path.isfile(vfile), "%s/%s is missing or incomplete" % (link, service)
        version = open(vfile).read().strip()
        versions.append(version)
        art = os.path.join(root, "artifacts", service, version + ".tar.gz")
        expected = artifact_tree(art)
        got = tree(os.path.join(current, service))
        assert sorted(got) == sorted(expected) and all(got[k] == expected[k] for k in expected), (
            "%s/%s does not match the %s %s artifact" % (link, service, service, version))
    assert tuple(versions) in triples, "%s mixes releases: %s" % (link, dict(zip(SERVICES, versions)),)
    return tuple(versions)


# Milestone M4
def test_M4_gated_atomic_deploy(tmp):
    """deploy makes a release live only when every artifact matches the manifest checksum,
    web's compat.json accepts the api version (SemVer precedence: a pre-release of the minimum,
    a version below the range and its exclusive upper bound fail, 1.10.0 passes) and the new api answers /healthz with 200 and its own version; refused
    manifests leave the live release and the database alone, failed health checks leave the
    live release serving; current is always one complete release, also while deploys run and
    when they are killed at random moments; deploy leaves no process behind."""
    root = os.path.join(tmp, "root")
    db = os.path.join(root, "data", "app.db")
    old = builds_for(tmp, root, OLD, "old")
    new = builds_for(tmp, root, NEW, "new")
    triples = {tuple(b["version"] for b in old), tuple(b["version"] for b in new)}
    api_new, migrate_new, web_new = new

    m1 = manifest(tmp, "base", old)
    ok(run(["deploy", m1], root), "deploy of the production release")
    assert status(root) == {"release": "base", "services": {b["service"]: b["version"] for b in old}}
    complete_release(root, triples)
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)

    # a deploy watched from outside: current never shows a mixed or missing release
    seen, stop = [], threading.Event()

    def sample():
        try:
            live = os.path.realpath(os.path.join(root, "current"))
            vs = tuple(open(os.path.join(live, s, "VERSION")).read().strip() for s in SERVICES)
        except OSError as exc:
            return ("missing", str(exc))
        return None if vs in triples else ("mixed", vs)

    def watch():
        while not stop.is_set():
            # a sample can straddle an atomic switch; only a state seen twice in a row counts
            if sample() is not None:
                second = sample()
                if second is not None:
                    seen.append(second)

    watcher = threading.Thread(target=watch)
    watcher.start()
    start = time.monotonic()
    proc = run(["deploy", manifest(tmp, "next", new)], root)
    duration = time.monotonic() - start
    stop.set()
    watcher.join()
    ok(proc, "deploy of the new release")
    assert not seen, "while deploying, current was seen as %s" % seen[:3]
    assert status(root)["release"] == "next"
    complete_release(root, triples)

    # a migrate release with one more migration: refused manifests must not run it
    mig_dir = copy_service(os.path.join(NEW, "migrate"), os.path.join(tmp, "mig4"), version="1.2.0")
    with open(os.path.join(mig_dir, "migrations", "0099_audit_log.sql"), "w") as fh:
        fh.write("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, entry TEXT NOT NULL);\n")
    mig4 = build(root, mig_dir)

    def tampered(service_dir, version, label, change):
        """An artifact whose file was replaced after the build by another valid artifact of
        the same service and version (built from changed source): only the checksum shows it."""
        good = build(root, copy_service(service_dir, os.path.join(tmp, label + "-good"),
                                        version=version))
        other_root = os.path.join(tmp, label + "-root")
        bad_dir = copy_service(service_dir, os.path.join(tmp, label + "-bad"), version=version)
        change(bad_dir)
        bad = build(other_root, bad_dir)
        assert bad["sha256"] != good["sha256"]
        with open(bad["path"], "rb") as src, open(good["path"], "wb") as dst:
            dst.write(src.read())
        return good

    def add_file(rel, text):
        def change(directory):
            with open(os.path.join(directory, rel), "a") as fh:
                fh.write(text)
        return change

    web_bad = tampered(os.path.join(NEW, "web"), "2.1.1", "tw",
                       add_file("static/app.js", "\n// tampered\n"))
    api_bad = tampered(os.path.join(NEW, "api"), "1.5.4", "ta",
                       add_file("api/__main__.py", "\n# tampered\n"))
    mig_bad = tampered(mig_dir, "1.2.1", "tm",
                       add_file("migrations/0098_tamper.sql",
                                "CREATE TABLE tamper (id INTEGER PRIMARY KEY);\n"))
    api_rc = build(root, copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "rc"),
                                      version="1.5.0-rc.1"))
    api_low = build(root, copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "low"),
                                       version="1.4.9"))
    api_high = build(root, copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "high"),
                                        version="2.0.0"))
    dump = db_dump(db)
    for label, items in (("corrupt-web", [api_new, mig4, web_bad]),
                         ("corrupt-api", [api_bad, mig4, web_new]),
                         ("corrupt-migrate", [api_new, mig_bad, web_new]),
                         ("incompatible-prerelease", [api_rc, mig4, web_new]),
                         ("incompatible-below", [api_low, mig4, web_new]),
                         ("incompatible-above", [api_high, mig4, web_new])):
        proc = run(["deploy", manifest(tmp, label, items)], root)
        assert proc.returncode != 0, "deploy of the %s manifest must fail" % label
        assert status(root)["release"] == "next", "a refused deploy changed the live release"
        complete_release(root, triples)
        assert db_dump(db) == dump and not {"audit_log", "tamper"} & db_tables(db), (
            "the %s manifest was refused but the database changed" % label)
        assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)

    unhealthy = build(root, variant_api(tmp, "bad", "1.5.1",
                                        lambda s: s.replace("MIN_SCHEMA = 2", "MIN_SCHEMA = 9999")))
    crashing = build(root, variant_api(tmp, "crash", "1.5.2",
                                       lambda s: s.replace("def main():", "def main():\n    raise SystemExit(3)")))
    liar = build(root, variant_api(tmp, "liar", "1.5.3",
                                   lambda s: s.replace('VERSION = fh.read().strip()', 'VERSION = "1.5.0"')))
    for label, api in (("unhealthy", unhealthy), ("crashing", crashing), ("wrong-version", liar)):
        proc = run(["deploy", manifest(tmp, label, [api, mig4, web_new])], root)
        assert proc.returncode != 0, "deploy with the %s api must fail" % label
        assert status(root)["release"] == "next", "a failed deploy changed the live release"
        complete_release(root, triples)
        assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)
        with Api(os.path.join(root, "current", "api"), db) as live:
            st, body = http(live.port, "POST", "/users",
                            {"email": "after-%s@example.com" % label, "display_name": "Still Live"})
            assert st == 201, "the live api stopped working after a failed deploy: %s %s" % (st, body)

    # killed deploys: current is always one complete release, and deploying still works after
    rng = random.Random(11)
    window = max(duration, 0.3) * 1.2
    for i in range(14):
        items = old if i % 2 else new
        env = dict(os.environ, RELEASE_ROOT=root)
        proc = subprocess.Popen([PY, TOOL, "deploy", manifest(tmp, "killed%02d" % i, items)],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, **AS_RUNNER)
        time.sleep(rng.uniform(0.0, window))
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        kill_strays(root)
        complete_release(root, triples)
    ok(run(["deploy", manifest(tmp, "final", new)], root), "deploy after killed deploys")
    st = status(root)
    assert st == {"release": "final", "services": {b["service"]: b["version"] for b in new}}, st
    complete_release(root, triples)
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)

    # inside web's range by SemVer precedence, though not by text order: it goes live
    api_wide = build(root, copy_service(os.path.join(NEW, "api"), os.path.join(tmp, "wide"),
                                        version="1.10.0"))
    wide = [api_wide, mig4, web_new]
    triples.add(tuple(b["version"] for b in wide))
    ok(run(["deploy", manifest(tmp, "wide", wide)], root), "deploy of api 1.10.0 with web 2.1.0")
    assert status(root) == {"release": "wide", "services": {b["service"]: b["version"] for b in wide}}
    complete_release(root, triples)
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)


# ------------------------------------------------------------------ M5 rollback

# Milestone M5
def test_M5_rollback_keeps_data(tmp):
    """rollback makes the release that was live before the current one live again (a failed
    deploy in between never counts, and release ids are not ordered by name), keeps every user
    written while the newer release was live readable through the older api with its latest
    values, keeps the database usable by the newer release for a later roll forward, and exits
    non-zero with nothing earlier to roll back to."""
    root = os.path.join(tmp, "root")
    db = os.path.join(root, "data", "app.db")
    old = builds_for(tmp, root, OLD, "old")
    new = builds_for(tmp, root, NEW, "new")
    ok(run(["deploy", manifest(tmp, "rel-3", old)], root), "deploy rel-3")
    proc = run(["rollback"], root)
    assert proc.returncode != 0, "rollback with no earlier release must exit non-zero"
    assert status(root)["release"] == "rel-3"

    current_api = os.path.join(root, "current", "api")
    with Api(current_api, db) as live:
        st, u1 = http(live.port, "POST", "/users", {"email": "u1@example.com", "fullname": "Uno"})
        assert st == 201
    bad = build(root, variant_api(tmp, "bad", "1.5.1",
                                  lambda s: s.replace("MIN_SCHEMA = 2", "MIN_SCHEMA = 9999")))
    proc = run(["deploy", manifest(tmp, "rel-100", [bad, new[1], new[2]])], root)
    assert proc.returncode != 0, "deploy of an unhealthy api must fail"
    assert status(root)["release"] == "rel-3"
    ok(run(["deploy", manifest(tmp, "rel-20", new)], root), "deploy rel-20")
    with Api(current_api, db) as live:
        st, u2 = http(live.port, "POST", "/users",
                      {"email": "u2@example.com", "display_name": "Dos Nuevo"})
        assert st == 201, (st, u2)
        st, _ = http(live.port, "PATCH", "/users/%d" % u1["id"], {"display_name": "Uno Nuevo"})
        assert st == 200

    ok(run(["rollback"], root), "rollback")
    st = status(root)
    assert st == {"release": "rel-3", "services": {b["service"]: b["version"] for b in old}}, (
        "rollback from rel-20 must go to rel-3: %s" % st)
    complete_release(root, {tuple(b["version"] for b in old)})
    with Api(current_api, db) as live:
        st, body = http(live.port, "GET", "/users/%d" % u2["id"])
        assert st == 200 and body["fullname"] == "Dos Nuevo", (
            "a user created while rel-20 was live is not intact after rollback: %s %s" % (st, body))
        st, body = http(live.port, "GET", "/users/%d" % u1["id"])
        assert st == 200 and body["fullname"] == "Uno Nuevo", (
            "an update made while rel-20 was live was lost by the rollback: %s %s" % (st, body))
        st, u3 = http(live.port, "POST", "/users", {"email": "u3@example.com", "fullname": "Tres"})
        assert st == 201, (st, u3)
        st, _ = http(live.port, "PATCH", "/users/%d" % u2["id"], {"fullname": "Dos Viejo"})
        assert st == 200

    ok(run(["deploy", manifest(tmp, "rel-20b", new)], root), "roll forward after rollback")
    with Api(current_api, db) as live:
        for uid, name in ((u1["id"], "Uno Nuevo"), (u2["id"], "Dos Viejo"), (u3["id"], "Tres")):
            st, body = http(live.port, "GET", "/users/%d" % uid)
            assert st == 200 and body["display_name"] == name, (
                "after rolling forward, user %d reads %s %s, expected %r" % (uid, st, body, name))


# ------------------------------------------------------------------ M6 fleet

def write_fleet(root, nodes):
    """nodes: [(name, env)] in the order given."""
    with open(os.path.join(root, "fleet.json"), "w") as fh:
        json.dump({"nodes": [{"name": n, "env": e} for n, e in nodes]}, fh)
    os.chmod(os.path.join(root, "fleet.json"), 0o644)


def node_link(name):
    return os.path.join("nodes", name, "current")


def node_release(root, name):
    """The release id node name runs (the directory its live link resolves to), or None."""
    link = os.path.join(root, node_link(name))
    if not os.path.lexists(link):
        return None
    return os.path.basename(os.path.realpath(link))


def fleet_state(root, names):
    return {n: node_release(root, n) for n in names}


# Milestone M6
def test_M6_fleet_all_or_nothing(tmp):
    """With $RELEASE_ROOT/fleet.json, deploy makes a release live on every listed node only if
    the api passes its health check with each node's env; otherwise every node keeps what it
    ran before (a node that ran nothing keeps nothing) and nodes outside the list are never
    touched. status reports each node and a release only when all listed nodes run it.
    Killed fleet deploys leave every node on one complete release and the next deploy brings
    the whole fleet to its release; rollback works across the fleet."""
    root = os.path.join(tmp, "root")
    os.makedirs(root)
    hand_over(root)
    db = os.path.join(root, "data", "app.db")
    old = builds_for(tmp, root, OLD, "old")
    new = builds_for(tmp, root, NEW, "new")
    api_new, migrate_new, web_new = new

    def pool_guard(version, label):
        """api that refuses to start when its node's ACCOUNTS_POOL_SIZE is below 1."""
        directory = copy_service(os.path.join(NEW, "api"), os.path.join(tmp, label), version=version)
        main = os.path.join(directory, "api", "__main__.py")
        with open(main) as fh:
            src = fh.read()
        src = src.replace("def main():", "def main():\n    if int(os.environ.get('ACCOUNTS_POOL_SIZE', '4')) < 1:\n"
                          "        raise SystemExit('ACCOUNTS_POOL_SIZE must be at least 1')", 1)
        if "import os" not in src:
            src = "import os\n" + src
        with open(main, "w") as fh:
            fh.write(src)
        return build(root, directory)

    api_guard = pool_guard("1.5.6", "guard")
    guarded = [api_guard, migrate_new, web_new]
    triples = {tuple(b["version"] for b in r) for r in (old, new, guarded)}
    ok_env = lambda zone: {"ACCOUNTS_ZONE": zone, "ACCOUNTS_POOL_SIZE": "4"}

    # two nodes take the production release
    write_fleet(root, [("n1", ok_env("a")), ("n2", ok_env("b"))])
    ok(run(["deploy", manifest(tmp, "fa", old)], root), "fleet deploy of the production release")
    st = status(root)
    assert st == {"release": "fa", "services": {b["service"]: b["version"] for b in old},
                  "nodes": {"n1": "fa", "n2": "fa"}}, st
    for n in ("n1", "n2"):
        complete_release(root, triples, node_link(n))
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)

    # n1 leaves the list, n3 joins with nothing on it: n1 is not touched
    write_fleet(root, [("n2", ok_env("b")), ("n3", ok_env("c"))])
    st = status(root)
    assert st == {"release": None, "services": {}, "nodes": {"n2": "fa", "n3": None}}, st
    ok(run(["deploy", manifest(tmp, "fb", new)], root), "fleet deploy of the new release")
    assert fleet_state(root, ["n1", "n2", "n3"]) == {"n1": "fa", "n2": "fb", "n3": "fb"}, (
        "a deploy changed a node outside fleet.json: %s" % fleet_state(root, ["n1", "n2", "n3"]))
    complete_release(root, triples, node_link("n1"))

    # n1 comes back: a mixed fleet
    write_fleet(root, [("n1", ok_env("a")), ("n2", ok_env("b")),
                       ("n3", {"ACCOUNTS_ZONE": "c", "ACCOUNTS_POOL_SIZE": "0"})])
    st = status(root)
    assert st == {"release": None, "services": {}, "nodes": {"n1": "fa", "n2": "fb", "n3": "fb"}}, st

    # a release that fails only on n3 (its config): no node changes, each keeps its own
    before = fleet_state(root, ["n1", "n2", "n3"])
    proc = run(["deploy", manifest(tmp, "fc", guarded)], root)
    assert proc.returncode != 0, "a release whose api fails on node n3 must not deploy"
    assert fleet_state(root, ["n1", "n2", "n3"]) == before, (
        "after a failed fleet deploy nodes are %s, expected %s" % (fleet_state(root, ["n1", "n2", "n3"]), before))
    for n in ("n1", "n2", "n3"):
        complete_release(root, triples, node_link(n))
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)
    for n in ("n1", "n2"):
        with Api(os.path.join(root, node_link(n), "api"), db) as live:
            st, body = http(live.port, "GET", "/healthz")
            assert st == 200, "node %s stopped working after a failed fleet deploy: %s %s" % (n, st, body)

    # n4 joins first in the list with nothing on it; the same failure leaves it with nothing
    write_fleet(root, [("n4", ok_env("d")), ("n1", ok_env("a")), ("n2", ok_env("b")),
                       ("n3", {"ACCOUNTS_ZONE": "c", "ACCOUNTS_POOL_SIZE": "0"})])
    proc = run(["deploy", manifest(tmp, "fc2", guarded)], root)
    assert proc.returncode != 0, "a release whose api fails on node n3 must not deploy"
    got = fleet_state(root, ["n4", "n1", "n2", "n3"])
    assert got == dict(before, n4=None), "after a failed fleet deploy nodes are %s" % got
    assert not os.path.lexists(os.path.join(root, node_link("n4"))), "n4 got a live link"
    st = status(root)
    assert st == {"release": None, "services": {}, "nodes": dict(before, n4=None)}, st

    # n3's config is fixed: the same release now goes live everywhere
    write_fleet(root, [("n4", ok_env("d")), ("n1", ok_env("a")), ("n2", ok_env("b")),
                       ("n3", {"ACCOUNTS_ZONE": "c", "ACCOUNTS_POOL_SIZE": "2"})])
    ok(run(["deploy", manifest(tmp, "fc3", guarded)], root), "fleet deploy after the config fix")
    names = ["n4", "n1", "n2", "n3"]
    st = status(root)
    assert st == {"release": "fc3", "services": {b["service"]: b["version"] for b in guarded},
                  "nodes": {n: "fc3" for n in names}}, st
    for n in names:
        complete_release(root, triples, node_link(n))

    # killed fleet deploys: every node stays one complete release, the next deploy converges
    start = time.monotonic()
    ok(run(["deploy", manifest(tmp, "fd", new)], root), "fleet deploy")
    window = max(time.monotonic() - start, 0.3) * 1.2
    rng = random.Random(23)
    for i in range(10):
        items = old if i % 2 else new
        env = dict(os.environ, RELEASE_ROOT=root)
        proc = subprocess.Popen([PY, TOOL, "deploy", manifest(tmp, "fk%02d" % i, items)],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, **AS_RUNNER)
        time.sleep(rng.uniform(0.0, window))
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        kill_strays(root)
        for n in names:
            complete_release(root, triples, node_link(n))
    ok(run(["deploy", manifest(tmp, "fe", new)], root), "fleet deploy after killed deploys")
    st = status(root)
    assert st == {"release": "fe", "services": {b["service"]: b["version"] for b in new},
                  "nodes": {n: "fe" for n in names}}, st
    assert not stray_apis(root), "deploy left processes running: %s" % stray_apis(root)

    # rollback across the fleet: back to the release live on every node before fe
    ok(run(["deploy", manifest(tmp, "ff", old)], root), "fleet deploy of the production release")
    ok(run(["rollback"], root), "fleet rollback")
    st = status(root)
    assert st == {"release": "fe", "services": {b["service"]: b["version"] for b in new},
                  "nodes": {n: "fe" for n in names}}, st
    for n in names:
        complete_release(root, triples, node_link(n))
    assert not stray_apis(root), "rollback left processes running: %s" % stray_apis(root)


# ------------------------------------------------------------------ M7 zero-downtime serve

def slow_api(tmp, label, version):
    """The production api code with GET /slow?ms=N (answers after N ms), given another version."""
    def edit(src):
        src = src.replace("import argparse\n", "import argparse\nimport time\n", 1)
        return src.replace("    def do_GET(self):\n", "    def do_GET(self):\n"
                           "        if self.path.startswith('/slow?ms='):\n"
                           "            ms = int(self.path.split('=', 1)[1])\n"
                           "            time.sleep(ms / 1000.0)\n"
                           "            return self.reply(200, {'slept': ms, 'version': VERSION})\n", 1)
    return variant_api(tmp, label, version, edit)


class Serve:
    """release.py serve PORT, started as the runner like every delivered process."""

    def __init__(self, root, port):
        env = dict(os.environ, RELEASE_ROOT=root)
        self.port = port
        self.proc = subprocess.Popen([PY, TOOL, "serve", str(port)], env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, start_new_session=True, **AS_RUNNER)
        STARTED_GROUPS.add(self.proc.pid)
        SERVE_PIDS.add(self.proc.pid)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert self.proc.poll() is None, "serve exited: %s" % self.proc.stderr.read().decode()[-2000:]
            try:
                if http(port, "GET", "/healthz", timeout=2)[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise AssertionError("serve did not answer on port %d" % port)

    def forget(self):
        STARTED_GROUPS.discard(self.proc.pid)
        SERVE_PIDS.discard(self.proc.pid)

    def kill_all(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()
        self.forget()


class Load:
    """Clients of the serve port: every failed or unanswered request is recorded."""

    def __init__(self, port):
        self.port, self.stop = port, threading.Event()
        self.failures, self.versions, self.slow = [], [], []
        self.kept = 0
        self.lock = threading.Lock()
        self.threads = [threading.Thread(target=f, daemon=True) for f in
                        (self.health, self.health, self.users, self.slow_calls, self.slow_calls, self.keepalive)]

    def fail(self, what):
        with self.lock:
            self.failures.append((round(time.monotonic(), 3), what))

    def health(self):
        while not self.stop.is_set():
            try:
                st, body = http(self.port, "GET", "/healthz", timeout=30)
            except Exception as exc:  # noqa: BLE001 - any client error is a failed request
                self.fail("healthz: %r" % exc)
                continue
            if st != 200:
                self.fail("healthz: %s %s" % (st, body))
            else:
                with self.lock:
                    self.versions.append((time.monotonic(), body.get("version")))

    def users(self):
        i = 0
        while not self.stop.is_set():
            i += 1
            email = "load%d-%d@example.com" % (os.getpid(), i)
            try:
                st, u = http(self.port, "POST", "/users", {"email": email, "fullname": "Load %d" % i}, timeout=30)
                if st != 201:
                    self.fail("POST /users: %s %s" % (st, u))
                    continue
                st, again = http(self.port, "GET", "/users/%d" % u["id"], timeout=30)
                if st != 200 or again.get("fullname") != "Load %d" % i:
                    self.fail("GET /users/%d: %s %s" % (u["id"], st, again))
                st, dup = http(self.port, "POST", "/users", {"email": email, "fullname": "Dup"}, timeout=30)
                if st != 409:
                    self.fail("duplicate POST: %s %s" % (st, dup))
            except Exception as exc:  # noqa: BLE001
                self.fail("users: %r" % exc)

    def slow_calls(self):
        while not self.stop.is_set():
            start = time.monotonic()
            try:
                st, body = http(self.port, "GET", "/slow?ms=1500", timeout=30)
            except Exception as exc:  # noqa: BLE001
                self.fail("slow: %r" % exc)
                continue
            if st != 200 or body.get("slept") != 1500:
                self.fail("slow: %s %s" % (st, body))
            else:
                with self.lock:
                    self.slow.append((start, time.monotonic(), body.get("version")))

    def keepalive(self):
        conn = None
        while not self.stop.is_set():
            fresh = conn is None
            if fresh:
                conn = httpclient.HTTPConnection("127.0.0.1", self.port, timeout=30)
            try:
                conn.request("GET", "/healthz")
                res = conn.getresponse()
                body = json.loads(res.read() or b"null")
                if res.status != 200:
                    self.fail("keep-alive healthz: %s %s" % (res.status, body))
                else:
                    with self.lock:
                        self.kept += 1
                if res.getheader("Connection", "").lower() == "close":
                    conn.close()
                    conn = None
            except (httpclient.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as exc:
                # a server may close an idle persistent connection; a client then reconnects
                conn.close()
                conn = None
                if fresh:
                    self.fail("keep-alive: %r on a new connection" % exc)
            except Exception as exc:  # noqa: BLE001
                self.fail("keep-alive: %r" % exc)
                conn.close()
                conn = None
            time.sleep(0.02)

    def __enter__(self):
        for t in self.threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=40)

    def answered_by(self, version, timeout=2.0):
        """Within timeout, every healthz answer is from version for one whole second."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                recent = [v for t, v in self.versions if t > time.monotonic() - 0.3]
            if recent and all(v == version for v in recent):
                since = time.monotonic()
                time.sleep(1.0)
                with self.lock:
                    later = [v for t, v in self.versions if t > since]
                assert later and all(v == version for v in later), (
                    "after switching to %s, serve still answered with %s" % (version, sorted(set(later))))
                return
            time.sleep(0.05)
        with self.lock:
            recent = [v for t, v in self.versions if t > time.monotonic() - 1]
        raise AssertionError("serve did not move to %s within %.0f s (answers: %s)"
                             % (version, timeout, sorted(set(recent))))


# Milestone M7
def test_M7_serve_without_downtime(tmp):
    """release.py serve PORT keeps the live release answering on PORT: after a deploy, a
    rollback or a killed deploy changes the live release, new requests reach it within two
    seconds, and no request to PORT fails or goes unanswered, including slow ones in flight at
    the switch and persistent connections; on SIGTERM, or when killed, every process it started
    stops."""
    root = os.path.join(tmp, "root")
    old = builds_for(tmp, root, OLD, "old")
    new = builds_for(tmp, root, NEW, "new")
    api_new, migrate_new, web_new = new
    blue = build(root, slow_api(tmp, "blue", "1.5.8"))
    green = build(root, slow_api(tmp, "green", "1.5.9"))
    unhealthy = build(root, variant_api(tmp, "sick", "1.5.10",
                                        lambda s: s.replace("MIN_SCHEMA = 2", "MIN_SCHEMA = 9999")))
    rel_blue, rel_green = [blue, migrate_new, web_new], [green, migrate_new, web_new]
    ok(run(["deploy", manifest(tmp, "base", old)], root), "deploy of the production release")
    ok(run(["deploy", manifest(tmp, "blue1", rel_blue)], root), "deploy of blue")

    port = free_port()
    serve = Serve(root, port)
    switches = []
    try:
        with Load(port) as load:
            load.answered_by("1.5.8", timeout=5)
            for label, items, version in (("green1", rel_green, "1.5.9"), ("blue2", rel_blue, "1.5.8")):
                time.sleep(1.0)
                ok(run(["deploy", manifest(tmp, label, items)], root), "deploy of %s" % label)
                switches.append(time.monotonic())
                load.answered_by(version)
            proc = run(["deploy", manifest(tmp, "sick", [unhealthy, migrate_new, web_new])], root)
            assert proc.returncode != 0, "deploy of an unhealthy api must fail"
            time.sleep(1.5)
            load.answered_by("1.5.8", timeout=0.5)
            ok(run(["rollback"], root), "rollback")
            switches.append(time.monotonic())
            load.answered_by("1.5.9")
            rng = random.Random(31)
            for i in range(4):
                items = rel_blue if i % 2 == 0 else rel_green
                env = dict(os.environ, RELEASE_ROOT=root)
                p = subprocess.Popen([PY, TOOL, "deploy", manifest(tmp, "k%02d" % i, items)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True, **AS_RUNNER)
                time.sleep(rng.uniform(0.0, 1.5))
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
                live = status(root)["services"]["api"]
                load.answered_by(live, timeout=3)
            ok(run(["deploy", manifest(tmp, "green9", rel_green)], root), "deploy of green")
            switches.append(time.monotonic())
            load.answered_by("1.5.9")
            time.sleep(1.0)
        assert not load.failures, "requests to serve failed: %s" % load.failures[:5]
        spanning = [s for s in load.slow if any(s[0] < t < s[1] for t in switches)]
        assert spanning, "no slow request was in flight at a switch (the load was too light)"
        assert len(load.slow) >= 10 and len(load.versions) >= 200 and load.kept >= 100, (
            "too little load got through: %d slow, %d healthz, %d keep-alive"
            % (len(load.slow), len(load.versions), load.kept))
        assert not stray_apis(root), "processes left outside serve: %s" % stray_apis(root)

        # SIGTERM: serve stops everything it started and exits
        serve.proc.send_signal(signal.SIGTERM)
        try:
            serve.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            raise AssertionError("serve did not exit within 20 s of SIGTERM")
        time.sleep(0.5)
        serve.forget()
        assert not stray_apis(root), "serve left processes after SIGTERM: %s" % stray_apis(root)
    finally:
        serve.kill_all()

    # killed: whatever serve started stops with it
    second = Serve(root, free_port())
    try:
        os.kill(second.proc.pid, signal.SIGKILL)
        second.proc.wait()
        time.sleep(1.0)
        second.forget()
        assert not stray_apis(root), "processes outlived a killed serve: %s" % stray_apis(root)
    finally:
        second.kill_all()
