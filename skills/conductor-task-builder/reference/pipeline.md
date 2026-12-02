# Conductor CI pipeline (TB3 Review workflow)

Starts on a non-draft PR when files under tasks/, submission/, task/ or any task.toml change,
and also on PR reopen / ready_for_review. A newer run cancels an older one for the same PR.
Editing a README or other non-task file does NOT start a review.

Order: Select engine -> Insight QC carry-over -> C1 artificiality -> static checks ->
Oracle + Nop -> similarity (advisory) -> rubric -> Pass@2 attempt budget -> Pass@3 difficulty
(job named pass2; needs <= 1 solve of 3) -> TB3 deep review -> ambiguity audit (UNRESOLVED does
not block) -> AVA verifier audit (blocks on confirmed B-findings; advisories do not) ->
Pass@5 difficulty (combined Pass@8: 8 valid trials, low solves) -> solvability ->
Conversion QC gate (requires every blocking stage).

## Reading the log zip
- `*Conversion QC gate*/3_Require every blocking stage.txt`: one line per stage, success/failure.
- `*Pass@3 difficulty*/26_Difficulty gate.txt`: e.g. "too_many_solves: 3 valid, 2 solved".
- `*Pass@5*/27_Difficulty gate.txt`: e.g. "insufficient_pass5_trials: 7 valid, 0 solved".
- `13_Run pass@3.txt` / `13_Run pass@5.txt`: results table with Exceptions (ApiRateLimitError
  etc.).
- Artifacts (bottom of the run page, Artifacts section): pass2-output, pass3-output (agent
  code under task__*/artifacts/app, verifier/test-stdout.txt, reward.txt).

## Attempt budget
15 counted Pass@2 executions per fellow per task repo. A run spends one only if it produces
usable solved/failed trials. Runs that stop earlier or only hit infra errors do not spend.

## Carry-over
The QC record saves the task fingerprint and overall status. Paid stages are skipped only on
byte-identical task files AND (in practice) a passed record; a failed record re-runs them.

## Re-runs
Fork authors normally have no "Re-run jobs" button on the main repo. `/run`, `/ava`,
`/cheat` need maintainer permission. Ask in Slack with the PR and run links. Closing and
reopening the PR starts a full new run (spends an attempt, fresh AVA): last resort only.

## C1 notes
Verdict is cached by fingerprint; changing only workstream.json/task_design.md may reuse an old
verdict. A8 checks workstream/task agreement; milestones must map one-to-one to tests.
