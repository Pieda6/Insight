"""Public API gateway (WSGI)."""
import json
import os

from .config import load_limits
from .limiter import RateLimiter


def _json(start_response, status, body, headers=()):
    data = json.dumps(body).encode()
    start_response(status, [("Content-Type", "application/json"),
                            ("Content-Length", str(len(data)))] + list(headers))
    return [data]


def _search(environ):
    return {"results": [], "query": environ.get("QUERY_STRING", "")}


def _profile(environ):
    return {"profile": {"plan": "standard"}}


def _export(environ):
    return {"export": "queued"}


ROUTES = {
    "GET /v1/search": _search,
    "GET /v1/profile": _profile,
    "POST /v1/export": _export,
}

STATUS_TEXT = {200: "200 OK", 401: "401 Unauthorized", 404: "404 Not Found",
               429: "429 Too Many Requests", 503: "503 Service Unavailable"}


def make_app(limits=None, limiter=None):
    limits = limits or load_limits()
    limiter = limiter or RateLimiter(limits)
    instance = os.environ.get("GATEWAY_INSTANCE", "")

    def app(environ, start_response):
        route = f"{environ['REQUEST_METHOD']} {environ.get('PATH_INFO', '')}"
        if route == "GET /healthz":
            return _json(start_response, STATUS_TEXT[200], {"ok": True})
        handler = ROUTES.get(route)
        if handler is None:
            return _json(start_response, STATUS_TEXT[404], {"error": "not_found"})
        api_key = environ.get("HTTP_X_API_KEY", "").strip()
        if not api_key:
            return _json(start_response, STATUS_TEXT[401], {"error": "missing_api_key"})

        decision = limiter.check(route, api_key)
        if getattr(decision, "unavailable", False):
            return _json(start_response, STATUS_TEXT[503], {"error": "limiter_unavailable"})
        if not decision.allowed:
            return _json(start_response, STATUS_TEXT[429], {"error": "rate_limited"},
                         [("Retry-After", str(decision.retry_after))])
        body = handler(environ)
        body["instance"] = instance
        return _json(start_response, STATUS_TEXT[200], body)

    return app
