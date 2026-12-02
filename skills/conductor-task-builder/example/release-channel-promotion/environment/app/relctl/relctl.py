#!/usr/bin/env python3
"""relctl: publish service releases to the registry and move them through release channels.

Usage (REGISTRY_URL is the store's base URL, e.g. http://127.0.0.1:8600):
  relctl.py publish DIR                     publish the release in DIR
  relctl.py promote SERVICE VERSION CHANNEL put VERSION on CHANNEL (dev, staging, prod)
  relctl.py rollback SERVICE CHANNEL        go back to the channel's previous version
  relctl.py versions SERVICE                published versions, lowest first
  relctl.py status SERVICE                  {"dev": ..., "staging": ..., "prod": ...}

Registry layout (keys in the store):
  blobs/<sha256>                        file contents, keyed by their sha256
  releases/<service>/<version>.json     manifest {"service", "version", "files": {path: sha256}}
  channels/<service>/<channel>.json     {"version": V, "history": [{"action", "version"}, ...]}
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

STORE = os.environ.get("REGISTRY_URL", "http://127.0.0.1:8600")
CHANNELS = ("dev", "staging", "prod")


def url(key):
    return STORE + "/o/" + urllib.parse.quote(key, safe="/")


def get(key):
    try:
        with urllib.request.urlopen(url(key), timeout=10) as res:
            return res.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def put(key, data):
    req = urllib.request.Request(url(key), data=data, method="PUT")
    with urllib.request.urlopen(req, timeout=10) as res:
        res.read()


def cmd_publish(directory):
    directory = directory.rstrip("/")
    service = os.path.basename(directory)
    with open(os.path.join(directory, "VERSION")) as fh:
        version = fh.read().strip()
    files = {}
    for top, _, names in os.walk(directory):
        for name in names:
            full = os.path.join(top, name)
            with open(full, "rb") as fh:
                files[os.path.relpath(full, directory)] = fh.read()
    manifest = {"service": service, "version": version,
                "files": {p: hashlib.sha256(c).hexdigest() for p, c in files.items()}}
    put("releases/%s/%s.json" % (service, version), json.dumps(manifest).encode())
    for path, content in files.items():
        put("blobs/" + manifest["files"][path], content)
    print("published %s %s" % (service, version))


def read_channel(service, channel):
    data = get("channels/%s/%s.json" % (service, channel))
    return json.loads(data) if data else {"version": None, "history": []}


def write_channel(service, channel, doc):
    put("channels/%s/%s.json" % (service, channel), json.dumps(doc).encode())


def cmd_promote(service, version, channel):
    if channel not in CHANNELS:
        sys.exit("unknown channel " + channel)
    doc = read_channel(service, channel)
    if doc["version"] and version < doc["version"]:
        sys.exit("%s is older than %s" % (version, doc["version"]))
    if doc["version"] == version:
        return
    doc["history"].append({"action": "promote", "version": version})
    doc["version"] = version
    write_channel(service, channel, doc)
    print("%s %s %s" % (service, channel, version))


def cmd_rollback(service, channel):
    doc = read_channel(service, channel)
    if len(doc["history"]) < 2:
        sys.exit("nothing to roll back to")
    previous = doc["history"][-2]["version"]
    doc["history"].append({"action": "rollback", "version": previous})
    doc["version"] = previous
    write_channel(service, channel, doc)
    print("%s %s rolled back to %s" % (service, channel, previous))


def cmd_versions(service):
    query = urllib.parse.urlencode({"prefix": "releases/" + service})
    with urllib.request.urlopen(STORE + "/list?" + query, timeout=10) as res:
        keys = json.loads(res.read())["keys"]
    versions = [k.rsplit("/", 1)[1][:-len(".json")] for k in keys]
    for version in sorted(versions):
        print(version)


def cmd_status(service):
    print(json.dumps({c: read_channel(service, c)["version"] for c in CHANNELS}))


def main(argv):
    commands = {"publish": (cmd_publish, 1), "promote": (cmd_promote, 3), "rollback": (cmd_rollback, 2),
                "versions": (cmd_versions, 1), "status": (cmd_status, 1)}
    if len(argv) < 2 or argv[1] not in commands or len(argv) - 2 != commands[argv[1]][1]:
        print(__doc__, file=sys.stderr)
        return 2
    commands[argv[1]][0](*argv[2:])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
