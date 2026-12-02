# Making the task hard, fairly

## Where difficulty came from
- Requirements whose naive answer looks right in light testing and fails only under
  concurrency, sharding, clock skew, expiry, outages or failover. No error is raised; counts
  are just slightly off.
- Outcome-only instruction: say what must hold, never how (the person asked for this; it is
  also what C1 wants).
- Exact counts wherever no refill can happen during the test; wide margins elsewhere.

## Read the solvers
After every Pass@k with solves, download pass2-output, read each solved agent's code line by
line, and look for behaviour the instruction requires but no test exercises. Turn each into a
deterministic test that the oracle and every correct design pass. Run all saved agent
solutions against the new tests in Docker.

## Closing AVA findings by class
- A bound checked on one side invites the mirror cheat: check both sides (TTL upper and lower).
- A check on one instance invites a cap just above it: test the largest case too, or make the
  checked case larger than any other bucket.
- Counting artifacts (keys per node) invites decoys: check behaviour instead (pause the shard
  and see which requests fall back).
- Time-sensitive checks: give a clear margin (e.g. Redis answers at 0.4 s of a 0.6 s budget).
- Do not chase AVA advisories that would need fragile timing tricks (e.g. a 1 ms WAIT passes
  on a local replica); say so in the PR description instead.

## Harness robustness (avoid false failures)
- Ports: choose all fixed ports below 32768 (outside the ephemeral range); retry a gateway
  start on "Address already in use"; capture its stderr for the assertion message.
- Warm up instances on a healthy cluster before pausing shards.
- Use many keys (60) for probabilistic spread so a correct solution fails < 1e-10.
- Run the oracle on 1 CPU several times; total suite ~100 s against a 600 s verifier timeout.
- Run gateways as an unprivileged user when the verifier is root.
