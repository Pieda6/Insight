#!/usr/bin/env python3
"""Release tool for the accounts app (api, web, migrate).

Usage (RELEASE_ROOT selects the release area, default /srv/accounts):
  release.py next-version DIR     next version of the service in DIR from DIR/changes/*.json
  release.py versions SERVICE     versions built for SERVICE, lowest first
  release.py build DIR            build DIR into $RELEASE_ROOT/artifacts/<service>/<version>.tar.gz
  release.py deploy MANIFEST      make the release in MANIFEST live under $RELEASE_ROOT/current
  release.py rollback             make the previous release live again
  release.py status               the live release as JSON

Layout of RELEASE_ROOT:
  artifacts/<service>/<version>.tar.gz
  releases/<release>/<service>/   unpacked artifacts
  current/<service>               the live services
  data/app.db                     the accounts database
"""
import hashlib
import json
import os
import subprocess
import sys
import tarfile

ROOT = os.environ.get("RELEASE_ROOT", "/srv/accounts")
SERVICES = ("migrate", "api", "web")
BUMPS = {"breaking": 0, "feature": 1, "fix": 2}


def die(msg):
    print("release: " + msg, file=sys.stderr)
    sys.exit(1)


def path(*parts):
    return os.path.join(ROOT, *parts)


def read_version(directory):
    with open(os.path.join(directory, "VERSION")) as fh:
        return fh.read().strip()


def cmd_next_version(directory):
    version = read_version(directory)
    changes_dir = os.path.join(directory, "changes")
    kinds = []
    if os.path.isdir(changes_dir):
        for name in os.listdir(changes_dir):
            if name.endswith(".json"):
                with open(os.path.join(changes_dir, name)) as fh:
                    kinds.append(json.load(fh)["type"])
    if not kinds:
        die("no changes to release")
    part = min(BUMPS[k] for k in kinds)
    numbers = [int(x) for x in version.split("-")[0].split(".")]
    numbers[part] += 1
    print(".".join(str(n) for n in numbers))


def cmd_versions(service):
    folder = path("artifacts", service)
    if not os.path.isdir(folder):
        return
    for name in sorted(os.listdir(folder)):
        if name.endswith(".tar.gz"):
            print(name[: -len(".tar.gz")])


def sha256(file_path):
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def cmd_build(directory):
    directory = os.path.abspath(directory)
    service = os.path.basename(directory)
    version = read_version(directory)
    os.makedirs(path("artifacts", service), exist_ok=True)
    target = path("artifacts", service, version + ".tar.gz")
    with tarfile.open(target, "w:gz") as tar:
        for name in os.listdir(directory):
            tar.add(os.path.join(directory, name), arcname=name)
    print(json.dumps({"service": service, "version": version,
                      "sha256": sha256(target), "path": target}))


def unpack(service, version, destination):
    artifact = path("artifacts", service, version + ".tar.gz")
    if not os.path.exists(artifact):
        die("no artifact for %s %s" % (service, version))
    os.makedirs(destination, exist_ok=True)
    with tarfile.open(artifact) as tar:
        tar.extractall(destination)


def run_migrations(migrate_dir, down=False):
    os.makedirs(path("data"), exist_ok=True)
    args = [sys.executable, "-m", "migrate", "--db", path("data", "app.db")]
    if down:
        args.append("--down")
    subprocess.run(args, cwd=migrate_dir, check=True)


def switch(release):
    os.makedirs(path("current"), exist_ok=True)
    for service in SERVICES:
        link = path("current", service)
        if os.path.islink(link):
            os.remove(link)
        os.symlink(path("releases", release, service), link)


def history():
    try:
        with open(path("history.json")) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return []


def cmd_deploy(manifest_path):
    with open(manifest_path) as fh:
        manifest = json.load(fh)
    release = manifest["release"]
    for service in SERVICES:
        unpack(service, manifest["services"][service]["version"], path("releases", release, service))
    run_migrations(path("releases", release, "migrate"))
    switch(release)
    entries = history() + [release]
    with open(path("history.json"), "w") as fh:
        json.dump(entries, fh)
    print("deployed " + release)


def cmd_rollback():
    releases = sorted(os.listdir(path("releases"))) if os.path.isdir(path("releases")) else []
    if len(releases) < 2:
        die("nothing to roll back to")
    current, previous = releases[-1], releases[-2]
    run_migrations(path("releases", current, "migrate"), down=True)
    switch(previous)
    print("rolled back to " + previous)


def cmd_status():
    services = {}
    release = None
    for service in SERVICES:
        link = path("current", service)
        if os.path.exists(link):
            services[service] = read_version(link)
            release = os.path.basename(os.path.dirname(os.path.realpath(link)))
    print(json.dumps({"release": release, "services": services}))


def main(argv):
    if len(argv) < 2:
        die(__doc__)
    command, args = argv[1], argv[2:]
    if command == "next-version" and len(args) == 1:
        cmd_next_version(args[0])
    elif command == "versions" and len(args) == 1:
        cmd_versions(args[0])
    elif command == "build" and len(args) == 1:
        cmd_build(args[0])
    elif command == "deploy" and len(args) == 1:
        cmd_deploy(args[0])
    elif command == "rollback" and not args:
        cmd_rollback()
    elif command == "status" and not args:
        cmd_status()
    else:
        die("unknown command; see release.py --help\n" + __doc__)


if __name__ == "__main__":
    main(sys.argv)
