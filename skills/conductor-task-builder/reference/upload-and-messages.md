# Uploading and messages

## Replacing a file (GitHub web UI)
1. Open the fork, switch the branch dropdown to `submission`.
2. Open the file under tasks/<slug>/..., click the pencil, select all, paste the new contents.
3. Commit changes -> "Commit directly to the submission branch".
4. Check folder contents afterwards (tests/ holds exactly Dockerfile, test.sh, test_outputs.py;
   no stray copies at the task root or the repo's top-level tests/).
Uploading a whole folder: "Add file -> Upload files" inside the right folder; never at the root.

## Commit messages
First line under 50 characters (GitHub warns otherwise). Extended description can be longer.

## PR description
Keep it in a deliver/PR_DESCRIPTION.md: summary, what the agent must deliver, verifier, local
results (oracle runs incl. 1 CPU, Nop, every wrong variant and which test it fails, correct
alternatives), and one "Changes after ..." paragraph per CI round. Edit via the PR's ... ->
Edit on the description.

## Getting artifacts
Run page (PR -> Checks -> the workflow -> run) -> scroll to Artifacts -> download
pass2-output / pass3-output / summaries. The log zip comes from the run page's ... menu or
"Download log archive".

## Slack: asking for a re-run (infra failure)
> Hi team, a re-run request for my Conductor PR:
> **PR:** <PR link>
> **Failed run (#N):** <run link>
> Every stage passed (...). The only failure is "<job name>": "<gate message>". One trial
> crashed with <ApiRateLimitError>, an infrastructure error, not a task problem.
> Could someone with access use "Re-run failed jobs" on run #N? The task files are unchanged.
> Thank you!
Post as a reply in the same thread; follow up in maintainers' working hours.
