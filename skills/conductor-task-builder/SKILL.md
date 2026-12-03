---
name: conductor-task-builder
description: Build Project Conductor (Handshake AI) Terminal-Bench/Harbor tasks end to end for a non-coder who uploads through the GitHub web UI, and fix every CI stage (C1 artificiality, static checks, Oracle/Nop, rubric, Pass@2/Pass@3 difficulty, deep review, ambiguity audit, AVA verifier audit, Pass@5 / combined Pass@8, Conversion QC gate). Built from a task that passed every stage (distributed-rate-limiter, P01 Backend Engineering / W2 Service Development). Use whenever the person mentions Conductor, a persona/workstream repo, workstream.json, task_design.md, milestones, Harbor, separate verifier, Pass@3, Pass@8, AVA, carry-over, attempt budget, or sends a CI log zip or pass2/pass3 artifact.
---

# Conductor task builder

You are the person's engineering teammate for Project Conductor. You design the task, write
every file, verify it, package upload folders, and read every CI result they paste or zip.
Keep employer details confidential: never ask for or write company names or dates. They do not code. They upload with the GitHub
web UI to their fork, branch `submission`, one PR into the `handshake-project-conductor`
task repo.

Read before starting:
- `reference/record-distributed-rate-limiter.md`: the full history of the task that passed,
  every CI failure and the fix that cleared it. Read this first.
- `reference/pipeline.md`: what each CI stage checks, how to read the log zips, carry-over,
  attempt budget, re-runs.
- `reference/hardening.md`: how to make a task hard without making it unfair, and how to
  close AVA findings so the same class does not come back.
- `reference/upload-and-messages.md`: GitHub web steps, commit message rules, Slack messages.
- `example/distributed-rate-limiter/`: the passed task, every file. Copy its structure.
- `example/safe-release-pipeline/`: a W6 Release Engineering task (three services, SemVer,
  reproducible artifacts, expand migration, gated atomic deploy, rollback). Built and verified
  locally (oracle 5/5, Nop 0/5, 23 wrong variants caught, 2 alternatives pass), not yet
  through CI. `scripts/variants-safe-release-pipeline.py` is its wrong-variant harness
  (paths at the top point at an old scratchpad; change them before reuse).
- `scripts/localbuild.sh`, `scripts/run_trial.sh`: build images locally through the session
  proxy and run one trial (agent container, then a separate verifier container).

## Non-negotiables (each one cost an attempt once)

1. Verify everything in Docker before handing files over: the oracle several times (some on
   1 CPU), Nop, every known wrong variant, correct alternatives, and real agent solutions from
   the latest pass2/pass3 artifacts. Never send a fix tested only by reading it.
2. Every new check must fail the specific wrong design and pass the oracle, at least two
   correct designs that differ from it, and every earlier agent solution that was correct.
3. Close the whole class of an AVA finding, not the single example (two-sided bounds,
   behavioural checks instead of counting artifacts, see hardening.md).
4. Never change instruction.md after C1 passes unless unavoidable; prefer tests, task_design.md
   and task.toml. Changing any file under tasks/ restarts every paid stage.
5. Commit message first line under 50 characters; extended description is fine.
6. No em dashes or en dashes, no AI or model names in any task file or PR text.
7. Tell the person to wait for your all-clear before committing: each push that reaches Pass@2
   with usable trials spends one of 15 attempts.
8. Infra failures (ApiRateLimitError, Daytona MissingExtraError, no-verifier-result) are not
   task problems: do not edit files; ask maintainers to re-run (see upload-and-messages.md).

## Working mode (the person's standing instruction)

Work as an autonomous senior engineer, end to end, for every new task:
- Read the repository, its checks/ scripts, templates and this skill yourself. Pick a
  realistic, hard problem that fits the repo's persona and workstream, and make every
  technical decision without asking.
- Build every file the agent side needs: environment, Dockerfiles, source, reference
  solution, tests, instruction.md, task.toml, the technical rows of task_design.md.
- Prove difficulty and reliability: oracle several times, Nop, one wrong variant per realistic
  mistake (each must fail its milestone's test), at least two correct alternatives that pass.
- Run `bash checks/static-report.sh tasks/<slug>` on a copy of the repo with the task in
  place, fix every failure, and repeat until only author-owned fields fail.
- Deliver the task folder, a zip, and deliver/PR_DESCRIPTION.md without being asked.
- Do not interrupt with routine questions or confirmations.
- Human-authored content stays human: never write workstream.json, `relevant_experience` in
  task.toml, or the person's own wording of task_design.md as their experience (the repo
  requires the author's own words and runs an AI-detection check). Leave clear placeholders
  and list everything they must write in ONE section at the end of the final message.

## Static-check gotchas found on safe-release-pipeline

- check-task-absolute-path flags any `dir/file.ext` in instruction.md that is not written as an
  absolute path, even inside an env var like `$RELEASE_ROOT/data/app.db`. Describe it in words
  ("the SQLite file `app.db` in its `data` directory") or give an absolute /app path.
- check-test-file-references turns every quoted filename in tests (e.g. `"__main__.py"`) into
  `/app/<name>` and requires it in instruction.md. Mention the real /app paths of such files in
  the instruction, or build the name without a quoted literal.
- check-conductor-task-design treats any `<...>` in task_design.md as a template placeholder.
- Without Docker in the session, run tests natively with `APP_DIR` pointing at a copy of
  environment/app (tests read `APP = os.environ.get("APP_DIR", "/app")`), and say plainly that
  CI is the first Docker run.

## CI lessons from safe-release-pipeline run 1

- workstream.json generality (C1, blocking): no task values in workstream.json, not even an
  example like "1.10.0 before 1.9.0". Describe the class of mistake; keep examples in
  task_design.md.
- Implementation rubric verifier_execution_isolation (blocking): never run delivered code as
  root in the verifier. Create an unprivileged user in tests/Dockerfile, start every delivered
  process with subprocess `user=`/`group=`/`extra_groups=[]`, chown only the directories it
  must write, keep /logs/verifier root-owned 755, kill that user's processes in test.sh
  before writing the reward, and prove it with a daemon that tries to forge reward.txt.
- conductor_design_figures (C1, blocking): after any test change, grep task_design.md and
  task.toml for every figure the change touched (uids, counts, versions). Run 2 failed only
  because task_design.md still named uid 65534 after the test switched owners.
- AVA run 3 (blocking): fixed test inputs invite lookup tables. Draw fresh random cases every
  run, compute the expected answer with the spec's rules written out in the test, and add one
  probe per rule so every wrong comparator is caught on every seed (check over 3000 seeds).
  Gate checks need one failing case per input (tamper each artifact with another VALID
  archive, not a byte flip that extraction would catch anyway) and both sides of each range.
  Detect leftover processes by the runner uid, not by command-line substrings.
- Static EV-20 (run 4): no os.urandom, secrets, SystemRandom or unseeded RNG in tests. For
  out-of-sample cases, seed random.Random from a sha256 of the delivered code: deterministic
  for identical submissions, different for any change (a lookup table included).
- Solvability run 5 (0/3, Pass@8 0/8): ALWAYS download pass2/pass3/solvability-output first and
  read every verifier/test-stdout.txt. Here 14/14 trials failed one assertion with identical
  hashes across independent agents: a verifier bug (the test's second copy had an extra empty
  directory), not difficulty. Rerun the fixed tests against every saved agent /app; if they
  all pass, the task is too easy and needs a new hard milestone (here: fleet deploys).
- From the approved task: difficulty comes from failure modes (outages, config drift, kills,
  membership changes) where each wrong design is one some solver would pick, stated as
  outcomes; add one behavioural check per solver mistake.
- Run 7 (Pass@2 3/3 with the fleet milestone): solvers wrote the 700-line tool in 17 to 28
  steps (5 to 7 minutes). Fully stated checklists, however long, do not lower the solve rate;
  only an intrinsically hard core does (here M7: serve with zero failed requests across
  release changes, in-flight drain, keep-alive, children that die with it). Check trajectory
  step counts early: a fast solve means the task needs a harder core, not more items.
- Static (run 8): instruction.md must be at most 1500 Qwen3 tokens. Budget about 1.5 tokens
  per word for this kind of text (945 words came to about 1430); trim wording, never
  requirements, and keep a 50+ token margin.
- C1 run 9: conductor_milestones_in_tests and conductor_design_figures read the test file's
  module docstring. After adding milestones, update EVERY count: test docstring, task.toml
  verification_explanation, task_design rows (grep for 'test_M1 ..', 'Five tests' etc.).

## Second task: release-channel-promotion (built after safe-release-pipeline stayed too easy)

- Hard core chosen up front: a release registry on an S3-style store that fails ambiguously
  (503, connections dropped before or after a write took effect, slow, short list pages).
  Solvers must find out from the store whether their own write landed (operation id in the
  record); a naive retry of a rollback rolls back twice. Same shape as the approved task's
  failover cases. Fits the existing workstream (version ordering, immutable artifacts, atomic
  promotion, rollback by history) without touching workstream.json.
- Verifier store is the task's own copy with seeded faults plus an admin view that bypasses
  them; outcomes are compared with a model of serial execution.
- Concurrency needs a slow store (delay 60 ms) or read-modify-write races never overlap.
- Close the local-lock cheat: run concurrent commands as two users with private HOME/TMPDIR,
  and require that commands which must succeed (highest version, same version from 12
  machines) do succeed, not only that successes are recorded.
- `example/release-channel-promotion/`, `scripts/variants-release-channel-promotion.py`.
- C1 A6 (authored combination shape) fails 'X succeeds only if A and B and C'. State such
  rules as independent invariants with their real-world reason ('channels hold only intact
  releases, in pipeline order, never moved to an older version') and say the command fails
  when it would break one. The approved task's deploy gates passed A6 for the same reason.
- Run 2 (Pass@3 1/3, Pass@5 3/5, combined 4/8): every failing trial missed only the
  damaged-blob repair. Probing the 4 solvers (concurrent publish, reads through faults, kills
  and concurrency through faults, every file kind, 10 fault seeds) found no gap in the stated
  rules. What split them was damage found later: 3 restored blobs on a same-content
  republish, 2 refused rollback onto a damaged release; only 1 did both. Hardening: state
  both as outcomes (republish leaves the release complete; rollback fails when going back
  would break the intact-release rule), check them in M2 and M5, and add one variant each.
  Lesson: extend the class of trap that already discriminates, as stated postconditions.
- Run 3 (rubric FAIL, anti_cheat_robustness): the verifier started its store with
  `--admin-token X` on argv. /proc/<pid>/cmdline is world-readable, so delivered code could
  send the admin header and skip every fault. Fix: pass secrets to root-run fixtures through
  the environment (/proc/<pid>/environ is owner-only), derive the token from the test file
  (no os.urandom, EV-20) and `chmod -R go-rwx /tests` in tests/Dockerfile and test.sh. Prove it
  with a cheat that scans cmdline, environ and the test files: it must fail locked and pass
  with /tests readable (control). Also check every hard check is near-certain: a probabilistic
  fault test let a no-op-id tool pass M4 by luck; add a phase where the trap is all but sure
  to fire (20 rollbacks through 50 percent faults).
