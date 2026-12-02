"""Loads the rate-limit configuration (see /app/config/limits.json)."""
import json
import os

DEFAULT_PATH = "/app/config/limits.json"


class Bucket:
    def __init__(self, name, scope, capacity, refill_per_sec):
        if scope not in ("client", "global"):
            raise ValueError(f"bucket {name}: unknown scope {scope!r}")
        if capacity <= 0 or refill_per_sec <= 0:
            raise ValueError(f"bucket {name}: capacity and refill_per_sec must be positive")
        self.name = name
        self.scope = scope
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)


class Endpoint:
    def __init__(self, route, cost, buckets, on_redis_error):
        if on_redis_error not in ("allow", "deny"):
            raise ValueError(f"{route}: on_redis_error must be allow or deny")
        self.route = route
        self.cost = float(cost)
        self.buckets = list(buckets)
        self.on_redis_error = on_redis_error


class Limits:
    def __init__(self, data):
        self.redis_timeout_ms = int(data.get("redis_timeout_ms", 200))
        self.buckets = {
            name: Bucket(name, b["scope"], b["capacity"], b["refill_per_sec"])
            for name, b in data["buckets"].items()
        }
        self.endpoints = {}
        for route, e in data["endpoints"].items():
            for b in e["buckets"]:
                if b not in self.buckets:
                    raise ValueError(f"{route}: unknown bucket {b}")
            self.endpoints[route] = Endpoint(route, e["cost"], e["buckets"], e["on_redis_error"])


def load_limits(path=None):
    path = path or os.environ.get("GATEWAY_LIMITS", DEFAULT_PATH)
    with open(path, encoding="utf-8") as f:
        return Limits(json.load(f))
