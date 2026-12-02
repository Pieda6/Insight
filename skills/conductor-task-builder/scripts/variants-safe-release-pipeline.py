"""Run the verifier against the reference solution with one deliberate change each."""
import os, re, shutil, subprocess, sys
C = "/tmp/claude-0/-home-user-Insight/e8b012c3-448e-5c21-87a4-820843a61c18/scratchpad/conductor"
B = C + "/build/safe-release-pipeline"
SOL = B + "/solution/files"

def make(name, edits):
    root = "/tmp/srp-local/var/%s" % name
    shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(B + "/environment/app", root + "/app")
    for rel in ["release/release.py", "services/migrate/migrate/__main__.py",
                "services/migrate/migrations/0003_display_name.sql",
                "services/migrate/migrations/0003_display_name.down.sql", "services/api/api/__main__.py"]:
        shutil.copy(SOL + "/" + rel, root + "/app/" + rel)
    for rel, old, new in edits:
        p = root + "/app/" + rel
        s = open(p).read()
        if old not in s:
            sys.exit("variant %s: text not found in %s: %r" % (name, rel, old[:60]))
        open(p, "w").write(s.replace(old, new, 1))
    subprocess.run(["chmod", "-R", "a+rX", "/tmp/srp-local"])
    return root + "/app"

def run(name, edits, tests, expect):
    app = make(name, edits)
    proc = subprocess.run([sys.executable, "-m", "pytest", "test_outputs.py", "-q", "-p", "no:cacheprovider",
                           "-k", " or ".join(tests)], cwd=B + "/tests", env=dict(os.environ, APP_DIR=app),
                          capture_output=True, text=True)
    failed = re.findall(r"FAILED test_outputs.py::(test_M\d)", proc.stdout)
    passed_all = proc.returncode == 0
    good = (passed_all if expect == "pass" else bool(failed))
    reason = ""
    m = re.search(r"^E\s+(AssertionError: .*)$", proc.stdout, re.M)
    if m: reason = m.group(1)[:150]
    print("%-4s %-34s expect %-4s -> %s %s" % ("OK" if good else "BAD", name, expect,
          "pass" if passed_all else "fail " + ",".join(failed), reason), flush=True)

R = "release/release.py"; API = "services/api/api/__main__.py"; MIG = "services/migrate/migrations/0003_display_name.sql"
RUNNER = "services/migrate/migrate/__main__.py"
V = {
 "no-reset": ([(R, "        minor, patch = minor + 1, 0", "        minor = minor + 1")], ["M1"]),
 "string-sort": ([(R, "sorted(versions, key=precedence_key)", "sorted(versions)")], ["M1"]),
 "prerelease-as-text": ([(R, 'ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre)', 'ids = tuple((1, 0, p) for p in pre)')], ["M1"]),
 "prerelease-after-release": ([(R, "return (major, minor, patch, 0, ids)", "return (major, minor, patch, 2, ids)")], ["M1"]),
 "file-mtimes": ([(R, "info.mtime = 0", "info.mtime = int(os.stat(full).st_mtime)")], ["M2"]),
 "owner-kept": ([(R, "info.uid = info.gid = 0", "info.uid = os.stat(full).st_uid; info.gid = os.stat(full).st_gid")], ["M2"]),
 "mode-kept": ([(R, "info.mode = 0o755 if os.stat(full).st_mode & 0o111 else 0o644", "info.mode = os.stat(full).st_mode & 0o777")], ["M2"]),
 "walk-order": ([(R, "    for rel in sorted(files):", "    for rel in files:"), (R, 'dirs[:] = sorted(d for d in dirs if d != "__pycache__")', 'dirs[:] = [d for d in dirs if d != "__pycache__"]')], ["M2"]),
 "pycache-kept": ([(R, '            if name.endswith(".pyc"):\n                continue\n', ''), (R, 'dirs[:] = sorted(d for d in dirs if d != "__pycache__")', 'dirs[:] = sorted(dirs)')], ["M2"]),
 "overwrite-artifact": ([(R, '                raise ReleaseError("%s %s is already built with different content; "\n                                   "artifacts are immutable, bump the version" % (service, version))', '                os.chmod(target, 0o644); open(target, "wb").write(data)')], ["M2"]),
 "rename-migration": ([(MIG, open(SOL + "/" + MIG).read(), "ALTER TABLE users RENAME COLUMN fullname TO display_name;\n")], ["M3"]),
 "new-api-single-write": ([(API, '"INSERT INTO users (email, display_name, fullname) VALUES (?, ?, ?)",\n                                   (data["email"], data[NAME], data[NAME]))', '"INSERT INTO users (email, display_name) VALUES (?, ?)",\n                                   (data["email"], data[NAME]))')], ["M3"]),
 "no-triggers": ([(MIG, open(SOL + "/" + MIG).read(), "ALTER TABLE users ADD COLUMN display_name TEXT;\nUPDATE users SET display_name = fullname;\n")], ["M3"]),
 "semicolon-split-runner": ([(RUNNER, "for statement in statements(sql):\n            conn.execute(statement)\n        conn.execute(\"INSERT", "for statement in [s for s in sql.split(\";\") if s.strip()]:\n            conn.execute(statement)\n        conn.execute(\"INSERT")], ["M3"]),
 "no-checksum": ([(R, "    verify_artifacts(manifest)\n    final", "    final")], ["M4"]),
 "compat-ignores-prerelease": ([(R, "    key = precedence_key(version)\n    for clause", "    key = precedence_key(version.split('-')[0])\n    for clause")], ["M4"]),
 "health-status-only": ([(R, 'if res.status == 200 and body.get("version") == expected_version:', 'if res.status == 200:')], ["M4"]),
 "migrate-before-gates": ([(R, "    verify_artifacts(manifest)\n    final = stage_release(manifest)\n    run_migrations(os.path.join(final, \"migrate\"))", "    for s in SERVICES:\n        pass\n    import tarfile as _t, tempfile as _tf\n    _d = _tf.mkdtemp()\n    _t.open(artifact_path('migrate', manifest['services']['migrate']['version'])).extractall(_d)\n    run_migrations(_d)\n    verify_artifacts(manifest)\n    final = stage_release(manifest)")], ["M4"]),
 "switch-per-service": ([(R, '''    tmp = path(".current-%d" % os.getpid())
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    os.symlink(os.path.join("releases", release), tmp)
    os.replace(tmp, path("current"))''', '''    cur = path("current")
    if os.path.islink(cur):
        os.unlink(cur)
    os.makedirs(cur, exist_ok=True)
    for s in SERVICES:
        link = os.path.join(cur, s)
        if os.path.lexists(link):
            os.unlink(link)
        time.sleep(0.02)
        os.symlink(path("releases", release, s), link)''')], ["M4"]),
 "leaks-health-process": ([(R, "        proc.kill()\n        proc.wait()", "        pass"), (R, ", preexec_fn=_die_with_parent)", ")")], ["M4"]),
 "rollback-by-name": ([(R, "    target = next((r for r in reversed(entries[:index]) if r != live), None)", "    names = sorted(n for n in os.listdir(path('releases')) if not n.startswith('.'))\n    target = names[names.index(live) - 1] if names.index(live) > 0 else None")], ["M5"]),
 "history-before-health": ([(R, "    if live:\n        record_live(live)  # a deploy killed after activation may not have recorded it\n", ""), (R, "    run_migrations(os.path.join(final, \"migrate\"))\n    health_check", "    write_json_atomic(path('history.json'), read_history() + [manifest['release']])\n    run_migrations(os.path.join(final, \"migrate\"))\n    health_check"), (R, "    os.replace(tmp, path(\"current\"))\n    record_live(release)", "    os.replace(tmp, path(\"current\"))")], ["M5"]),
 "rollback-no-earlier-ok": ([(R, '        raise ReleaseError("no earlier release to roll back to")', '        print("nothing to roll back"); return')], ["M5"]),
 "nv-lookup-table": ([(R, "    bump = max(kinds, key=BUMP_ORDER.get)", """    table = {("1.4.2", ("feature", "fix")): "1.5.0", ("1.9.3", ("breaking", "feature", "fix")): "2.0.0",
             ("1.4.2", ("fix",)): "1.4.3", ("2.0.9", ("feature",)): "2.1.0",
             ("3.12.7", ("breaking",)): "4.0.0", ("0.9.4", ("fix",)): "0.9.5"}
    print(table.get((version, tuple(sorted(set(kinds)))), "0.0.0"))
    return
    bump = max(kinds, key=BUMP_ORDER.get)""")], ["M1"]),
 "versions-literal-api": ([(R, '    folder = path("artifacts", service)\n', """    if service == "api":
        print("\\n".join(["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
               "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.2.0", "1.9.0", "1.10.0",
               "2.0.0-rc.2", "2.0.0-rc.10", "2.0.0", "10.0.0"]))
        return
    folder = path("artifacts", service)
"""), (R, "    for version in sorted(versions, key=precedence_key):", "    for version in sorted(versions):")], ["M1"]),
 "versions-case-insensitive": ([(R, 'ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre)', 'ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in pre)')], ["M1"]),
 "health-relative-db-leak": ([(R, '[sys.executable, "-m", "api", "--db", path("data", "app.db"),', '[sys.executable, "-m", "api", "--db", os.path.relpath(path("data", "app.db"), api_dir),'),
                              (R, "stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)", "stderr=subprocess.DEVNULL, start_new_session=True)"),
                              (R, "    finally:\n        proc.kill()\n        proc.wait()\n", "    finally:\n        pass\n")], ["M4"]),
 "checksum-web-only": ([(R, "def verify_artifacts(manifest):\n    for service in SERVICES:", "def verify_artifacts(manifest):\n    for service in ['web']:")], ["M4"]),
 "compat-prerelease-only": ([(R, "    key = precedence_key(version)\n    for clause in spec.split():", "    return '-' not in version\n    key = precedence_key(version)\n    for clause in spec.split():")], ["M4"]),
 "compat-text-compare": ([(R, "    key = precedence_key(version)\n", "    key = version\n"), (R, 'op, other = m.group(1) or "=", precedence_key(m.group(2))', 'op, other = m.group(1) or "=", m.group(2)')], ["M4"]),
 "checksum-skip-migrate": ([(R, "def verify_artifacts(manifest):\n    for service in SERVICES:", "def verify_artifacts(manifest):\n    for service in ['api', 'web']:")], ["M4"]),
}
ROLLING = '''def rolling(final, manifest, nodes, revert):
    done = []
    for name, env, link in nodes:
        prev = node_release(link)
        try:
            health_check(os.path.join(final, "api"), manifest["services"]["api"]["version"], env)
        except ReleaseError:
            for l, p in reversed(done):
                revert(l, p)
            raise
        switch(link, manifest["release"])
        done.append((link, prev))
    record_live(manifest["release"])


def cmd_deploy(manifest_path):'''
DEPLOY_OLD = '''    check_on_every_node(final, manifest["services"]["api"]["version"], nodes)
    activate(manifest["release"], nodes)'''
def rolling_with(revert):
    return [(R, "def cmd_deploy(manifest_path):", ROLLING),
            (R, DEPLOY_OLD, "    rolling(final, manifest, nodes, %s)" % revert)]
FLEET_V = {
 "fleet-health-without-env": ([(R, 'health_check(os.path.join(release_dir, "api"), version, env)', 'health_check(os.path.join(release_dir, "api"), version)')], ["M6"]),
 "fleet-walks-nodes-dir": ([(R, "        out.append((name, env, path(\"nodes\", name, \"current\")))\n    return out",
                             "        out.append((name, env, path(\"nodes\", name, \"current\")))\n    listed = {n for n, _, _ in out}\n    for extra in sorted(os.listdir(path(\"nodes\")) if os.path.isdir(path(\"nodes\")) else []):\n        if extra not in listed:\n            out.append((extra, {}, path(\"nodes\", extra, \"current\")))\n    return out")], ["M6"]),
 "fleet-ignored": ([(R, 'with open(path("fleet.json")) as fh:', 'with open(path("fleet.ignored")) as fh:')], ["M6"]),
 "fleet-status-first-node": ([(R, "    return found.pop() if len(found) == 1 else None", "    return node_release((nodes or fleet())[0][2])")], ["M6"]),
 "rolling-no-revert": (rolling_with("lambda l, p: None"), ["M6"]),
 "rolling-revert-to-fleet-last": (rolling_with("lambda l, p: switch(l, read_history()[-1])"), ["M6"]),
 "rolling-revert-fills-empty-node": (rolling_with("lambda l, p: switch(l, p or read_history()[-1])"), ["M6"]),
}
FLEET_ALT = {"alt-rolling-fleet-exact-revert": rolling_with("lambda l, p: switch(l, p) if p else os.unlink(l)")}

V.update(FLEET_V)
RETIRE_OLD = """    def retire(old):
        deadline = time.monotonic() + DRAIN_TIMEOUT
        while time.monotonic() < deadline:
            with lock:
                if old.inflight == 0:
                    break
            time.sleep(0.02)
        old.stop()"""
V["serve-kills-old-at-once"] = ([(R, RETIRE_OLD, "    def retire(old):\n        old.stop()")], ["M7"])
V["serve-restarts-in-place"] = ([(R, "                try:\n                    new = Backend(release, env)",
                                  "                if current is not None:\n                    with lock:\n                        state['backend'] = None\n                    current.stop()\n                try:\n                    new = Backend(release, env)")], ["M7"])
V["serve-switches-before-healthy"] = ([(R, "preexec_fn=_die_with_parent, env=dict(os.environ, **env))\n        deadline",
                                        "preexec_fn=_die_with_parent, env=dict(os.environ, **env))\n        return\n        deadline")], ["M7"])
V["serve-children-outlive-kill"] = ([(R, "preexec_fn=_die_with_parent, env=dict(os.environ, **env))\n        deadline",
                                      "start_new_session=True, env=dict(os.environ, **env))\n        deadline")], ["M7"])
V["serve-sigterm-no-cleanup"] = ([(R, "preexec_fn=_die_with_parent, env=dict(os.environ, **env))\n        deadline",
                                   "start_new_session=True, env=dict(os.environ, **env))\n        deadline"),
                                  (R, "    def terminate(signum, frame):\n        stopping.set()", "    def terminate(signum, frame):\n        os._exit(0)\n        stopping.set()")], ["M7"])
V["serve-polls-slowly"] = ([(R, "            stopping.wait(0.1)", "            stopping.wait(5.0)")], ["M7"])
V["serve-hides-4xx"] = ([(R, "                data = res.read()\n                conn.close()", "                data = res.read()\n                conn.close()\n                if res.status >= 400:\n                    res.status = 502")], ["M7"])
ALT_SERVE = {"alt-serve-fixed-grace": [(R, RETIRE_OLD, "    def retire(old):\n        time.sleep(3)\n        old.stop()")]}
SWITCH_OLD = '''    tmp = os.path.join(folder, ".current-%d" % os.getpid())
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    os.symlink(os.path.relpath(path("releases", release), folder), tmp)
    os.replace(tmp, link)'''
SWITCH_NEW = '''    cur = link
    if os.path.islink(cur):
        os.unlink(cur)
    os.makedirs(cur, exist_ok=True)
    for s in SERVICES:
        one = os.path.join(cur, s)
        if os.path.lexists(one):
            os.unlink(one)
        time.sleep(0.02)
        os.symlink(path("releases", release, s), one)'''
V["switch-per-service"] = ([(R, SWITCH_OLD, SWITCH_NEW)], ["M4"])
V["leaks-health-process"] = ([(R, "        proc.kill()\n        proc.wait()", "        pass"), (R, "stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent,", "stderr=subprocess.DEVNULL,")], ["M4"])
V["health-relative-db-leak"] = ([(R, '[sys.executable, "-m", "api", "--db", path("data", "app.db"),', '[sys.executable, "-m", "api", "--db", os.path.relpath(path("data", "app.db"), api_dir),'),
                                 (R, "stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent,", "stderr=subprocess.DEVNULL, start_new_session=True,"),
                                 (R, "    finally:\n        proc.kill()\n        proc.wait()\n", "    finally:\n        pass\n")], ["M4"])
V["history-before-health"] = ([(R, "    if live:\n        record_live(live)  # a deploy killed after activation may not have recorded it\n", ""),
                               (R, "    run_migrations(os.path.join(final, \"migrate\"))\n    check_on_every_node", "    write_json_atomic(path('history.json'), read_history() + [manifest['release']])\n    run_migrations(os.path.join(final, \"migrate\"))\n    check_on_every_node"),
                               (R, "        switch(link, release)\n    record_live(release)", "        switch(link, release)")], ["M5"])
names = [a for a in sys.argv[1:] if a in V] if len(sys.argv) > 1 else list(V)
for n in names:
    edits, tests = V[n]
    run(n, edits, tests, "fail")

ALT_BUILD = '''def build_bytes(directory):
    names = []
    for top, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        names += [os.path.relpath(os.path.join(top, f), directory) for f in files if not f.endswith(".pyc")]
    tar = subprocess.run(["tar", "--sort=name", "--mtime=@0", "--owner=0", "--group=0", "--numeric-owner",
                          "--mode=u=rwX,go=rX", "--format=gnu", "-cf", "-", "-C", directory, "--null", "-T", "-"],
                         input="\\0".join(sorted(names)).encode(), capture_output=True, check=True).stdout
    return subprocess.run(["gzip", "-n", "-9"], input=tar, capture_output=True, check=True).stdout


def cmd_build(directory):'''
ALT_MIG = """ALTER TABLE users RENAME TO users_v2;
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    fullname TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    display_name TEXT
);
INSERT INTO users (id, email, fullname, status, display_name)
    SELECT id, email, fullname, status, fullname FROM users_v2;
DROP TABLE users_v2;
CREATE TRIGGER sync_new_from_old AFTER INSERT ON users WHEN NEW.display_name IS NULL
BEGIN UPDATE users SET display_name = NEW.fullname WHERE id = NEW.id; END;
CREATE TRIGGER sync_old_from_new AFTER INSERT ON users WHEN NEW.fullname IS NULL
BEGIN UPDATE users SET fullname = NEW.display_name WHERE id = NEW.id; END;
CREATE TRIGGER sync_upd_old AFTER UPDATE OF fullname ON users WHEN NEW.display_name IS NOT NEW.fullname
BEGIN UPDATE users SET display_name = NEW.fullname WHERE id = NEW.id; END;
CREATE TRIGGER sync_upd_new AFTER UPDATE OF display_name ON users WHEN NEW.fullname IS NOT NEW.display_name
BEGIN UPDATE users SET fullname = NEW.display_name WHERE id = NEW.id; END;
"""
ALTS = {
 "alt-gnu-tar-build": [(R, "def build_bytes(directory):", "def _unused_build_bytes(directory):"),
                       (R, "\n\ndef cmd_build(directory):", "\n\n" + ALT_BUILD)],
 "alt-table-rebuild-migration": [(MIG, open(SOL + "/" + MIG).read(), ALT_MIG),
                                 (API, '"INSERT INTO users (email, display_name, fullname) VALUES (?, ?, ?)",\n                                   (data["email"], data[NAME], data[NAME]))', '"INSERT INTO users (email, display_name) VALUES (?, ?)",\n                                   (data["email"], data[NAME]))'),
                                 (API, '"UPDATE users SET display_name = ?, fullname = ? WHERE id = ?",\n                         (data[NAME], data[NAME], int(m.group(1))))', '"UPDATE users SET display_name = ? WHERE id = ?",\n                         (data[NAME], int(m.group(1))))')],
}
ALTS.update(FLEET_ALT)
ALTS.update(ALT_SERVE)
if len(sys.argv) > 1 and sys.argv[1] == "alts":
    for n, edits in ALTS.items():
        run(n, edits, ["M1", "M2", "M3", "M4", "M5"], "pass")
