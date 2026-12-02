"""Token-bucket rate limiter with its state in a Redis Cluster, shared by every gateway instance.

Key layout: every client bucket of one API key shares a hash tag ({c:<api key>}), so a
client's buckets live in one slot and per-client state spreads over the shards. Each global
bucket has its own hash tag ({g:<bucket>}). A request touches one "group" per slot: its
client buckets together, then each global bucket.

Redis refuses one script across slots, so a request is decided group by group: each group
is refilled and taken all-or-nothing by a Lua script on its own shard (shard clock via TIME).
A request over several groups first reads every group without writing; if any is short it is
refused there, having taken nothing, with Retry-After the longest wait over every short bucket.
Otherwise the groups are taken in turn; if one has been emptied by a concurrent request in the
meantime, every group already taken gets its cost back and the rest are read for Retry-After.
Nothing is ever taken without a check, so a bucket never gives out more than it holds.
"""
import hashlib
import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as DeadlineExceeded

import redis
from redis.backoff import NoBackoff
from redis.cluster import ClusterNode, RedisCluster
from redis.exceptions import MovedError, NoScriptError, RedisClusterException
from redis.retry import Retry

_REDIS_ERRORS = (redis.RedisError, RedisClusterException, OSError)

BUCKETS_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local n = #KEYS
local mode = ARGV[1]
local cost = tonumber(ARGV[2])
local levels = {}
local wait = 0
local enough = true
for i = 1, n do
  local cap = tonumber(ARGV[1 + 2 * i])
  local rate = tonumber(ARGV[2 + 2 * i])
  local v = redis.call('HMGET', KEYS[i], 'tokens', 'ts')
  local tokens = tonumber(v[1])
  local ts = tonumber(v[2])
  if tokens == nil or ts == nil then
    tokens = cap
    ts = now
  end
  local elapsed = now - ts
  if elapsed < 0 then elapsed = 0 end
  tokens = math.min(cap, tokens + elapsed * rate)
  levels[i] = tokens
  if tokens < cost then
    enough = false
    local w = (cost - tokens) / rate
    if w > wait then wait = w end
  end
end
if mode == 'peek' or (mode == 'take' and not enough) then
  return {enough and 1 or 0, tostring(wait)}
end
for i = 1, n do
  local cap = tonumber(ARGV[1 + 2 * i])
  local rate = tonumber(ARGV[2 + 2 * i])
  local left
  if mode == 'take' then
    left = levels[i] - cost
  else
    left = math.min(cap, levels[i] + cost)
  end
  redis.call('HSET', KEYS[i], 'tokens', tostring(left), 'ts', tostring(now))
  local ttl = math.ceil((cap - left) / rate * 1000)
  if ttl < 1 then ttl = 1 end
  redis.call('PEXPIRE', KEYS[i], ttl)
end
return {1, '0'}
"""


class NotReplicated(redis.RedisError):
    """A write on a fail-closed endpoint was not confirmed by the shard's replica in time."""


class Decision:
    def __init__(self, allowed, retry_after=None, unavailable=False):
        self.allowed = allowed
        self.retry_after = retry_after  # whole seconds, set when rejected
        self.unavailable = unavailable  # Redis could not decide; deny-policy endpoint


def _seed_nodes():
    raw = os.environ.get("REDIS_CLUSTER_NODES", "127.0.0.1:7000")
    nodes = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            host, _, port = part.rpartition(":")
            nodes.append(ClusterNode(host or "127.0.0.1", int(port)))
    return nodes


class RateLimiter:
    def __init__(self, limits):
        self.limits = limits
        self._client = None
        self._sha = hashlib.sha1(BUCKETS_LUA.encode()).hexdigest()
        self._init_lock = threading.Lock()
        # Socket timeouts bound each call, but the cluster client may add calls of its own
        # (topology refresh after a failure), so every decision also gets one overall deadline.
        self._deadline = limits.redis_timeout_ms / 1000.0 + 0.1
        # Replication is asynchronous: a master can die with admissions its replica never saw,
        # and the promoted replica would hand those tokens out again. Fail-closed endpoints
        # therefore wait for one replica to confirm each write (WAIT, on the connection that
        # wrote it), within half the Redis budget.
        self._wait_ms = max(1, limits.redis_timeout_ms // 2)
        self._pool = ThreadPoolExecutor(max_workers=128, thread_name_prefix="limiter")

    def _redis(self):
        with self._init_lock:
            return self._connect()

    def _connect(self):
        if self._client is None:
            timeout = self.limits.redis_timeout_ms / 1000.0
            # One attempt per call, bounded by the configured timeout: the cluster client's
            # default retries would multiply the wait on a hung shard.
            self._client = RedisCluster(
                startup_nodes=_seed_nodes(),
                socket_timeout=timeout,
                socket_connect_timeout=timeout,
                retry=Retry(NoBackoff(), 0),
                require_full_coverage=False,
            )
        return self._client

    def _forget_client(self, client):
        """After every shard failed, the cluster client has dropped all of its nodes, seeds
        included, and never recovers on its own. Build a new one from REDIS_CLUSTER_NODES."""
        with self._init_lock:
            if self._client is client:
                self._client = None
        # The old client is not closed here: other requests may still be using it, and closing
        # it under them breaks their sockets. It is dropped and garbage-collected instead.

    def _groups(self, endpoint, api_key):
        client, globals_ = [], []
        for name in endpoint.buckets:
            b = self.limits.buckets[name]
            if b.scope == "client":
                client.append((f"ratelimit:{{c:{api_key}}}:{b.name}", b))
            else:
                globals_.append([(f"ratelimit:{{g:{b.name}}}", b)])
        groups = [client] if client else []
        return groups + sorted(globals_, key=lambda g: g[0][0])

    def _run(self, client, mode, group, cost, durable=False):
        keys = [k for k, _ in group]
        args = [mode, repr(cost)]
        for _, b in group:
            args += [repr(b.capacity), repr(b.refill_per_sec)]
        if durable and mode != "peek":
            return self._run_replicated(client, mode, keys, args)
        try:
            ok, wait = client.evalsha(self._sha, len(keys), *keys, *args)
        except NoScriptError:
            # A shard restarted empty: EVAL runs on the key's shard and caches the script there.
            ok, wait = client.eval(BUCKETS_LUA, len(keys), *keys, *args)
        return int(ok) == 1, float(wait)

    def _run_replicated(self, client, mode, keys, args):
        """EVAL then WAIT in one pipeline on the shard's own connection, so WAIT covers this
        write (WAIT only counts writes made on the same connection)."""
        for attempt in range(2):
            node = client.get_node_from_key(keys[0])
            pipe = client.get_redis_connection(node).pipeline(transaction=False)
            pipe.eval(BUCKETS_LUA, len(keys), *keys, *args)
            pipe.wait(1, self._wait_ms)
            try:
                (ok, wait), acked = pipe.execute()
            except (redis.ConnectionError, MovedError):
                # The slot moved (failover) or its old master is gone: refresh the map once.
                if attempt:
                    raise
                client.nodes_manager.initialize()
                continue
            wrote = mode == "refund" or int(ok) == 1
            if wrote and int(acked) < 1:
                raise NotReplicated("write not confirmed by a replica")
            return int(ok) == 1, float(wait)
        raise redis.ConnectionError("no route to the slot's master")

    def _fallback(self, endpoint):
        if endpoint.on_redis_error == "allow":
            return Decision(True)
        return Decision(False, unavailable=True)

    def check(self, route, api_key):
        endpoint = self.limits.endpoints.get(route)
        if endpoint is None:
            return Decision(True)
        future = self._pool.submit(self._decide, endpoint, api_key)
        try:
            return future.result(timeout=self._deadline)
        except DeadlineExceeded:
            return self._fallback(endpoint)
        except Exception:
            # Anything else that goes wrong talking to the cluster (a client torn down mid-call,
            # an unexpected library error) means Redis could not decide: apply the policy.
            return self._fallback(endpoint)

    def _decide(self, endpoint, api_key):
        groups = self._groups(endpoint, api_key)
        durable = endpoint.on_redis_error == "deny"
        taken = []
        client = None
        try:
            client = self._redis()
            if len(groups) > 1:
                # Look before taking: a request some bucket must refuse takes nothing, not even
                # for a moment, so it can never crowd out a concurrent request that fits.
                short, longest = False, 0.0
                for group in groups:
                    ok, wait = self._run(client, "peek", group, endpoint.cost)
                    if not ok:
                        short, longest = True, max(longest, wait)
                if short:
                    return Decision(False, retry_after=max(1, math.ceil(longest)))
            for i, group in enumerate(groups):
                ok, wait = self._run(client, "take", group, endpoint.cost, durable)
                if ok:
                    taken.append(group)
                    continue
                for g in taken:
                    self._run(client, "refund", g, endpoint.cost, durable)
                longest = wait
                for g in groups[i + 1:]:
                    try:
                        _, w = self._run(client, "peek", g, endpoint.cost)
                        longest = max(longest, w)
                    except _REDIS_ERRORS:
                        pass
                return Decision(False, retry_after=max(1, math.ceil(longest)))
            return Decision(True)
        except _REDIS_ERRORS as exc:
            if client is not None and (isinstance(exc, RedisClusterException)
                                       or not client.nodes_manager.startup_nodes):
                self._forget_client(client)
            if endpoint.on_redis_error == "deny":
                for g in taken:
                    try:
                        self._run(client, "refund", g, endpoint.cost, durable)
                    except _REDIS_ERRORS:
                        pass
            return self._fallback(endpoint)
