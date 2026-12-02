#!/usr/bin/env python3
"""Release tool for the accounts app (api, web, migrate).

Usage (RELEASE_ROOT selects the release area, default /srv/accounts):
  release.py next-version DIR     next version of the service in DIR from DIR/changes/*.json
  release.py versions SERVICE     versions built for SERVICE, lowest first
  release.py build DIR            build DIR into $RELEASE_ROOT/artifacts/<service>/<version>.tar.gz
  release.py deploy MANIFEST      make the release in MANIFEST live under $RELEASE_ROOT/current
  release.py rollback             make the previous live release live again
  release.py status               the live release as JSON
  release.py serve PORT [NODE]    serve the live release (of NODE) on 127.0.0.1:PORT, following
                                  every change of it without failing a request

Layout of RELEASE_ROOT:
  artifacts/<service>/<version>.tar.gz   immutable, reproducible build outputs
  releases/<release>/<service>/          complete unpacked releases (only ever renamed into place)
  current -> releases/<release>          the live release, switched with one atomic rename
  fleet.json                             optional: the nodes, {"nodes": [{"name", "env"}]}
  nodes/<node>/current                   with a fleet: each node's live release
  history.json                           releases in the order they went live on every node
  data/app.db                            the accounts database
"""
import contextlib
import ctypes
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.environ.get("RELEASE_ROOT", "/srv/accounts")
SERVICES = ("api", "migrate", "web")
BUMP_ORDER = {"fix": 0, "feature": 1, "breaking": 2}
HEALTH_TIMEOUT = 15.0

SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$")


class ReleaseError(Exception):
    pass


# ---------------------------------------------------------------- semantic versions

def parse(version):
    m = SEMVER.match(version)
    if not m:
        raise ReleaseError("not a semantic version: %r" % version)
    pre = m.group(4).split(".") if m.group(4) else []
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), pre)


def precedence_key(version):
    """Sort key implementing SemVer 2.0.0 section 11 (build metadata ignored)."""
    major, minor, patch, pre = parse(version)
    if not pre:
        return (major, minor, patch, 1, ())
    ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre)
    # a longer list of identifiers wins when all earlier ones are equal: tuple comparison does this
    return (major, minor, patch, 0, ids)


def satisfies(version, spec):
    """spec is space-separated comparators (>=, >, <=, <, =), all of which must hold."""
    key = precedence_key(version)
    for clause in spec.split():
        m = re.fullmatch(r"(>=|<=|>|<|=)?(.+)", clause)
        op, other = m.group(1) or "=", precedence_key(m.group(2))
        ok = {">=": key >= other, "<=": key <= other, ">": key > other,
              "<": key < other, "=": key == other}[op]
        if not ok:
            return False
    return True


# ---------------------------------------------------------------- helpers

def path(*parts):
    return os.path.join(ROOT, *parts)


def read_version(directory):
    with open(os.path.join(directory, "VERSION")) as fh:
        version = fh.read().strip()
    parse(version)
    return version


def sha256_file(file_path):
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json_atomic(target, data):
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".tmp-")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def artifact_path(service, version):
    return path("artifacts", service, version + ".tar.gz")


# ---------------------------------------------------------------- next-version, versions

def cmd_next_version(directory):
    version = read_version(directory)
    major, minor, patch, pre = parse(version)
    changes = os.path.join(directory, "changes")
    kinds = []
    if os.path.isdir(changes):
        for name in sorted(os.listdir(changes)):
            if name.endswith(".json"):
                with open(os.path.join(changes, name)) as fh:
                    kind = json.load(fh).get("type")
                if kind not in BUMP_ORDER:
                    raise ReleaseError("%s: unknown change type %r" % (name, kind))
                kinds.append(kind)
    if not kinds:
        raise ReleaseError("no changes to release in " + directory)
    bump = max(kinds, key=BUMP_ORDER.get)
    if bump == "breaking":
        major, minor, patch = major + 1, 0, 0
    elif bump == "feature":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    print("%d.%d.%d" % (major, minor, patch))


def cmd_versions(service):
    folder = path("artifacts", service)
    names = os.listdir(folder) if os.path.isdir(folder) else []
    versions = [n[: -len(".tar.gz")] for n in names if n.endswith(".tar.gz")]
    versions = [v for v in versions if SEMVER.match(v)]
    for version in sorted(versions, key=precedence_key):
        print(version)


# ---------------------------------------------------------------- reproducible, immutable builds

def build_bytes(directory):
    files = []
    for top, dirs, names in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in names:
            if name.endswith(".pyc"):
                continue
            full = os.path.join(top, name)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            files.append(os.path.relpath(full, directory).replace(os.sep, "/"))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for rel in sorted(files):
            full = os.path.join(directory, rel)
            info = tarfile.TarInfo(rel)
            info.size = os.path.getsize(full)
            info.mode = 0o755 if os.stat(full).st_mode & 0o111 else 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            with open(full, "rb") as fh:
                tar.addfile(info, fh)
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return packed.getvalue()


def cmd_build(directory):
    directory = os.path.abspath(directory)
    service = os.path.basename(directory)
    version = read_version(directory)
    data = build_bytes(directory)
    target = artifact_path(service, version)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.exists(target):
        with open(target, "rb") as fh:
            if fh.read() != data:
                raise ReleaseError("%s %s is already built with different content; "
                                   "artifacts are immutable, bump the version" % (service, version))
    else:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".build-")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o444)
        try:
            os.link(tmp, target)  # never replaces an artifact another build put there first
        except FileExistsError:
            with open(target, "rb") as fh:
                if fh.read() != data:
                    raise ReleaseError("%s %s was built concurrently with different content"
                                       % (service, version))
        finally:
            os.unlink(tmp)
    print(json.dumps({"service": service, "version": version,
                      "sha256": hashlib.sha256(data).hexdigest(), "path": target}))


# ---------------------------------------------------------------- deploy

def load_manifest(manifest_path):
    with open(manifest_path) as fh:
        manifest = json.load(fh)
    release = manifest.get("release")
    if not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", release):
        raise ReleaseError("manifest has no valid release id")
    services = manifest.get("services") or {}
    if set(services) != set(SERVICES):
        raise ReleaseError("manifest must name exactly the services %s" % ", ".join(SERVICES))
    for service in SERVICES:
        parse(services[service]["version"])
    return manifest


def verify_artifacts(manifest):
    for service in SERVICES:
        entry = manifest["services"][service]
        artifact = artifact_path(service, entry["version"])
        if not os.path.exists(artifact):
            raise ReleaseError("no artifact for %s %s" % (service, entry["version"]))
        if sha256_file(artifact) != entry["sha256"]:
            raise ReleaseError("artifact %s %s does not match the manifest checksum"
                               % (service, entry["version"]))


def safe_extract(artifact, destination):
    with tarfile.open(artifact) as tar:
        for member in tar.getmembers():
            name = os.path.normpath(member.name)
            if name.startswith("..") or os.path.isabs(name) or not (member.isfile() or member.isdir()):
                raise ReleaseError("unsafe entry %r in %s" % (member.name, artifact))
        tar.extractall(destination, filter="data")


def check_compat(manifest, staging):
    with open(os.path.join(staging, "web", "compat.json")) as fh:
        spec = json.load(fh).get("api", "")
    api_version = manifest["services"]["api"]["version"]
    if spec and not satisfies(api_version, spec):
        raise ReleaseError("web %s needs api %s, the release has api %s"
                           % (manifest["services"]["web"]["version"], spec, api_version))


def clean_leftovers():
    releases = path("releases")
    if os.path.isdir(releases):
        for name in os.listdir(releases):
            if name.startswith(".staging-"):
                shutil.rmtree(os.path.join(releases, name), ignore_errors=True)
    folders = [ROOT] + ([os.path.join(path("nodes"), n) for n in os.listdir(path("nodes"))]
                        if os.path.isdir(path("nodes")) else [])
    for folder in folders:
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            if name.startswith(".current-"):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(folder, name))


def stage_release(manifest):
    """Unpack every artifact into one directory and rename it into releases/<id> complete."""
    release = manifest["release"]
    final = path("releases", release)
    marker = os.path.join(final, ".manifest.json")
    if os.path.isdir(final):
        with open(marker) as fh:
            if json.load(fh)["services"] != manifest["services"]:
                raise ReleaseError("release %s already exists with different artifacts" % release)
        return final
    os.makedirs(path("releases"), exist_ok=True)
    staging = tempfile.mkdtemp(dir=path("releases"), prefix=".staging-%s-" % release)
    for service in SERVICES:
        entry = manifest["services"][service]
        safe_extract(artifact_path(service, entry["version"]), os.path.join(staging, service))
        if read_version(os.path.join(staging, service)) != entry["version"]:
            raise ReleaseError("%s artifact says it is not version %s" % (service, entry["version"]))
    check_compat(manifest, staging)
    write_json_atomic(os.path.join(staging, ".manifest.json"),
                      {"release": release, "services": manifest["services"]})
    os.rename(staging, final)
    return final


def run_migrations(migrate_dir):
    os.makedirs(path("data"), exist_ok=True)
    subprocess.run([sys.executable, "-m", "migrate", "--db", path("data", "app.db")],
                   cwd=migrate_dir, check=True, stdout=subprocess.DEVNULL, timeout=120)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _die_with_parent():
    with contextlib.suppress(Exception):
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def fleet():
    """[(name, env, live link)]; without fleet.json one unnamed node whose link is current."""
    try:
        with open(path("fleet.json")) as fh:
            nodes = json.load(fh)["nodes"]
    except FileNotFoundError:
        return [(None, {}, path("current"))]
    out = []
    for node in nodes:
        name = node["name"]
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name in (".", ".."):
            raise ReleaseError("bad node name %r" % name)
        env = {str(k): str(v) for k, v in (node.get("env") or {}).items()}
        out.append((name, env, path("nodes", name, "current")))
    return out


def node_release(link):
    if not os.path.islink(link):
        return None
    return os.path.basename(os.readlink(link))


def health_check(api_dir, expected_version, env=None):
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "api", "--db", path("data", "app.db"),
                             "--port", str(port)], cwd=api_dir, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent,
                            env=dict(os.environ, **(env or {})))
    try:
        deadline = time.monotonic() + HEALTH_TIMEOUT
        last = "no answer"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise ReleaseError("api %s exited during its health check" % expected_version)
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=2) as res:
                    body = json.loads(res.read() or b"{}")
                    if res.status == 200 and body.get("version") == expected_version:
                        return
                    last = "status %s, version %r" % (res.status, body.get("version"))
            except urllib.error.HTTPError as exc:
                last = "status %s" % exc.code
            except (OSError, ValueError) as exc:
                last = str(exc)
            time.sleep(0.1)
        raise ReleaseError("api %s failed its health check: %s" % (expected_version, last))
    finally:
        proc.kill()
        proc.wait()


def switch(link, release):
    """Point one node's live link at releases/<release> with a single atomic rename."""
    folder = os.path.dirname(link)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, ".current-%d" % os.getpid())
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    os.symlink(os.path.relpath(path("releases", release), folder), tmp)
    os.replace(tmp, link)


def activate(release, nodes):
    # every node passed its health check before the first switch, so a deploy that fails
    # never leaves a node on the new release; only a kill can stop it between two switches
    for _, _, link in nodes:
        switch(link, release)
    record_live(release)


def live_release(nodes=None):
    """The release every listed node runs, or None (no node yet, or a mixed fleet)."""
    found = {node_release(link) for _, _, link in (nodes or fleet())}
    return found.pop() if len(found) == 1 else None


def check_on_every_node(release_dir, version, nodes):
    for name, env, _ in nodes:
        try:
            health_check(os.path.join(release_dir, "api"), version, env)
        except ReleaseError as exc:
            raise ReleaseError("%s%s" % ("node %s: " % name if name else "", exc))


def read_history():
    try:
        with open(path("history.json")) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return []


def record_live(release):
    entries = read_history()
    if not entries or entries[-1] != release:
        write_json_atomic(path("history.json"), entries + [release])


def cmd_deploy(manifest_path):
    manifest = load_manifest(manifest_path)
    os.makedirs(ROOT, exist_ok=True)
    clean_leftovers()
    nodes = fleet()
    live = live_release(nodes)
    if live:
        record_live(live)  # a deploy killed after activation may not have recorded it
    verify_artifacts(manifest)
    final = stage_release(manifest)
    run_migrations(os.path.join(final, "migrate"))
    check_on_every_node(final, manifest["services"]["api"]["version"], nodes)
    activate(manifest["release"], nodes)
    print("deployed " + manifest["release"])


# ---------------------------------------------------------------- rollback, status

def cmd_rollback():
    nodes = fleet()
    live = live_release(nodes)
    entries = read_history()
    if live is None or live not in entries:
        raise ReleaseError("no release is live on every node")
    index = len(entries) - 1 - entries[::-1].index(live)
    target = next((r for r in reversed(entries[:index]) if r != live), None)
    if target is None or not os.path.isdir(path("releases", target)):
        raise ReleaseError("no earlier release to roll back to")
    with open(path("releases", target, ".manifest.json")) as fh:
        manifest = json.load(fh)
    # no down migrations: the data written by the newer release stays, the older api reads it
    check_on_every_node(path("releases", target), manifest["services"]["api"]["version"], nodes)
    activate(target, nodes)
    print("rolled back to " + target)


def cmd_status():
    nodes = fleet()
    release = live_release(nodes)
    services = {}
    if release:
        for service in SERVICES:
            services[service] = read_version(path("releases", release, service))
    out = {"release": release, "services": services}
    if nodes[0][0] is not None:
        out["nodes"] = {name: node_release(link) for name, _, link in nodes}
    print(json.dumps(out))


# ---------------------------------------------------------------- serve

HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade",
               "te", "trailer", "content-length", "server", "date", "host"}
DRAIN_TIMEOUT = 120.0


class Backend:
    """One api process of one release, and the requests it is answering."""

    def __init__(self, release, env):
        self.release = release
        self.inflight = 0
        api_dir = path("releases", release, "api")
        version = read_version(api_dir)
        self.port = free_port()
        self.proc = subprocess.Popen([sys.executable, "-m", "api", "--db", path("data", "app.db"),
                                      "--port", str(self.port)], cwd=api_dir,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     preexec_fn=_die_with_parent, env=dict(os.environ, **env))
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % self.port, timeout=2) as res:
                    if res.status == 200 and json.loads(res.read() or b"{}").get("version") == version:
                        return
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.stop()
        raise ReleaseError("api of %s did not become healthy" % release)

    def stop(self):
        with contextlib.suppress(OSError):
            self.proc.kill()
        self.proc.wait()


def cmd_serve(port, node=None):
    nodes = fleet()
    if node is None:
        if nodes[0][0] is not None:
            raise ReleaseError("with a fleet, serve needs a node name")
        env, link = {}, nodes[0][2]
    else:
        match = [(e, l) for n, e, l in nodes if n == node]
        if not match:
            raise ReleaseError("node %s is not in fleet.json" % node)
        env, link = match[0]
    lock = threading.Lock()
    state = {"backend": None}

    class Proxy(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def forward(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            with lock:
                backend = state["backend"]
                if backend is not None:
                    backend.inflight += 1
            if backend is None:
                data = json.dumps({"error": "no live release"}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            try:
                conn = http.client.HTTPConnection("127.0.0.1", backend.port, timeout=DRAIN_TIMEOUT)
                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
                conn.request(self.command, self.path, body=body, headers=headers)
                res = conn.getresponse()
                data = res.read()
                conn.close()
            finally:
                with lock:
                    backend.inflight -= 1
            self.send_response(res.status)
            for key, value in res.getheaders():
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = forward

    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("127.0.0.1", int(port)), Proxy)
    stopping = threading.Event()

    def retire(old):
        deadline = time.monotonic() + DRAIN_TIMEOUT
        while time.monotonic() < deadline:
            with lock:
                if old.inflight == 0:
                    break
            time.sleep(0.02)
        old.stop()

    def follow():
        while not stopping.is_set():
            release = node_release(link)
            current = state["backend"]
            if release and os.path.isdir(path("releases", release)) and (
                    current is None or current.release != release):
                try:
                    new = Backend(release, env)
                except (ReleaseError, OSError):
                    new = None
                if new is not None:
                    with lock:
                        old, state["backend"] = state["backend"], new
                    if old is not None:
                        threading.Thread(target=retire, args=(old,), daemon=True).start()
            stopping.wait(0.1)
        with lock:
            backend = state["backend"]
        if backend is not None:
            retire(backend)

    def terminate(signum, frame):
        stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    follower = threading.Thread(target=follow)
    follower.start()
    try:
        server.serve_forever()
    finally:
        stopping.set()
        follower.join()
        server.server_close()


def main(argv):
    commands = {"next-version": (cmd_next_version, 1), "versions": (cmd_versions, 1),
                "build": (cmd_build, 1), "deploy": (cmd_deploy, 1),
                "rollback": (cmd_rollback, 0), "status": (cmd_status, 0), "serve": (cmd_serve, 1)}
    if len(argv) < 2 or argv[1] not in commands or not (
            commands[argv[1]][1] <= len(argv) - 2 <= commands[argv[1]][1] + (argv[1] == "serve")):
        print(__doc__, file=sys.stderr)
        return 2
    func, _ = commands[argv[1]]
    try:
        func(*argv[2:])
    except (ReleaseError, subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        print("release: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
