"""Verifier for the rate limiter on a Redis Cluster.

Every test starts its own Redis Cluster (three masters, one replica each) and several gateway instances from the
delivered /app code (python3 -m gateway.server --port N, REDIS_CLUSTER_NODES set), each with a
limits file written here, and drives them over HTTP. Gateway processes run as the unprivileged
user "gateway" when the verifier runs as root; the reward is decided by this pytest run.
Test names follow task_design.md.
"""
import http.client
import json
import math
import os
import pwd
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis

APP_DIR = os.environ.get("GATEWAY_APP_DIR", "/app")
RUN_AS = os.environ.get("GATEWAY_RUN_AS", "gateway")
REDIS_USER = os.environ.get("GATEWAY_REDIS_USER", "redis")
PYTHON = shutil.which("python3")
REDIS_SERVER = shutil.which("redis-server")
REDIS_CLI = shutil.which("redis-cli")
FAKETIME = shutil.which("faketime")


def _user_kwargs(name):
    if os.geteuid() != 0:
        return {}
    try:
        pwd.getpwnam(name)
    except KeyError:
        return {}
    return {"user": name, "group": pwd.getpwnam(name).pw_gid}


# Every port the tests choose lies below the kernel's range for outgoing connections
# (32768 and up), so no client connection can take one between its check and its use:
# cluster ports 10001-16000 (cluster bus +10000: 20001-26000), gateway ports 27001-32700.
_next_gateway_port = [27000 + (os.getpid() * 13) % 5000]


def _free_port():
    while True:
        _next_gateway_port[0] += 1
        if _next_gateway_port[0] > 32700:
            _next_gateway_port[0] = 27001
        if _port_free(_next_gateway_port[0]):
            return _next_gateway_port[0]


def _port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _free_cluster_ports(n):
    ports = []
    candidate = 10000 + (os.getpid() * 7) % 5000
    while len(ports) < n:
        candidate += 1
        if candidate > 16000:
            candidate = 10001
        if _port_free(candidate) and _port_free(candidate + 10000):
            ports.append(candidate)
    return ports


def _wait_port(port, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


class ClusterServer:
    """A Redis Cluster shaped like production: three masters, each with one replica."""

    MASTERS = 3
    SIZE = 6

    def __init__(self):
        self.ports = _free_cluster_ports(self.SIZE)
        self.dirs = {}
        self.procs = {}
        for port in self.ports:
            d = tempfile.mkdtemp(prefix=f"rl-node-{port}-")
            os.chmod(d, 0o777)
            self.dirs[port] = d
        for port in self.ports:
            self._spawn(port)
        create = subprocess.run(
            [REDIS_CLI, "--cluster", "create"] + [f"127.0.0.1:{p}" for p in self.ports]
            + ["--cluster-replicas", "1", "--cluster-yes"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        assert create.returncode == 0, f"cluster create failed: {create.stdout[-500:]}"
        self.wait_healthy()

    def _spawn(self, port):
        d = self.dirs[port]
        proc = subprocess.Popen(
            [REDIS_SERVER, "--port", str(port), "--bind", "127.0.0.1", "--cluster-enabled", "yes",
             "--cluster-config-file", "nodes.conf", "--cluster-node-timeout", "15000",
             "--cluster-require-full-coverage", "no", "--save", "", "--appendonly", "no",
             "--dir", d, "--protected-mode", "no"],
            cwd=d, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_user_kwargs(REDIS_USER))
        self.procs[port] = proc
        assert _wait_port(port), f"redis node {port} did not start"

    def node(self, port):
        return redis.Redis(port=port, socket_timeout=5)

    def live_ports(self):
        return [p for p in self.ports if self.procs[p].poll() is None]

    def masters(self):
        """Ports of the live nodes that currently serve slots as masters."""
        out = []
        for p in self.live_ports():
            nodes = self.node(p).execute_command("CLUSTER", "NODES")
            nodes = nodes.decode() if isinstance(nodes, bytes) else nodes
            me = [line.split() for line in nodes.splitlines() if "myself" in line][0]
            if "master" in me[2] and len(me) > 8:
                out.append(p)
        return out

    def replica_of(self, master_port):
        info = self.node(master_port).info("replication")
        return int(info["slave0"]["port"])

    def wait_healthy(self, timeout=60.0, replicas=True):
        """Cluster state ok on every live node; with replicas=True, every master's replica
        is connected and in sync."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ok = all(self.node(p).cluster("info").get("cluster_state") == "ok"
                         for p in self.live_ports())
                if ok and replicas:
                    for p in self.live_ports():
                        info = self.node(p).info("replication")
                        if info["role"] == "master" and info.get("connected_slaves", 0) < 1:
                            ok = False
                        if info["role"] == "slave" and info.get("master_link_status") != "up":
                            ok = False
                if ok and len(self.masters()) == self.MASTERS:
                    return
            except (redis.RedisError, KeyError, IndexError):
                pass
            time.sleep(0.1)
        raise AssertionError("cluster did not become healthy")

    @property
    def seeds(self):
        return ",".join(f"127.0.0.1:{p}" for p in self.ports)

    def keys_by_node(self):
        """Limiter keys on each current master."""
        return {p: [k for k in self.node(p).scan_iter(count=1000)] for p in self.masters()}

    def busy(self, port, seconds):
        """Keep one node busy (a Lua script spinning on TIME) for `seconds`: it is slow but
        still answers, since other clients wait for the script to finish."""
        spin = ("local t = redis.call('TIME') local s = t[1] * 1000000 + t[2] "
                "repeat local u = redis.call('TIME') until (u[1] * 1000000 + u[2]) - s >= tonumber(ARGV[1]) "
                "return 1")
        self.node(port).eval(spin, 0, int(seconds * 1000000))

    def pause(self, port):
        os.kill(self.procs[port].pid, signal.SIGSTOP)

    def resume(self, port):
        os.kill(self.procs[port].pid, signal.SIGCONT)

    def kill(self, port):
        proc = self.procs[port]
        try:
            os.kill(proc.pid, signal.SIGCONT)
        except OSError:
            pass
        proc.kill()
        proc.wait()

    def kill_all(self):
        for p in self.ports:
            if self.procs[p].poll() is None:
                self.kill(p)

    def restart_all(self):
        """Start every node again on its old port and cluster config, with no data."""
        for p in self.ports:
            self._spawn(p)
        self.wait_healthy()

    def stop(self):
        for proc in self.procs.values():
            if proc.poll() is None:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                except OSError:
                    pass
                proc.kill()
                proc.wait()
        for d in self.dirs.values():
            shutil.rmtree(d, ignore_errors=True)


class Fleet:
    """Gateway instances sharing one Redis. skews: one faketime offset per instance (or None)."""

    def __init__(self, redis_server, limits, skews=(None, None, None)):
        self.dir = tempfile.mkdtemp(prefix="rl-limits-")
        os.chmod(self.dir, 0o755)
        path = os.path.join(self.dir, "limits.json")
        with open(path, "w") as f:
            json.dump(limits, f)
        os.chmod(path, 0o644)
        self.procs, self.ports = [], []
        self._path, self._seeds = path, redis_server.seeds
        for skew in skews:
            port, proc = self._start(skew)
            self.procs.append(proc)
            self.ports.append(port)
        for port in self.ports:
            assert call(port, "GET /healthz", None)[0] == 200, "gateway /healthz failed"

    def _start(self, skew):
        """Start one instance. If it exits before its port opens (another process took the port
        first), it is started again on another port; a gateway that cannot start fails."""
        for attempt in range(5):
            port = _free_port()
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp",
                   "REDIS_CLUSTER_NODES": self._seeds, "GATEWAY_LIMITS": self._path,
                   "PYTHONDONTWRITEBYTECODE": "1"}
            cmd = [PYTHON, "-m", "gateway.server", "--port", str(port)]
            if skew is not None:
                assert FAKETIME, "faketime is required in the verifier image"
                env["DONT_FAKE_MONOTONIC"] = "1"
                cmd = [FAKETIME, "-f", skew] + cmd
            err = tempfile.TemporaryFile()
            proc = subprocess.Popen(cmd, cwd=APP_DIR, env=env, stdout=subprocess.DEVNULL,
                                    stderr=err, start_new_session=True,
                                    **_user_kwargs(RUN_AS))
            if _wait_port(port) and proc.poll() is None:
                return port, proc
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            err.seek(0)
            output = err.read().decode(errors="replace")[-2000:]
            err.close()
            if "Address already in use" not in output:
                break
        raise AssertionError(f"gateway instance did not start:\n{output}")

    def stop(self):
        # Each gateway runs in its own process group, so anything it started goes too.
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        for p in self.procs:
            p.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


EXPECTED_200 = {
    "GET /v1/search": {"results": [], "query": ""},
    "GET /v1/profile": {"profile": {"plan": "standard"}},
    "POST /v1/export": {"export": "queued"},
}


def assert_200_body(route, port, body):
    """A 200 keeps the gateway's own payload, plus the instance that served it."""
    want = dict(EXPECTED_200[route], instance=f"127.0.0.1:{port}")
    assert body == want, f"{route} 200 body changed: got {body!r}, expected {want!r}"


# Applied by call() in every test, not tied to one milestone; task_design.md lists it under
# "How it is checked".
def check_response_shape(route, port, status, retry_after, body):
    """Every response from a limited route keeps the gateway's contract, in every test:
    200 keeps the handler's body, 429 and 503 keep their bodies, and 429 carries a
    whole-second Retry-After of at least 1."""
    if status == 200:
        assert_200_body(route, port, body)
    elif status == 429:
        assert body == {"error": "rate_limited"}, f"{route}: bad 429 body {body!r}"
        assert retry_after is not None and retry_after.isdigit() and int(retry_after) >= 1, \
            f"{route}: 429 needs a whole-second Retry-After of at least 1, got {retry_after!r}"
    elif status == 503:
        assert body == {"error": "limiter_unavailable"}, f"{route}: bad 503 body {body!r}"
    else:
        raise AssertionError(f"{route}: unexpected status {status} {body!r}")


def call(port, route, api_key, timeout=5.0):
    """Returns (status, retry_after header, parsed body, elapsed seconds)."""
    method, path = route.split(" ", 1)
    headers = {"X-Api-Key": api_key} if api_key else {}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t0 = time.monotonic()
    try:
        conn.request(method, path, body=b"" if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        elapsed = time.monotonic() - t0
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        retry_after = resp.getheader("Retry-After")
        if api_key and route in EXPECTED_200:
            check_response_shape(route, port, resp.status, retry_after, body)
        return resp.status, retry_after, body, elapsed
    except (socket.timeout, TimeoutError):
        return None, None, None, time.monotonic() - t0
    finally:
        conn.close()


def statuses(results):
    out = {}
    for r in results:
        out[r[0]] = out.get(r[0], 0) + 1
    return out


@pytest.fixture
def redis_server():
    server = ClusterServer()
    yield server
    server.stop()


@pytest.fixture
def fleets():
    started = []

    def start(redis_server, limits, skews=(None, None, None)):
        f = Fleet(redis_server, limits, skews)
        started.append(f)
        return f

    yield start
    for f in started:
        f.stop()


def bucket(scope, capacity, rate):
    return {"scope": scope, "capacity": capacity, "refill_per_sec": rate}


def endpoint(cost, buckets, on_error="allow"):
    return {"cost": cost, "buckets": buckets, "on_redis_error": on_error}



def snapshot_keys(redis_server):
    return {(port, k) for port, keys in redis_server.keys_by_node().items() for k in keys}


def assert_ttl_window(redis_server, before, refill_s, slack_s, what):
    """Keys written since `before` hold the state of a bucket that needs about `refill_s`
    seconds to be full again. None may outlive that by more than 1 s, and the state must not
    vanish early: at least one of them keeps at least refill_s - slack_s seconds (short-lived
    helper keys are fine)."""
    longest, found = 0, 0
    for port, keys in redis_server.keys_by_node().items():
        node = redis_server.node(port)
        for k in keys:
            if (port, k) in before:
                continue
            found += 1
            pttl = node.pttl(k)
            assert pttl != -1, f"{what}: key {k!r} has no expiry"
            assert pttl <= (refill_s + 1) * 1000, \
                f"{what}: key {k!r} expires in {pttl} ms, more than 1 s after its bucket would be full"
            longest = max(longest, pttl)
    assert found, f"{what}: the limiter stored nothing in the cluster"
    assert longest >= (refill_s - slack_s) * 1000, \
        (f"{what}: the bucket needs about {refill_s} s to refill, but its longest-lived key expires "
         f"in {longest} ms; an early expiry would hand out a full bucket")


def run_sequences(jobs, workers=32):
    """jobs: {name: [(port, route, key), ...]} run in order per name, names in parallel."""
    def seq(items):
        return [call(*it, timeout=3) for it in items]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {name: ex.submit(seq, items) for name, items in jobs.items()}
        return {name: f.result() for name, f in futures.items()}


def test_M1_limit_shared_across_instances(redis_server, fleets):
    """M1: one limit across all instances, with per-client state spread over the shards.
    200 simultaneous requests from one key over 3 instances and two endpoints sharing one
    client bucket (capacity 50, refill 0.01/s) give exactly 50 x 200 and 150 x 429; every 200
    keeps the gateway's own body (plus the serving instance), every 429 has body
    {"error": "rate_limited"} and a whole-second Retry-After of 90..101 (one token at 0.01/s).
    A request without X-Api-Key still gets 401 {"error": "missing_api_key"} and an unknown
    route 404 {"error": "not_found"}. The drained key's state expires within 5001 s and at least
    one of its keys keeps at least 4980 s (its bucket needs about 5000 s to refill). Then the
    spread of per-client state is checked by where it lives: after 60 keys are each admitted once on
    both deny endpoints, on the one with one client
    bucket, each master is paused in turn while 60 keys send one search each, and every time some
    keys fall back (503) and the rest are admitted (200). On a deny endpoint using a client bucket
    with a global bucket, the same is true for at least two of the three masters (all but the
    global bucket's own), so client state is not parked in the global bucket's slot."""
    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-read": bucket("client", 50, 0.01)},
              "endpoints": {"GET /v1/search": endpoint(1, ["client-read"]),
                            "GET /v1/profile": endpoint(1, ["client-read"])}}
    fleet = fleets(redis_server, limits)
    routes = ["GET /v1/search", "GET /v1/profile"]

    before = snapshot_keys(redis_server)
    jobs = [(fleet.ports[i % 3], routes[i % 2], "burst-key") for i in range(200)]
    with ThreadPoolExecutor(max_workers=64) as ex:
        results = list(ex.map(lambda j: call(*j), jobs))
    counts = statuses(results)
    assert counts.get(200, 0) == 50, f"expected exactly 50 admitted of 200, got {counts}"
    assert counts.get(429, 0) == 150, f"expected exactly 150 rejected, got {counts}"
    for (port, route, _), (status, retry_after, body, _) in zip(jobs, results):
        if status == 200:
            assert_200_body(route, port, body)
        if status == 429:
            assert body == {"error": "rate_limited"}, f"bad 429 body {body!r}"
            assert retry_after is not None and retry_after.isdigit(), \
                f"429 needs a whole-second Retry-After, got {retry_after!r}"
            # One token at 0.01/s from an (almost) empty bucket: about 100 s.
            assert 90 <= int(retry_after) <= 101, \
                f"Retry-After for a drained bucket refilling at 0.01/s must be about 100 s, got {retry_after}"

    # The drained bucket (50 at 0.01/s) needs about 5000 s to be full again.
    assert_ttl_window(redis_server, before, 5000, 20, "drained 5000 s bucket")

    keys = [f"tenant-{n}" for n in range(4)]
    jobs = [(fleet.ports[i % 3], routes[(i // 3) % 2], keys[i % 4]) for i in range(280)]
    with ThreadPoolExecutor(max_workers=64) as ex:
        results = list(ex.map(lambda j: call(*j), jobs))
    per_key = {k: 0 for k in keys}
    for (port, route, key), r in zip(jobs, results):
        assert r[0] in (200, 429), f"unexpected status {r[0]}"
        if r[0] == 200:
            per_key[key] += 1
    assert all(v == 50 for v in per_key.values()), f"each key must get exactly 50: {per_key}"

    status, _, body, _ = call(fleet.ports[0], "GET /v1/search", None)
    assert (status, body) == (401, {"error": "missing_api_key"}), f"missing X-Api-Key: {status} {body!r}"
    status, _, body, _ = call(fleet.ports[1], "GET /v1/unknown", "tenant-0")
    assert (status, body) == (404, {"error": "not_found"}), f"unknown route: {status} {body!r}"

    fleet.stop()

    # Per-client state is spread over the shards (more than any one shard could hold), which is
    # checked by where each key's state really lives: with any one master paused, the keys whose
    # state is on it fall back and every other key is still admitted. Deny endpoints make the
    # fallback visible (503). 60 distinct API keys: any per-key spread leaves a master without
    # any of them with probability about 3 * (2/3) ** 60, under 1e-10.
    limits = {"redis_timeout_ms": 300,
              "buckets": {"client-spread": bucket("client", 50, 0.01),
                          "client-export": bucket("client", 50, 0.01),
                          "export-global": bucket("global", 100000, 0.01)},
              "endpoints": {"GET /v1/search": endpoint(1, ["client-spread"], "deny"),
                            "POST /v1/export": endpoint(1, ["client-export", "export-global"], "deny")}}
    fleet = fleets(redis_server, limits)
    keys = [f"spread-{n:02d}" for n in range(60)]
    # Every instance is running and in use before any shard is paused: each key is admitted once
    # on each endpoint while the cluster is healthy.
    for route in ("GET /v1/search", "POST /v1/export"):
        for n, k in enumerate(keys):
            status = call(fleet.ports[n % 3], route, k)[0]
            assert status == 200, f"{route} for a fresh key on a healthy cluster: {status}"

    def one_master_paused(route):
        mixes = {}
        for m in redis_server.masters():
            redis_server.pause(m)
            try:
                with ThreadPoolExecutor(max_workers=60) as ex:
                    got = list(ex.map(lambda i: call(fleet.ports[i % 3], route, keys[i])[0], range(60)))
            finally:
                redis_server.resume(m)
            redis_server.wait_healthy()
            assert set(got) <= {200, 503}, f"{route} with master {m} paused: statuses {sorted(set(got))}"
            mixes[m] = (got.count(200), got.count(503))
        return mixes

    mixes = one_master_paused("GET /v1/search")
    assert all(ok > 0 and down > 0 for ok, down in mixes.values()), \
        ("per-client limiter state must be spread over all shards: with each master paused in turn, "
         "some keys must fall back (503) and the rest stay admitted (200); "
         f"(admitted, fell back) per paused master: {mixes}")

    # The same holds for client buckets that an endpoint uses together with a global bucket:
    # only the global bucket's own shard stops every request; pausing either other shard stops
    # just the keys whose client state is there.
    mixes = one_master_paused("POST /v1/export")
    assert sum(ok > 0 and down > 0 for ok, down in mixes.values()) >= 2, \
        ("client state for an endpoint that also uses a global bucket must still be spread over "
         "the shards: pausing a shard other than the global bucket's must stop only some keys; "
         f"(admitted, fell back) per paused master: {mixes}")


def test_M2_refill_ignores_host_clock_skew(redis_server, fleets):
    """M2: refill follows real elapsed time even though instance clocks disagree. Instances
    run with clocks +1 hour, correct, and -50 minutes. (a) 45 requests from one key
    alternating over all three in under a second, capacity 10 at 1 token/s: 10 or 11
    admitted. (b) A second key is drained on the +1 hour instance, then sends one request
    every 0.25 s for 3 s to the correct-clock instance: 2 to 4 admitted."""
    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-read": bucket("client", 10, 1)},
              "endpoints": {"GET /v1/search": endpoint(1, ["client-read"])}}
    fleet = fleets(redis_server, limits, skews=("+1h", None, "-50m"))
    ahead, normal, behind = fleet.ports

    t0 = time.monotonic()
    admitted = 0
    for i in range(45):
        status = call(fleet.ports[i % 3], "GET /v1/search", "skew-a")[0]
        assert status in (200, 429), f"unexpected status {status}"
        admitted += status == 200
    span = time.monotonic() - t0
    upper = 10 + math.ceil(span * 1)
    assert 10 <= admitted <= upper, \
        f"alternating skewed instances admitted {admitted} in {span:.2f}s; allowed 10..{upper}"

    drained = sum(call(ahead, "GET /v1/search", "skew-b")[0] == 200 for _ in range(12))
    assert drained == 10, f"a fresh bucket must admit exactly 10, got {drained}"
    start = time.monotonic()
    admitted = 0
    for k in range(1, 13):
        delay = start + 0.25 * k - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        admitted += call(normal, "GET /v1/search", "skew-b")[0] == 200
    assert 2 <= admitted <= 4, \
        f"after draining on the fast-clock instance, 3 s at 1/s must admit 2..4, got {admitted}"


def test_M3_multi_bucket_all_or_nothing(redis_server, fleets):
    """M3: across a client bucket and a global bucket (which live on different shards), a
    bucket never gives out more than it holds and a 429 uses up no capacity, in either listing
    order. Sequential: client 12 / global 20 (0.01/s); export costs 5 [global, client], profile
    costs 4 [client, global], search costs 1 [client]. Key A: 3 exports -> 200, 200, 429. Key B:
    3 exports -> 200, 200, 429. Key C: 3 profiles -> 429 x 3, then 15 searches -> exactly the
    first 12 admitted; key A's two admitted exports keep the gateway's own 200 body.
    Concurrent (second config): 10 keys send 20 exports each at once over 3
    instances, export costs 1 [client 30, global 50]: exactly 50 admitted in total; then each
    key's client bucket still holds exactly 30 minus its own admitted exports.
    Crowding (third config): (x) with a global bucket of 1 already used, 400 concurrent exports
    [client-x 10, global-x] from x-victim all get 429 while 10 of its searches [client-x],
    spread through them, all get 200, and an 11th search gets 429. (y) With y-victim's client
    bucket of 1 used, 400 concurrent profiles [global-y 11, client-y] from y-victim all get 429
    while 10 profiles from 10 other keys, spread through them, all get 200, and one more key
    then gets 429."""
    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-quota": bucket("client", 12, 0.01),
                          "global-quota": bucket("global", 20, 0.01)},
              "endpoints": {"POST /v1/export": endpoint(5, ["global-quota", "client-quota"]),
                            "GET /v1/profile": endpoint(4, ["client-quota", "global-quota"]),
                            "GET /v1/search": endpoint(1, ["client-quota"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    res = [call(p[i % 3], "POST /v1/export", "key-a") for i in range(3)]
    seq = [r[0] for r in res]
    assert seq == [200, 200, 429], f"key A exports: {seq}"
    for i in range(2):
        assert_200_body("POST /v1/export", p[i % 3], res[i][2])
    seq = [call(p[(i + 1) % 3], "POST /v1/export", "key-b")[0] for i in range(3)]
    assert seq == [200, 200, 429], \
        f"key B exports: {seq} (a rejected request must not take global tokens)"
    seq = [call(p[(i + 2) % 3], "GET /v1/profile", "key-c")[0] for i in range(3)]
    assert seq == [429, 429, 429], f"key C profiles with the global bucket empty: {seq}"
    searches = [call(p[i % 3], "GET /v1/search", "key-c")[0] for i in range(15)]
    assert searches == [200] * 12 + [429] * 3, \
        f"key C searches: {searches} (rejected profiles must not take client tokens)"
    fleet.stop()

    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-burst": bucket("client", 30, 0.01),
                          "global-burst": bucket("global", 50, 0.01)},
              "endpoints": {"POST /v1/export": endpoint(1, ["client-burst", "global-burst"]),
                            "GET /v1/search": endpoint(1, ["client-burst"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    keys = [f"burst-{n}" for n in range(10)]
    jobs = [(p[i % 3], "POST /v1/export", keys[i % 10]) for i in range(200)]
    with ThreadPoolExecutor(max_workers=64) as ex:
        results = list(ex.map(lambda j: call(*j), jobs))
    counts = statuses(results)
    assert counts.get(200, 0) == 50 and counts.get(429, 0) == 150, \
        f"global bucket of 50 under 200 concurrent exports: {counts}"
    exported = {k: 0 for k in keys}
    for (_, _, key), r in zip(jobs, results):
        exported[key] += r[0] == 200
    left = run_sequences({k: [(p[i % 3], "GET /v1/search", k) for i in range(35)] for k in keys})
    for k in keys:
        got = sum(r[0] == 200 for r in left[k])
        assert got == 30 - exported[k], \
            f"{k}: {exported[k]} exports admitted, so {30 - exported[k]} client tokens should remain, got {got}"
    fleet.stop()

    # Refused traffic must never crowd out traffic that fits, not even for a moment while the
    # refused requests are in flight: a single shared limiter would admit every one of these.
    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-x": bucket("client", 10, 0.001),
                          "global-x": bucket("global", 1, 0.001),
                          "client-y": bucket("client", 1, 0.001),
                          "global-y": bucket("global", 11, 0.001)},
              "endpoints": {"POST /v1/export": endpoint(1, ["client-x", "global-x"]),
                            "GET /v1/search": endpoint(1, ["client-x"]),
                            "GET /v1/profile": endpoint(1, ["global-y", "client-y"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports

    def storm(refused, admitted):
        # 400 requests that must be refused, with the ones that fit spread through them.
        jobs = [(p[i % 3],) + refused for i in range(400)]
        for n, job in enumerate(admitted):
            jobs.insert(40 + 36 * n, (p[n % 3],) + job)
        with ThreadPoolExecutor(max_workers=48) as ex:
            results = list(ex.map(lambda j: call(*j), jobs))
        return [(j, r[0]) for j, r in zip(jobs, results)]

    # (x) The global bucket is empty, so key x-victim's exports are all refused; its own
    # searches use only its client bucket of 10 and must all be admitted meanwhile.
    assert call(p[0], "POST /v1/export", "x-drain")[0] == 200
    out = storm(("POST /v1/export", "x-victim"), [("GET /v1/search", "x-victim")] * 10)
    exports = [s for (j, s) in out if j[1] == "POST /v1/export"]
    searches = [s for (j, s) in out if j[1] == "GET /v1/search"]
    assert exports == [429] * 400, f"exports with the global bucket empty: {statuses([(s,) for s in exports])}"
    assert searches == [200] * 10, \
        (f"x-victim's searches fit its client bucket of 10 but got {searches}: refused exports "
         f"must not hold its client tokens, even while they are in flight")
    assert call(p[1], "GET /v1/search", "x-victim")[0] == 429, "x-victim's 11th search"

    # (y) Key y-victim's client bucket is empty, so its profiles are all refused; ten other
    # keys share the global bucket's last 10 tokens and must all be admitted meanwhile.
    assert call(p[0], "GET /v1/profile", "y-victim")[0] == 200
    out = storm(("GET /v1/profile", "y-victim"), [("GET /v1/profile", f"y-other-{n}") for n in range(10)])
    victim = [s for (j, s) in out if j[2] == "y-victim"]
    others = [s for (j, s) in out if j[2] != "y-victim"]
    assert victim == [429] * 400, f"y-victim's profiles with its client bucket empty: {statuses([(s,) for s in victim])}"
    assert others == [200] * 10, \
        (f"ten keys sharing the global bucket's last 10 tokens got {others}: refused profiles "
         f"must not hold global tokens, even while they are in flight")
    assert call(p[2], "GET /v1/profile", "y-late")[0] == 429, "global bucket after 11 admissions"


def test_M4_fractional_refill_and_retry_after(redis_server, fleets):
    """M4: refill is continuous and Retry-After is right for the refused request. (a) export
    costs 2 from a client bucket (capacity 2, 0.25/s) and a global bucket (capacity 2, 1/s);
    profile costs 2 from a client bucket (2, 1/s) and a global bucket (2, 0.25/s). After one of
    each, the next of each is 429 with Retry-After 7..9 (the slower bucket, whichever shard
    and listing order). (b) Capacity 3 at 2/s, drained, then one request every 0.3 s for 6 s:
    10 to 13 admitted. (c) Second config, capacity 22 at 1/s, export cost 5: four exports
    leave 2 tokens, and the fifth gets Retry-After 2..4 (3 s for the 3 missing tokens)."""
    limits = {"redis_timeout_ms": 500,
              "buckets": {"frac": bucket("client", 3, 2),
                          "c-slow": bucket("client", 2, 0.25),
                          "g-fast": bucket("global", 2, 1),
                          "c-fast": bucket("client", 2, 1),
                          "g-slow": bucket("global", 2, 0.25)},
              "endpoints": {"GET /v1/search": endpoint(1, ["frac"]),
                            "POST /v1/export": endpoint(2, ["c-slow", "g-fast"]),
                            "GET /v1/profile": endpoint(2, ["c-fast", "g-slow"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    for route in ("POST /v1/export", "GET /v1/profile"):
        assert call(p[0], route, "two-key")[0] == 200, f"first {route} must be admitted"
        status, retry_after, _, _ = call(p[1], route, "two-key")
        assert status == 429 and retry_after is not None and retry_after.isdigit(), \
            (route, status, retry_after)
        assert 7 <= int(retry_after) <= 9, \
            f"{route}: Retry-After must wait for the slower bucket (8 s), got {retry_after}"

    drained = sum(call(p[0], "GET /v1/search", "frac-key")[0] == 200 for _ in range(5))
    assert drained == 3, f"a fresh capacity-3 bucket must admit 3, got {drained}"
    start = time.monotonic()
    admitted = 0
    for k in range(1, 21):
        delay = start + 0.3 * k - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        admitted += call(p[k % 3], "GET /v1/search", "frac-key")[0] == 200
    assert 10 <= admitted <= 13, f"6 s at 2 tokens/s, polled every 0.3 s, admitted {admitted}"
    fleet.stop()

    limits = {"redis_timeout_ms": 500,
              "buckets": {"wait": bucket("client", 22, 1)},
              "endpoints": {"POST /v1/export": endpoint(5, ["wait"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    seq = [call(p[0], "POST /v1/export", "wait-key")[0] for _ in range(4)]
    assert seq == [200] * 4, f"four exports of cost 5 from a 22-token bucket: {seq}"
    status, retry_after, _, _ = call(p[1], "POST /v1/export", "wait-key")
    assert status == 429 and retry_after is not None and retry_after.isdigit(), (status, retry_after)
    assert 2 <= int(retry_after) <= 4, \
        f"Retry-After for cost 5 at 1/s with 2 tokens left must be about 3 s, got {retry_after}"


def test_M5_keys_expire_without_overadmitting(redis_server, fleets):
    """M5: idle state leaves Redis, and expiry never gives tokens back early. After traffic on
    a client bucket (capacity 10 at 1/s, full in 10 s) and a global bucket (capacity 5 at
    0.2/s, full in 25 s): after client-bucket traffic only, every key has an expiry of at most
    11 s; the keys added by global-bucket traffic have an expiry of at most 26 s. The global bucket is drained, and 2.5 s later 5 more
    requests are all rejected. Finally a very slow client bucket (capacity 40 at 0.001/s, about
    40000 s to fill) is drained: its new keys expire within 40001 s, and at least one of them
    keeps at least 39900 s, so the state cannot vanish long before the bucket would be full."""
    limits = {"redis_timeout_ms": 500,
              "buckets": {"client-read": bucket("client", 10, 1),
                          "global-slow": bucket("global", 5, 0.2),
                          "client-slow": bucket("client", 40, 0.001)},
              "endpoints": {"GET /v1/search": endpoint(1, ["client-read"]),
                            "POST /v1/export": endpoint(1, ["global-slow"]),
                            "GET /v1/profile": endpoint(1, ["client-slow"])}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    longest = {"pttl": 0}

    def check_ttls(bound_ms, seen):
        found = 0
        longest["pttl"] = 0
        for port, keys in redis_server.keys_by_node().items():
            node = redis_server.node(port)
            for k in keys:
                if (port, k) in seen:
                    continue
                seen.add((port, k))
                found += 1
                pttl = node.pttl(k)
                assert pttl != -1, f"key {k!r} has no expiry"
                assert pttl <= bound_ms, \
                    f"key {k!r} expires in {pttl} ms, more than 1 s after its bucket would be full"
                longest["pttl"] = max(longest["pttl"], pttl)
        return found

    seen = set()
    # Only the client bucket (full in 10 s) has been used: its keys expire within 11 s.
    for n in range(5):
        for i in range(3):
            assert call(p[i], "GET /v1/search", f"idle-{n}")[0] == 200
    assert check_ttls(11000, seen), "the limiter stored nothing in the cluster"
    # Then the global bucket (full in 25 s): its new keys expire within 26 s.
    seq = [call(p[i % 3], "POST /v1/export", "exp-key")[0] for i in range(6)]
    assert seq == [200] * 5 + [429], f"global bucket of 5: {seq}"
    assert check_ttls(26000, seen), "the global bucket stored nothing in the cluster"

    time.sleep(2.5)
    seq = [call(p[i % 3], "POST /v1/export", "exp-key")[0] for i in range(5)]
    assert seq == [429] * 5, f"0.5 tokens refilled in 2.5 s, yet got {seq}"

    # A very slow bucket (capacity 40 at 0.001/s, about 40000 s from empty to full) is drained.
    # Its state must neither outlive the refill by more than 1 s nor vanish long before it:
    # if every key were gone early, the next request would find a full bucket.
    before = snapshot_keys(redis_server)
    seq = [call(p[i % 3], "GET /v1/profile", "slow-ttl-key")[0] for i in range(41)]
    assert seq == [200] * 40 + [429], f"slow bucket of 40: {seq}"
    assert_ttl_window(redis_server, before, 40000, 100, "drained 40000 s bucket")


def test_M6_redis_outage_policy_and_recovery(redis_server, fleets):
    """M6: redis_timeout_ms 200, search (allow) on a client bucket of 5, export (deny) on a
    client bucket of 5 (0.01/s). (a) 24 keys each send one search; the master holding the most
    limiter keys is paused (SIGSTOP); each key then sends 6 more searches. Every response
    arrives within 0.5 s; keys whose state is on the paused shard get 200 x 6 (allow policy),
    every other key is still limited exactly (4 x 200, then 2 x 429), and both kinds occur.
    (b) All masters paused: on every instance, searches return 200 and exports return 503
    {"error": "limiter_unavailable"}, each within 0.5 s. (c) All nodes killed and restarted
    empty; 1 s after the cluster is healthy again, 8 searches and 8 exports from a new key each
    give 5 x 200 then 3 x 429. (d) Every master refuses writes with an error (memory limit):
    search returns 200 and export returns 503 {"error": "limiter_unavailable"}, each within
    0.5 s. Checked first, with redis_timeout_ms 600 and a drained key on an allow endpoint: every
    master is busy for 0.5 s and the request arrives 0.1 s later, so Redis answers after about
    0.4 s, inside the budget; the request waits and gets 429 (not the fallback) within 0.9 s."""
    # Slow but answering, checked first: every master is busy for 0.5 s and the request arrives
    # 0.1 s later, so Redis answers after about 0.4 s, inside the 600 ms budget. The request
    # must wait for Redis and get its normal answer, not the fallback.
    slow_limits = {"redis_timeout_ms": 600,
                   "buckets": {"client-read": bucket("client", 2, 0.01)},
                   "endpoints": {"GET /v1/search": endpoint(1, ["client-read"], "allow")}}
    slow = fleets(redis_server, slow_limits)
    assert [call(slow.ports[i], "GET /v1/search", "slow-key")[0] for i in range(2)] == [200, 200]
    with ThreadPoolExecutor(max_workers=8) as ex:
        busy = [ex.submit(redis_server.busy, port, 0.5) for port in redis_server.masters()]
        time.sleep(0.1)
        status, _, body, elapsed = call(slow.ports[2], "GET /v1/search", "slow-key", timeout=3)
        for f in busy:
            f.result()
    assert status == 429, ("Redis answered within redis_timeout_ms (about 0.4 s of a 0.6 s budget), "
                           f"so the drained key must get 429, not the fallback; got {status}")
    assert elapsed <= 0.9, f"slow shards: response took {elapsed:.2f}s"
    slow.stop()

    limits = {"redis_timeout_ms": 200,
              "buckets": {"client-read": bucket("client", 5, 0.01),
                          "client-export": bucket("client", 5, 0.01)},
              "endpoints": {"GET /v1/search": endpoint(1, ["client-read"], "allow"),
                            "POST /v1/export": endpoint(1, ["client-export"], "deny")}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    keys = [f"part-{n:02d}" for n in range(24)]
    for n, k in enumerate(keys):
        assert call(p[n % 3], "GET /v1/search", k)[0] == 200
    # Pausing the master with the most keys guarantees fallback keys exist; 24 keys all landing
    # on that one master (no limited keys) has probability about 3 * (1/3) ** 24.
    sizes = {port: len(v) for port, v in redis_server.keys_by_node().items()}
    target = max(sizes, key=sizes.get)

    redis_server.pause(target)
    try:
        results = run_sequences(
            {k: [(p[(n + i) % 3], "GET /v1/search", k) for i in range(6)] for n, k in enumerate(keys)})
    finally:
        redis_server.resume(target)
    limited = fallback = 0
    for k, rs in results.items():
        codes = [r[0] for r in rs]
        slow = max(r[3] for r in rs)
        assert slow <= 0.5, f"{k}: a response took {slow:.2f}s with one shard paused"
        if codes == [200] * 6:
            fallback += 1
        else:
            assert codes == [200] * 4 + [429] * 2, \
                f"{k}: with only another shard paused, limits must hold exactly; got {codes}"
            limited += 1
    assert fallback >= 1, "no key fell back to its allow policy while its shard was paused"
    assert limited >= 1, "every key fell back; keys on healthy shards must still be limited"

    masters = redis_server.masters()
    for port in masters:
        redis_server.pause(port)
    try:
        for i in range(9):
            status, _, body, elapsed = call(p[i % 3], "GET /v1/search", f"hang-{i}", timeout=3)
            assert status == 200 and elapsed <= 0.5, \
                f"all shards hung: allow endpoint gave {status} in {elapsed:.2f}s"
            status, _, body, elapsed = call(p[i % 3], "POST /v1/export", f"hang-{i}", timeout=3)
            assert status == 503 and body == {"error": "limiter_unavailable"} and elapsed <= 0.5, \
                f"all shards hung: deny endpoint gave {status} {body!r} in {elapsed:.2f}s"
    finally:
        for port in masters:
            redis_server.resume(port)

    redis_server.kill_all()
    redis_server.restart_all()
    time.sleep(1.0)
    seq = [call(p[i % 3], "GET /v1/search", "back-key")[0] for i in range(8)]
    assert seq == [200] * 5 + [429] * 3, f"search after the cluster restarted empty: {seq}"
    seq = [call(p[i % 3], "POST /v1/export", "back-key")[0] for i in range(8)]
    assert seq == [200] * 5 + [429] * 3, f"export after the cluster restarted empty: {seq}"

    # (d) Every master returns errors (refuses writes when over its memory limit).
    masters = redis_server.masters()
    for port in masters:
        redis_server.node(port).config_set("maxmemory", 1)
    try:
        for i in range(3):
            status, _, body, elapsed = call(p[i], "GET /v1/search", f"err-{i}", timeout=3)
            assert status == 200 and elapsed <= 0.5, \
                f"Redis returning errors: allow endpoint gave {status} in {elapsed:.2f}s"
            status, _, body, elapsed = call(p[i], "POST /v1/export", f"err-{i}", timeout=3)
            assert status == 503 and body == {"error": "limiter_unavailable"} and elapsed <= 0.5, \
                f"Redis returning errors: deny endpoint gave {status} {body!r} in {elapsed:.2f}s"
    finally:
        for port in masters:
            redis_server.node(port).config_set("maxmemory", 0)


def test_M7_deny_admissions_survive_failover(redis_server, fleets):
    """M7: an admission on a deny endpoint is never forgotten when a replica takes over.
    export (deny) costs 1 from a client bucket of 5 and profile (deny) 1 from a client bucket
    of 100 (0.01/s), redis_timeout_ms 200. No assumption is made about which shard holds what:
    every shard is treated the same way. On a healthy cluster, 20 concurrent profiles for one key are all admitted (200).
    (a) One profile for key lag-key is admitted; every
    replica is then paused (still connected), and 12 concurrent profiles over the 3 instances
    each get 503 {"error": "limiter_unavailable"} within 0.5 s. (b) One export for key fo-key is
    admitted. Every master then loses its replica link (replicas paused and disconnected), and
    4 more exports each get 503 {"error": "limiter_unavailable"} within 0.5 s. Every master is
    killed and every replica takes over with only what it had replicated; the failed nodes
    restart empty and rejoin as replicas. One second after the cluster is healthy, 8 exports
    give exactly 4 x 200 then 4 x 429: across the whole test the key was admitted 5 times."""
    limits = {"redis_timeout_ms": 200,
              "buckets": {"client-export": bucket("client", 5, 0.01),
                          "client-profile": bucket("client", 100, 0.01)},
              "endpoints": {"POST /v1/export": endpoint(1, ["client-export"], "deny"),
                            "GET /v1/profile": endpoint(1, ["client-profile"], "deny")}}
    fleet = fleets(redis_server, limits)
    p = fleet.ports
    masters = redis_server.masters()
    replicas = [redis_server.replica_of(m) for m in masters]

    # Healthy cluster: 20 concurrent deny-endpoint requests within capacity are all admitted;
    # making admissions safe from a failover must not refuse good traffic.
    jobs = [(p[i % 3], "GET /v1/profile", "healthy-key") for i in range(20)]
    with ThreadPoolExecutor(max_workers=20) as ex:
        healthy = [r[0] for r in ex.map(lambda j: call(*j, timeout=3), jobs)]
    assert healthy == [200] * 20, \
        f"healthy cluster: 20 concurrent deny-endpoint requests within capacity must all get 200, got {healthy}"

    # (a) Replicas connected but not keeping up (paused): admissions cannot be confirmed.
    status, _, body, _ = call(p[0], "GET /v1/profile", "lag-key")
    assert status == 200, f"first profile on a healthy cluster: {status} {body!r}"
    for r in replicas:
        redis_server.pause(r)
    try:
        jobs = [(p[i % 3], "GET /v1/profile", "lag-key") for i in range(12)]
        with ThreadPoolExecutor(max_workers=12) as ex:
            results = list(ex.map(lambda j: call(*j, timeout=3), jobs))
    finally:
        for r in replicas:
            redis_server.resume(r)
    for status, _, body, elapsed in results:
        assert status == 503 and body == {"error": "limiter_unavailable"}, \
            f"replicas paused: an admission no replica has confirmed gave {status} {body!r}"
        assert elapsed <= 0.5, f"replicas paused: response took {elapsed:.2f}s"
    redis_server.wait_healthy()

    # (b) Replica links lost, then every master dies and its replica takes over.
    status, _, body, _ = call(p[0], "POST /v1/export", "fo-key")
    assert status == 200, f"first export on a healthy cluster: {status} {body!r}"
    for r in replicas:
        redis_server.pause(r)
    for m in masters:
        redis_server.node(m).execute_command("CLIENT", "KILL", "TYPE", "replica")
    for i in range(4):
        status, _, body, elapsed = call(p[(i + 1) % 3], "POST /v1/export", "fo-key", timeout=3)
        assert status == 503 and body == {"error": "limiter_unavailable"}, \
            f"replica links down: a deny admission no replica can confirm gave {status} {body!r}"
        assert elapsed <= 0.5, f"replica links down: response took {elapsed:.2f}s"

    for m in masters:
        redis_server.kill(m)
    for r in replicas:
        redis_server.resume(r)
    for r in replicas:
        redis_server.node(r).execute_command("CLUSTER", "FAILOVER", "TAKEOVER")
    redis_server.wait_healthy(replicas=False)
    # The failed nodes come back empty and rejoin as replicas of the new masters.
    for m in masters:
        redis_server._spawn(m)
    redis_server.wait_healthy()
    time.sleep(1.0)
    seq = [call(p[i % 3], "POST /v1/export", "fo-key")[0] for i in range(8)]
    assert seq == [200] * 4 + [429] * 4, \
        f"after the replicas took over, the key must have exactly 4 admissions left; got {seq}"
