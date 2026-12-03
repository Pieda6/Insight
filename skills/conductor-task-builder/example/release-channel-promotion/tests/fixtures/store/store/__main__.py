"""Local emulator of the release registry's object store (an S3-style key/value store).

Run: python3 -m store --port PORT [--page-size N]
         [--fault-rate R --seed S --delay-ms D --short-pages]   (simulate a misbehaving store)

API (see README.md):
  PUT    /o/<key>   body = object; If-None-Match: * (create only) or If-Match: <etag> (replace
                    only that version); 200 {"key", "etag"}, 412 when the condition fails
  GET    /o/<key>   200 object with ETag header, 404
  HEAD   /o/<key>   as GET without a body
  DELETE /o/<key>   optional If-Match; 204, 404, 412
  GET    /list?prefix=P&after=K&limit=N
                    {"keys": [...], "next": K or null}; keys in byte order, after K exclusive
The ETag of an object is the sha256 hex digest of its bytes.
"""
import argparse
import base64
import hashlib
import json
import os
import random
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Store:
    def __init__(self, page_size, fault_rate, seed, delay_ms, short_pages, admin_token):
        self.objects = {}
        self.lock = threading.Lock()
        self.page_size = page_size
        self.fault_rate = fault_rate
        self.rng = random.Random(seed)
        self.delay_ms = delay_ms
        self.short_pages = short_pages
        self.admin_token = admin_token

    def draw(self):
        with self.lock:
            return self.rng.random()

    def pick(self, choices):
        with self.lock:
            return self.rng.choice(choices)

    def randint(self, a, b):
        with self.lock:
            return self.rng.randint(a, b)


def etag_of(data):
    return hashlib.sha256(data).hexdigest()


def clean(tag):
    return (tag or "").strip().strip('"')


class Handler(BaseHTTPRequestHandler):
    store = None
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    # ------------------------------------------------------------------ plumbing

    def reply(self, status, body=None, data=None, headers=None):
        payload = data if data is not None else (json.dumps(body).encode() if body is not None else b"")
        self.send_response(status)
        if data is None:
            self.send_header("Content-Type", "application/json")
        else:
            self.send_header("Content-Type", "application/octet-stream")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def drop(self):
        """Close the connection without an answer."""
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def admin(self):
        token = self.store.admin_token
        return bool(token) and self.headers.get("X-Admin-Token") == token

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def handle_one(self, mutating, apply):
        """Run apply() (which returns a reply tuple) through the fault model."""
        store = self.store
        fault = None
        if not self.admin():
            if store.delay_ms:
                time.sleep(store.randint(0, store.delay_ms) / 1000.0)
            if store.fault_rate and store.draw() < store.fault_rate:
                fault = store.pick(["unavailable", "drop-before", "drop-after"] if mutating
                                   else ["unavailable", "drop-before"])
        if fault == "unavailable":
            return self.reply(503, {"error": "store unavailable, retry later"})
        if fault == "drop-before":
            return self.drop()
        with store.lock:
            result = apply()
        if fault == "drop-after":
            return self.drop()
        return self.reply(*result)

    # ------------------------------------------------------------------ routes

    def key(self):
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.startswith("/o/") or len(parsed.path) <= 3:
            return None
        return urllib.parse.unquote(parsed.path[3:])

    def do_PUT(self):
        key = self.key()
        data = self.body()
        if key is None:
            return self.reply(404, {"error": "not found"})
        if_none = self.headers.get("If-None-Match")
        if_match = self.headers.get("If-Match")
        objects = self.store.objects

        def apply():
            current = objects.get(key)
            if if_none is not None and clean(if_none) == "*" and current is not None:
                return (412, {"error": "precondition failed", "key": key})
            if if_match is not None:
                if current is None:
                    return (412, {"error": "precondition failed", "key": key})
                if clean(if_match) != "*" and clean(if_match) != etag_of(current):
                    return (412, {"error": "precondition failed", "key": key})
            objects[key] = data
            tag = etag_of(data)
            return (200, {"key": key, "etag": tag}, None, {"ETag": '"%s"' % tag})

        return self.handle_one(True, apply)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/__admin/dump":
            if not self.admin():
                return self.reply(403, {"error": "forbidden"})
            with self.store.lock:
                dump = {k: base64.b64encode(v).decode() for k, v in self.store.objects.items()}
            return self.reply(200, {"objects": dump})
        if parsed.path == "/list":
            return self.list(urllib.parse.parse_qs(parsed.query))
        key = self.key()
        if key is None:
            return self.reply(404, {"error": "not found"})
        objects = self.store.objects

        def apply():
            current = objects.get(key)
            if current is None:
                return (404, {"error": "not found", "key": key})
            return (200, None, current, {"ETag": '"%s"' % etag_of(current)})

        return self.handle_one(False, apply)

    do_HEAD = do_GET

    def do_DELETE(self):
        key = self.key()
        if key is None:
            return self.reply(404, {"error": "not found"})
        if_match = self.headers.get("If-Match")
        objects = self.store.objects

        def apply():
            current = objects.get(key)
            if current is None:
                return (404, {"error": "not found", "key": key})
            if if_match is not None and clean(if_match) not in ("*", etag_of(current)):
                return (412, {"error": "precondition failed", "key": key})
            del objects[key]
            return (204, None)

        return self.handle_one(True, apply)

    def list(self, query):
        prefix = (query.get("prefix") or [""])[0]
        after = (query.get("after") or [""])[0]
        try:
            limit = int((query.get("limit") or [self.store.page_size])[0])
        except ValueError:
            return self.reply(400, {"error": "bad limit"})
        limit = max(1, min(limit, self.store.page_size))
        store = self.store

        def apply():
            keys = sorted(k for k in store.objects if k.startswith(prefix) and (not after or k > after))
            page = keys[:limit]
            if store.short_pages and not self.admin() and len(page) > 1:
                page = page[:store.rng.randint(1, len(page))]
            more = len(keys) > len(page)
            return (200, {"keys": page, "next": page[-1] if more and page else None})

        return self.handle_one(False, apply)


def main():
    parser = argparse.ArgumentParser(prog="store")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--fault-rate", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--short-pages", action="store_true")
    parser.add_argument("--admin-token", default=os.environ.get("STORE_ADMIN_TOKEN", ""))
    args = parser.parse_args()
    Handler.store = Store(args.page_size, args.fault_rate, args.seed, args.delay_ms,
                          args.short_pages, args.admin_token)
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
