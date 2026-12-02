"""Accounts API 1.5.0. The user's name field is now display_name.

Run from the service directory: python3 -m api --db PATH --port PORT

Endpoints:
  GET   /healthz          {"service": "api", "version": ..., "schema": N}, 503 when the
                          database is unreachable or older than this version needs
  POST  /users            {"email": ..., "display_name": ...} -> 201 user, 409 duplicate email
  GET   /users/<id>       -> 200 user, 404
  PATCH /users/<id>       {"display_name": ...} -> 200 user, 404
A user is {"id": ..., "email": ..., "display_name": ..., "status": ...}.
"""
import argparse
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "..", "VERSION")) as fh:
    VERSION = fh.read().strip()
MIN_SCHEMA = 3
NAME = "display_name"


def connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def schema_version(conn):
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return 0
    return row[0] or 0


def as_user(row):
    return {"id": row["id"], "email": row["email"], NAME: row["display_name"] if row["display_name"] is not None else row["fullname"], "status": row["status"]}


class Handler(BaseHTTPRequestHandler):
    db_path = None

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None

    def do_GET(self):
        if self.path == "/healthz":
            try:
                with connect(self.db_path) as conn:
                    schema = schema_version(conn)
            except sqlite3.Error:
                return self.reply(503, {"service": "api", "version": VERSION, "error": "database"})
            status = 200 if schema >= MIN_SCHEMA else 503
            return self.reply(status, {"service": "api", "version": VERSION, "schema": schema})
        m = re.fullmatch(r"/users/(\d+)", self.path)
        if not m:
            return self.reply(404, {"error": "not found"})
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(m.group(1)),)).fetchone()
        if row is None:
            return self.reply(404, {"error": "not found"})
        return self.reply(200, as_user(row))

    def do_POST(self):
        if self.path != "/users":
            return self.reply(404, {"error": "not found"})
        data = self.body()
        if not data or not data.get("email") or not data.get(NAME):
            return self.reply(400, {"error": "email and %s are required" % NAME})
        try:
            with connect(self.db_path) as conn:
                cur = conn.execute("INSERT INTO users (email, display_name, fullname) VALUES (?, ?, ?)",
                                   (data["email"], data[NAME], data[NAME]))
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        except sqlite3.IntegrityError:
            return self.reply(409, {"error": "email already registered"})
        return self.reply(201, as_user(row))

    def do_PATCH(self):
        m = re.fullmatch(r"/users/(\d+)", self.path)
        data = self.body()
        if not m or not data or not data.get(NAME):
            return self.reply(400, {"error": "%s is required" % NAME})
        with connect(self.db_path) as conn:
            conn.execute("UPDATE users SET display_name = ?, fullname = ? WHERE id = ?",
                         (data[NAME], data[NAME], int(m.group(1))))
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(m.group(1)),)).fetchone()
        if row is None:
            return self.reply(404, {"error": "not found"})
        return self.reply(200, as_user(row))


def main():
    parser = argparse.ArgumentParser(prog="api")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    Handler.db_path = args.db
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
