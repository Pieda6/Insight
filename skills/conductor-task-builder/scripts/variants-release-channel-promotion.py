"""Run the verifier against the reference relctl with one deliberate mistake each."""
import os, re, shutil, subprocess, sys
N = "/tmp/claude-0/-home-user-Insight/e8b012c3-448e-5c21-87a4-820843a61c18/scratchpad/conductor/build/release-channel-promotion"
SOL = N + "/solution/files/relctl/relctl.py"
R = "relctl/relctl.py"


def make(name, edits):
    root = "/tmp/srp-local/rcp-var/%s" % name
    shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(N + "/environment/app", root + "/app")
    shutil.copy(SOL, root + "/app/" + R)
    for rel, old, new in edits:
        p = root + "/app/" + rel
        s = open(p).read()
        if old not in s:
            sys.exit("variant %s: text not found: %r" % (name, old[:70]))
        open(p, "w").write(s.replace(old, new, 1))
    subprocess.run(["chmod", "-R", "a+rX", "/tmp/srp-local"])
    return root + "/app"


def run(name, edits, tests, expect):
    app = make(name, edits)
    proc = subprocess.run([sys.executable, "-m", "pytest", "test_outputs.py", "-q", "-p", "no:cacheprovider",
                           "-k", " or ".join(tests)], cwd=N + "/tests", env=dict(os.environ, APP_DIR=app),
                          capture_output=True, text=True)
    failed = re.findall(r"FAILED test_outputs.py::(test_M\d)", proc.stdout)
    passed_all = proc.returncode == 0
    good = passed_all if expect == "pass" else bool(failed)
    m = re.search(r"^E\s+(AssertionError: .*)$", proc.stdout, re.M)
    reason = m.group(1)[:140] if m else ""
    print("%-4s %-30s expect %-4s -> %s %s" % ("OK" if good else "BAD", name, expect,
          "pass" if passed_all else "fail " + ",".join(failed), reason), flush=True)


V = {
 # M1 listing and ordering
 "list-one-page": ([(R, "        if not page.get(\"next\"):\n            return keys", "        return keys")], ["M1"]),
 "list-until-short-page": ([(R, "        if not page.get(\"next\"):\n            return keys", "        if len(page[\"keys\"]) < 1000 or not page.get(\"next\"):\n            return keys")], ["M1"]),
 "prefix-without-slash": ([(R, '    prefix = "releases/%s/" % service\n', '    prefix = "releases/%s" % service\n'),
                           (R, "        if \"/\" in name or not name.endswith(\".json\"):", "        name = name.rsplit(\"/\", 1)[-1]\n        if not name.endswith(\".json\"):")], ["M1"]),
 "versions-text-order": ([(R, "    for version in sorted(versions, key=precedence_key):", "    for version in sorted(versions):")], ["M1"]),
 "versions-case-insensitive": ([(R, 'ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in m.group(4).split("."))', 'ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in m.group(4).split("."))')], ["M1"]),
 # M2 publishing
 "manifest-before-blobs": ([(R, "    for path, content in contents.items():\n        store_blob(manifest[\"files\"][path], content)\n    while True:\n        if put(key, dumps(manifest)):\n            break",
                             "    while True:\n        if put(key, dumps(manifest)):\n            break")],
                           ["M2"]),
 "manifest-overwrite": ([(R, "    existing, _ = get(key)\n    if existing is not None:\n        if json.loads(existing) != manifest:", "    existing = None\n    if existing is not None:\n        if json.loads(existing) != manifest:"),
                         (R, "        if put(key, dumps(manifest)):\n            break", "        request(\"PUT\", opath(key), body=dumps(manifest))\n        break")], ["M2"]),
 "trust-existing-blob": ([(R, "        if current is not None and hashlib.sha256(current).hexdigest() == sha:", "        if current is not None:")], ["M2"]),
 "create-412-is-conflict": ([(R, "    existing, _ = get(key)\n    if existing is not None:\n        if json.loads(existing) != manifest:", "    existing = None\n    if existing is not None:\n        if json.loads(existing) != manifest:"),
                             (R, "        existing, _ = get(key)\n        if existing is None:\n            continue\n        if json.loads(existing) != manifest:", "        existing = b'{}'\n        if json.loads(existing) != manifest:")], ["M2"]),
 "no-retry": ([(R, "            if res.status not in (500, 502, 503, 504):\n                return", "            if True:\n                return"),
               (R, "        except (OSError, http.client.HTTPException):\n            pass", "        except (OSError, http.client.HTTPException):\n            raise Fail('store error')")], ["M2"]),
 # M3 promotion rules and concurrency
 "channel-write-unconditional": ([(R, "    headers = {\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag}", "    headers = {} if key.startswith('channels/') else ({\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag})")], ["M3"]),
 "no-gating": ([(R, "        if not below or version not in {e[\"version\"] for e in below[\"history\"]}:", "        if False:")], ["M3"]),
 "no-blob-verify": ([(R, "        if blob is None or hashlib.sha256(blob).hexdigest() != sha:", "        if blob is None:")], ["M3"]),
 "promote-text-compare": ([(R, "        if current is not None and precedence_key(version) < precedence_key(current):", "        if current is not None and version < current:")], ["M3"]),
 "same-version-adds-entry": ([(R, "        if current == version:\n            return None\n", "")], ["M3"]),
 "local-lock-instead-of-cas": ([(R, "    headers = {\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag}", "    headers = {} if key.startswith('channels/') else ({\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag})"),
                                (R, "def change_channel(service, channel, decide):", "import fcntl, tempfile\n\ndef change_channel(service, channel, decide):\n    lock = open(os.path.join(tempfile.gettempdir(), 'relctl.lock'), 'a')\n    fcntl.flock(lock, fcntl.LOCK_EX)\n    return _change_channel(service, channel, decide)\n\n\ndef _change_channel(service, channel, decide):")], ["M3"]),
 "fixed-tmp-lock-instead-of-cas": ([(R, "    headers = {\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag}", "    headers = {} if key.startswith('channels/') else ({\"If-None-Match\": \"*\"} if etag is None else {\"If-Match\": '\"%s\"' % etag})"),
                                (R, "def change_channel(service, channel, decide):", "import fcntl\n\ndef change_channel(service, channel, decide):\n    lock = open('/tmp/relctl-%s.lock' % service, 'a')\n    fcntl.flock(lock, fcntl.LOCK_EX)\n    return _change_channel(service, channel, decide)\n\n\ndef _change_channel(service, channel, decide):")], ["M3"]),
 # M4 ambiguous failures
 "no-operation-id": ([(R, "        if any(entry.get(\"op\") == op for entry in history):\n            return  # an earlier attempt of this command landed\n", "")], ["M4"]),
 "cas-412-is-failure": ([(R, "        if put(key, dumps(new), etag):\n            return", "        if put(key, dumps(new), etag):\n            return\n        raise Fail('the channel changed under us')")], ["M4"]),
 "dropped-write-is-failure": ([(R, "        except (OSError, http.client.HTTPException):\n            pass", "        except (OSError, http.client.HTTPException):\n            if method != 'GET':\n                raise Fail('lost the answer')")], ["M4"]),
 # M5 rollback
 "rollback-to-previous-entry": ([(R, "        return {\"action\": \"rollback\", \"version\": stack[-2]}", "        hist = doc[\"history\"]\n        return {\"action\": \"rollback\", \"version\": hist[-2][\"version\"]}")], ["M5"]),
 "rollback-by-precedence": ([(R, "        return {\"action\": \"rollback\", \"version\": stack[-2]}", "        older = [e['version'] for e in doc['history'] if precedence_key(e['version']) < precedence_key(doc['version'])]\n        return {\"action\": \"rollback\", \"version\": max(older, key=precedence_key)}")], ["M5"]),
 "republish-no-restore": ([(R, "        for path, content in contents.items():\n            store_blob(manifest[\"files\"][path], content)  # restore anything lost since\n", "")], ["M2"]),
 "rollback-no-verify": ([(R, "        verify_release(service, stack[-2])\n", "")], ["M5"]),
 # M6 killed commands
 "channel-history-separate": ([(R, "        new = {\"version\": entry[\"version\"], \"history\": history + [entry]}\n        if put(key, dumps(new), etag):\n            return",
                                "        new = {\"version\": entry[\"version\"], \"history\": history}\n        if put(key, dumps(new), etag):\n            time.sleep(0.2)\n            cur, tag = get(key)\n            new['history'] = history + [entry]\n            put(key, dumps(new), tag)\n            return")], ["M6"]),
}

ALTS = {
 # a different correct design: idempotency by reading back the whole new document instead of op ids is NOT safe; this
 # alternative keeps op ids but backs off longer and lists with small pages
 "alt-small-pages-slow-backoff": [(R, "        query = urllib.parse.urlencode({\"prefix\": prefix, \"after\": after, \"limit\": 1000})", "        query = urllib.parse.urlencode({\"prefix\": prefix, \"after\": after, \"limit\": 2})"),
                                  (R, "        pause = min(pause * 2, 0.5)", "        pause = min(pause * 3, 1.0)")],
}

if len(sys.argv) > 1 and sys.argv[1] == "alts":
    for n, e in ALTS.items():
        run(n, e, ["M1", "M2", "M3", "M4", "M5", "M6"], "pass")
else:
    names = [a for a in sys.argv[1:] if a in V] or list(V)
    for n in names:
        e, t = V[n]
        run(n, e, t, "fail")
