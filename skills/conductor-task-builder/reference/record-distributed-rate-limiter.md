# Record: distributed-rate-limiter (passed every stage, submitted)

Repo: backend-engineering-service-development-<id> (persona P01 Backend Engineering, workstream
W2 Service Development). Task folder: tasks/distributed-rate-limiter. Attempts used: 10 of 15
plus one maintainer re-run of Pass@5 after an ApiRateLimitError.

## The task
Move an API gateway's in-memory token-bucket limiter (Python WSGI, /app/gateway) onto a Redis
Cluster (3 masters + 1 replica each) so every limit holds exactly across instances. The starter
limiter is correct for one process; the instruction asks for the same answers across the cluster.
Seven milestones, one test each (test_M1..test_M7), graded over HTTP against the agent's code in a
separate verifier container that runs its own Redis Cluster and three gateway instances.

- M1 one limit across instances; per-client state spread over shards
- M2 refill ignores host clock skew (faketime +1 h / -50 min)
- M3 all-or-nothing across a client bucket and a global bucket on different shards; refused
  requests cost nothing, even transiently while in flight
- M4 continuous refill and Retry-After (longest wait over every short bucket)
- M5 key expiry: two-sided TTL windows (no later than 1 s after full, not early)
- M6 outages: one shard paused, all paused, errors, slow-but-answering, restart empty
- M7 deny admissions survive failover (WAIT on the same connection as the write)

## Difficulty history (Pass@k on the CI agent)
- Single Redis: 3/3 solved. Too easy.
- Cluster: 0/3, then 2/2 (all failures on cross-shard Retry-After only).
- + replicas and failover durability (M7): 1/3, then 2/3 (agents parked client state in the
  global bucket's slot).
- + spread check on mixed endpoints: 0/3. + M5 lower TTL bound: 1/3.
- + crowding check (M3): 0/3 Pass@3, then 0/7 valid in combined Pass@8. Passed.

## Every blocking finding and the fix that cleared it
| Stage | Finding | Fix |
|---|---|---|
| static | template test.sh used `-p pytest_json_ctrf --json-ctrf` | `--ctrf /logs/verifier/ctrf.json` (plugin registers as ctrf) |
| static | `ENV NAME=1.2` after the apt line read as a pinned package | put ENV above the apt line |
| C1 | instruction told the how; milestones in tests noisy | outcome-only instruction; shared response rule moved to "How it is checked" |
| Pass@3 2/3 | agents parked client state with the global bucket | behavioural spread check on an endpoint using a global bucket |
| AVA | Retry-After cap, single TTL, missing 401 passed | bound Retry-After 90..101, per-bucket TTLs, 401/404 checked |
| AVA | key lifetime cap at ~30 s passed | M5 slow bucket, state must outlive the refill |
| AVA | cap at 400.5 s passed (M1 5000 s bucket unchecked) | two-sided TTL window on every drained long bucket; M5 bucket 40000 s |
| Pass@3 2/3 | one solver took tokens then refunded: refused requests briefly hold tokens | M3 storms: 400 refused requests with 10 fitting ones mixed in, both directions; oracle reads every shard before taking |
| local | gateway lost its port to an outgoing connection (bind(0) then reuse) | all test ports below 32768; retry gateway start on "Address already in use" |
| AVA | spread checked by counting keys per master (decoy keys pass) | pause each master in turn: only keys whose state is there may fall back; warm up first |
| Pass@8 | ApiRateLimitError on one trial (7 valid, needs 8) | infra: no file change; maintainer re-ran the failed job |

## Agent designs seen (keep as regression set)
- Correct: read-first then take with refund on race; lease-based reservations; oracle
  (client group + one slot per global, peek, take, refund, WAIT via pipeline on same connection).
- Wrong: parked slot (fails spread), early fallback (fails slow-shard), take-then-refund without
  peek (fails crowding), expiring reservations (51 of 50 under load), WAIT on a different pooled
  connection (unsafe, hard to catch), always 503 after failover.
