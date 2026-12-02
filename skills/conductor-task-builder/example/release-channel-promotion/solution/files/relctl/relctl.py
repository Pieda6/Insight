#!/usr/bin/env python3
"""relctl: publish service releases to the registry and move them through release channels.

Usage (REGISTRY_URL is the store's base URL, e.g. http://127.0.0.1:8600):
  relctl.py publish DIR                     publish the release in DIR
  relctl.py promote SERVICE VERSION CHANNEL put VERSION on CHANNEL (dev, staging, prod)
  relctl.py rollback SERVICE CHANNEL        undo the channel's latest promotion still in effect
  relctl.py versions SERVICE                published versions, lowest precedence first
  relctl.py status SERVICE                  {"dev": ..., "staging": ..., "prod": ...}

Registry layout (keys in the store):
  blobs/<sha256>                        file contents, keyed by their sha256
  releases/<service>/<version>.json     manifest {"service", "version", "files": {path: sha256}}
  channels/<service>/<channel>.json     {"version": V, "history": [{"action", "version", ...}]}

Every write is conditional (create-only or compare-and-swap on the ETag) and every outcome is
established by reading the store, never assumed from a missing answer: the store may drop a
connection after carrying out a write. Promotions and rollbacks carry an operation id in their
history entry, so a command that cannot tell whether its write landed finds out by looking.
"""
import hashlib
import http.client
import json
import os
import random
import re
import sys
import time
import urllib.parse
import uuid

CHANNELS = ("dev", "staging", "prod")
RETRY_FOR = 180.0  # seconds a single request keeps being retried
SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")


class Fail(Exception):
    pass


# ---------------------------------------------------------------- versions

def precedence_key(version):
    m = SEMVER.match(version)
    if not m:
        raise Fail("not a semantic version: %r" % version)
    core = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if not m.group(4):
        return core + (1, ())
    ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in m.group(4).split("."))
    return core + (0, ids)


# ---------------------------------------------------------------- store access

def _endpoint():
    url = urllib.parse.urlsplit(os.environ.get("REGISTRY_URL", "http://127.0.0.1:8600"))
    return url.hostname or "127.0.0.1", url.port or 80


def request(method, path, body=None, headers=None):
    """One logical request. Retries 503 answers and broken connections; returns (status,
    etag, data). A broken connection may hide a write that took effect, so callers decide
    outcomes by reading the store, not from this function's history of attempts."""
    host, port = _endpoint()
    deadline = time.monotonic() + RETRY_FOR
    pause = 0.02
    while True:
        try:
            conn = http.client.HTTPConnection(host, port, timeout=15)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                res = conn.getresponse()
                data = res.read()
            finally:
                conn.close()
            if res.status not in (500, 502, 503, 504):
                return res.status, (res.getheader("ETag") or "").strip('"'), data
        except (OSError, http.client.HTTPException):
            pass
        if time.monotonic() > deadline:
            raise Fail("the store did not answer %s %s" % (method, path))
        time.sleep(pause * (0.5 + random.random()))
        pause = min(pause * 2, 0.5)


def opath(key):
    return "/o/" + urllib.parse.quote(key, safe="/")


def get(key):
    status, etag, data = request("GET", opath(key))
    if status == 404:
        return None, None
    if status != 200:
        raise Fail("GET %s: status %s" % (key, status))
    return data, etag


def put(key, data, etag=None):
    """Create (etag None) or compare-and-swap. True when this request stored data."""
    headers = {"If-None-Match": "*"} if etag is None else {"If-Match": '"%s"' % etag}
    headers["Content-Type"] = "application/octet-stream"
    status, _, _ = request("PUT", opath(key), body=data, headers=headers)
    if status == 200:
        return True
    if status == 412:
        return False
    raise Fail("PUT %s: status %s" % (key, status))


def list_keys(prefix):
    keys, after = [], ""
    while True:
        query = urllib.parse.urlencode({"prefix": prefix, "after": after, "limit": 1000})
        status, _, data = request("GET", "/list?" + query)
        if status != 200:
            raise Fail("list %s: status %s" % (prefix, status))
        page = json.loads(data)
        keys.extend(page["keys"])
        if not page.get("next"):
            return keys
        after = page["next"]


def dumps(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


# ---------------------------------------------------------------- publish

def store_blob(sha, content):
    """Make blobs/<sha> hold exactly content (an existing wrong object is replaced)."""
    key = "blobs/" + sha
    while True:
        current, etag = get(key)
        if current is not None and hashlib.sha256(current).hexdigest() == sha:
            return
        if put(key, content, etag):
            return
        # lost a race or an earlier attempt landed: look again


def release_files(directory):
    files = {}
    for top, dirs, names in os.walk(directory):
        dirs.sort()
        for name in sorted(names):
            full = os.path.join(top, name)
            if os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as fh:
                    files[os.path.relpath(full, directory).replace(os.sep, "/")] = fh.read()
    return files


def cmd_publish(directory):
    directory = os.path.normpath(directory)
    service = os.path.basename(directory)
    with open(os.path.join(directory, "VERSION")) as fh:
        version = fh.read().strip()
    precedence_key(version)
    contents = release_files(directory)
    manifest = {"service": service, "version": version,
                "files": {p: hashlib.sha256(c).hexdigest() for p, c in contents.items()}}
    key = "releases/%s/%s.json" % (service, version)
    existing, _ = get(key)
    if existing is not None:
        if json.loads(existing) != manifest:
            raise Fail("%s %s is already published with different content" % (service, version))
        for path, content in contents.items():
            store_blob(manifest["files"][path], content)  # restore anything lost since
        print("%s %s already published" % (service, version))
        return
    for path, content in contents.items():
        store_blob(manifest["files"][path], content)
    while True:
        if put(key, dumps(manifest)):
            break
        existing, _ = get(key)
        if existing is None:
            continue
        if json.loads(existing) != manifest:
            raise Fail("%s %s is already published with different content" % (service, version))
        break  # our earlier attempt (or an identical publish) landed
    print("published %s %s" % (service, version))


def verify_release(service, version):
    data, _ = get("releases/%s/%s.json" % (service, version))
    if data is None:
        raise Fail("%s %s is not published" % (service, version))
    for path, sha in json.loads(data)["files"].items():
        blob, _ = get("blobs/" + sha)
        if blob is None or hashlib.sha256(blob).hexdigest() != sha:
            raise Fail("%s %s: %s is missing or damaged in the store" % (service, version, path))


# ---------------------------------------------------------------- channels

def read_channel(service, channel):
    data, etag = get("channels/%s/%s.json" % (service, channel))
    return (json.loads(data), etag) if data is not None else (None, None)


def in_effect(history):
    """Versions of the promotions still in effect, oldest first (rollbacks pop them)."""
    stack = []
    for entry in history:
        if entry["action"] == "promote":
            stack.append(entry["version"])
        elif stack:
            stack.pop()
    return stack


def change_channel(service, channel, decide):
    """Compare-and-swap loop. decide(doc) returns the new entry, or None when nothing is to
    be done; it raises Fail when the change is not allowed."""
    op = uuid.uuid4().hex
    key = "channels/%s/%s.json" % (service, channel)
    while True:
        doc, etag = read_channel(service, channel)
        history = doc["history"] if doc else []
        if any(entry.get("op") == op for entry in history):
            return  # an earlier attempt of this command landed
        entry = decide(doc)
        if entry is None:
            return
        entry["op"] = op
        new = {"version": entry["version"], "history": history + [entry]}
        if put(key, dumps(new), etag):
            return


def cmd_promote(service, version, channel):
    if channel not in CHANNELS:
        raise Fail("unknown channel %r" % channel)
    precedence_key(version)
    verify_release(service, version)
    index = CHANNELS.index(channel)
    if index:
        below, _ = read_channel(service, CHANNELS[index - 1])
        if not below or version not in {e["version"] for e in below["history"]}:
            raise Fail("%s %s has not been on %s" % (service, version, CHANNELS[index - 1]))

    def decide(doc):
        current = doc["version"] if doc else None
        if current == version:
            return None
        if current is not None and precedence_key(version) < precedence_key(current):
            raise Fail("%s %s is older than %s on %s" % (service, version, current, channel))
        return {"action": "promote", "version": version}

    change_channel(service, channel, decide)
    print("%s %s %s" % (service, channel, version))


def cmd_rollback(service, channel):
    if channel not in CHANNELS:
        raise Fail("unknown channel %r" % channel)

    def decide(doc):
        stack = in_effect(doc["history"]) if doc else []
        if len(stack) < 2:
            raise Fail("%s %s has no earlier release to go back to" % (service, channel))
        verify_release(service, stack[-2])
        return {"action": "rollback", "version": stack[-2]}

    change_channel(service, channel, decide)
    print("%s %s rolled back" % (service, channel))


def cmd_versions(service):
    prefix = "releases/%s/" % service
    versions = []
    for key in list_keys(prefix):
        name = key[len(prefix):]
        if "/" in name or not name.endswith(".json"):
            continue
        if SEMVER.match(name[:-5]):
            versions.append(name[:-5])
    for version in sorted(versions, key=precedence_key):
        print(version)


def cmd_status(service):
    out = {}
    for channel in CHANNELS:
        doc, _ = read_channel(service, channel)
        out[channel] = doc["version"] if doc else None
    print(json.dumps(out))


def main(argv):
    commands = {"publish": (cmd_publish, 1), "promote": (cmd_promote, 3), "rollback": (cmd_rollback, 2),
                "versions": (cmd_versions, 1), "status": (cmd_status, 1)}
    if len(argv) < 2 or argv[1] not in commands or len(argv) - 2 != commands[argv[1]][1]:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        commands[argv[1]][0](*argv[2:])
    except (Fail, OSError, ValueError, KeyError) as exc:
        print("relctl: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
