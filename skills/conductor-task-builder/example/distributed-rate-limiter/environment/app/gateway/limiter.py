"""Token-bucket rate limiter.

Buckets live in this process's memory, so every gateway instance keeps its own
copy of each limit.
"""
import math
import threading
import time


class Decision:
    def __init__(self, allowed, retry_after=None):
        self.allowed = allowed
        self.retry_after = retry_after  # whole seconds, set when rejected


class _MemoryBucket:
    def __init__(self, capacity, refill_per_sec):
        self.capacity = capacity
        self.rate = refill_per_sec
        self.tokens = capacity
        self.updated = time.monotonic()

    def refill(self, now):
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def wait_for(self, cost):
        """Seconds until this bucket holds `cost` tokens (0 if it already does)."""
        if self.tokens >= cost:
            return 0.0
        return (cost - self.tokens) / self.rate


class RateLimiter:
    def __init__(self, limits):
        self.limits = limits
        self._buckets = {}
        self._lock = threading.Lock()

    def _bucket(self, bucket_cfg, api_key):
        key = bucket_cfg.name if bucket_cfg.scope == "global" else f"{bucket_cfg.name}:{api_key}"
        b = self._buckets.get(key)
        if b is None:
            b = self._buckets[key] = _MemoryBucket(bucket_cfg.capacity, bucket_cfg.refill_per_sec)
        return b

    def check(self, route, api_key):
        endpoint = self.limits.endpoints.get(route)
        if endpoint is None:
            return Decision(True)
        with self._lock:
            now = time.monotonic()
            buckets = [self._bucket(self.limits.buckets[name], api_key) for name in endpoint.buckets]
            for b in buckets:
                b.refill(now)
            wait = max((b.wait_for(endpoint.cost) for b in buckets), default=0.0)
            if wait > 0:
                return Decision(False, retry_after=max(1, math.ceil(wait)))
            for b in buckets:
                b.tokens -= endpoint.cost
        return Decision(True)
