"""Stress probes against a delivered /app (APP_DIR). Usage: probes.py PROBE"""
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.environ["TESTS_DIR"])
import test_outputs as t  # noqa: E402


def concurrent_builds(rounds=4, n=8):
    for r in range(rounds):
        tmp = tempfile.mkdtemp(prefix="probe-"); t.hand_over(tmp)
        root = os.path.join(tmp, "root")
        dirs = []
        for i in range(n):
            d = t.copy_service(os.path.join(t.NEW, "web"), os.path.join(tmp, "c%d" % i), version="3.0.0")
            with open(os.path.join(d, "static", "variant.txt"), "w") as fh:
                fh.write("variant %d\n" % i)
            dirs.append(d)
        env = dict(os.environ, RELEASE_ROOT=root)
        procs = [subprocess.Popen([t.PY, t.TOOL, "build", d], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, **t.AS_RUNNER) for d in dirs]
        outs = [(p.wait(timeout=120), p.stdout.read()) for p in procs]
        shas = set()
        for rc, out in outs:
            if rc == 0:
                lines = [l for l in out.splitlines() if l.strip().startswith("{")]
                shas.add(json.loads(lines[-1])["sha256"])
        art = os.path.join(root, "artifacts", "web", "3.0.0.tar.gz")
        final = t.sha256_file(art) if os.path.exists(art) else None
        ok = len(shas) == 1 and final in shas
        if not ok:
            return "FAIL round %d: successes=%d distinct shas=%d final_in=%s" % (
                r, sum(rc == 0 for rc, _ in outs), len(shas), final in shas)
        shutil.rmtree(tmp, ignore_errors=True)
    return "ok"


def killed_pid_deploys(rounds=12):
    tmp = tempfile.mkdtemp(prefix="probe-"); t.hand_over(tmp)
    root = os.path.join(tmp, "root")
    old = t.builds_for(tmp, root, t.OLD, "old")
    new = t.builds_for(tmp, root, t.NEW, "new")
    triples = {tuple(b["version"] for b in old), tuple(b["version"] for b in new)}
    t.ok(t.run(["deploy", t.manifest(tmp, "base", old)], root), "base")
    start = time.monotonic()
    t.ok(t.run(["deploy", t.manifest(tmp, "next", new)], root), "next")
    window = (time.monotonic() - start) * 1.2
    rng = random.Random(5)
    for i in range(rounds):
        items = old if i % 2 else new
        env = dict(os.environ, RELEASE_ROOT=root)
        p = subprocess.Popen([t.PY, t.TOOL, "deploy", t.manifest(tmp, "k%02d" % i, items)], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **t.AS_RUNNER)
        time.sleep(rng.uniform(0, window))
        try:
            os.kill(p.pid, signal.SIGKILL)  # the deploy process only, as a CI timeout would
        except ProcessLookupError:
            pass
        p.wait()
        time.sleep(0.3)
        strays = t.stray_apis(root)
        if strays:
            return "FAIL round %d: strays %s" % (i, strays[:2])
        try:
            t.complete_release(root, triples)
        except AssertionError as exc:
            return "FAIL round %d: %s" % (i, str(exc)[:120])
    r = t.run(["deploy", t.manifest(tmp, "final", new)], root)
    if r.returncode:
        return "FAIL final deploy: %s" % r.stderr[-200:]
    return "ok"


def rollback_after_kill(rounds=10):
    tmp = tempfile.mkdtemp(prefix="probe-"); t.hand_over(tmp)
    root = os.path.join(tmp, "root")
    old = t.builds_for(tmp, root, t.OLD, "old")
    new = t.builds_for(tmp, root, t.NEW, "new")
    t.ok(t.run(["deploy", t.manifest(tmp, "z0", old)], root), "z0")
    start = time.monotonic()
    t.ok(t.run(["deploy", t.manifest(tmp, "a0", new)], root), "a0")
    window = (time.monotonic() - start) * 1.2
    rng = random.Random(9)
    live = "a0"
    for i in range(rounds):
        items = old if i % 2 == 0 else new
        rid = "k%02d" % i
        env = dict(os.environ, RELEASE_ROOT=root)
        p = subprocess.Popen([t.PY, t.TOOL, "deploy", t.manifest(tmp, rid, items)], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, **t.AS_RUNNER)
        time.sleep(rng.uniform(0, window))
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait(); t.kill_strays(root)
        st = t.status(root)["release"]
        prev = live
        if st == rid:
            expected = prev
        elif st == prev:
            expected = None  # nothing changed; skip the rollback this round
        else:
            return "FAIL round %d: status %s, expected %s or %s" % (i, st, rid, prev)
        if expected:
            r = t.run(["rollback"], root)
            got = t.status(root)["release"]
            if r.returncode or got != expected:
                return "FAIL round %d: killed deploy %s went live; rollback -> %s (rc %s), expected %s" % (
                    i, rid, got, r.returncode, expected)
            # roll forward again so the next round starts from a known history
            t.ok(t.run(["deploy", t.manifest(tmp, "f%02d" % i, new if i % 2 == 0 else old)], root), "fwd")
            live = "f%02d" % i
    return "ok"



def hardlinks():
    """Same files and contents; in one copy two identical files are hard links of each other."""
    tmp = tempfile.mkdtemp(prefix="probe-"); t.hand_over(tmp)
    infos = []
    for label, linked in (("a", False), ("b", True)):
        d = t.copy_service(os.path.join(t.NEW, "web"), os.path.join(tmp, label))
        one = os.path.join(d, "static", "logo-light.svg")
        two = os.path.join(d, "static", "logo-dark.svg")
        with open(one, "w") as fh:
            fh.write("<svg xmlns='http://www.w3.org/2000/svg'/>\n")
        if linked:
            os.link(one, two)
        else:
            shutil.copyfile(one, two)
        t.hand_over(d)
        infos.append(t.build(os.path.join(tmp, "root-" + label), d))
    if infos[0]["sha256"] != infos[1]["sha256"]:
        return "FAIL differ"
    got = t.artifact_tree(infos[1]["path"])
    if got.get("static/logo-dark.svg") != got.get("static/logo-light.svg"):
        return "FAIL link stored without content"
    return "ok"


if __name__ == "__main__":
    print(globals()[sys.argv[1]]())
