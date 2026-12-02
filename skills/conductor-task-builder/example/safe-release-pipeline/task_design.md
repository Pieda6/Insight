# task_design.md

## Task Information

| Task ID | backend-engineering-release-engineering-3460bd69-546fdeb5d69b |
|---|---|
| Task | Make a three-service release pipeline safe: versions, artifacts, migration, deploy, rollback |
| Workstream | Backend Release Engineering and Deployment Reliability |
| Catalog persona | P01 · Backend Engineering |
| Catalog workstream | W6 · Release Engineering |
| Secondary tags | semantic versioning, reproducible builds, expand migration, atomic deploy |
| Situation | The accounts app (api on SQLite, a static web frontend, a migration service) is released with /app/release/release.py. Production runs api 1.4.0, web 2.0.0, migrate 1.0.0 (/app/previous). The next release (api 1.5.0, web 2.1.0, migrate 1.1.0 in /app/services) renames a user's fullname to display_name. The release tool works when everything goes right, but computes wrong versions and orders them as text, produces different artifacts for the same source and overwrites shipped ones, ships a migration that breaks the running api, switches services live one at a time with no checksum, compatibility or health gate, rolls back by name, knows nothing of the fleet of nodes the app now runs on, whose members come and go and whose configs differ, and has no way to change the live release without dropping requests. The team needs the tool and the services fixed before the release goes out, with the command interface the pipeline calls kept as it is. |
| Why it is hard | Every fault passes a happy-path run. Reproducibility breaks through timestamps, gzip headers, file order, umask and ownership, each invisible until a second machine builds. The rename needs an expand step that both api versions can use at once, and the obvious one fails on the old NOT NULL column, on one-way sync, or on a runner that splits triggers at semicolons. Deploy safety is about ordering (verify before migrating, health-check the exact version, switch with one atomic step, clean up the health-check process) and about surviving a kill at any point. Rollback must follow what was really live, not the highest version or the previous name, and must not run down migrations. On a fleet, one node's config can break a release that is healthy everywhere else; a deploy must then leave every node on what it ran before, which differs per node after nodes joined, left or a deploy was killed, and must never touch a node that left the list. Serving without downtime means warming the new api, moving new requests to it, letting requests already on the old one finish and only then stopping it; restarting in place, switching before the new api is healthy or stopping the old one at once each drop requests, and the processes serve starts must not outlive it. |
| Hard milestones | M7: serve must hand traffic from one release to the next with no failed request, including slow requests in flight and persistent connections, and clean up after itself when stopped or killed. M4: a deploy has to pass every gate before touching the database or the live release and switch atomically, also when killed at random moments. |
| How it is solved | The reference solution rewrites release.py: SemVer 2.0.0 increment and precedence (also for compat.json ranges); deterministic tar (sorted entries, mtime 0, owner 0, modes 644/755, no caches) in a gzip stream without timestamp or name, published once via a hard link; deploy verifies checksums, stages all artifacts, checks compatibility, renames the complete release into the releases directory under its id, migrates, runs the release's api on a free port and requires 200 with the expected version, then swaps the current symlink with one rename and records the release as live. Rollback picks the release live before the current one from that history and runs no down migration. Migration 0003 adds display_name, backfills it and keeps both columns equal with triggers; the runner splits SQL with sqlite3.complete_statement; api 1.5.0 writes both columns. With fleet.json, deploy health-checks the release's api with every listed node's env before switching any node, then switches each node's live link with one rename and records the release once all nodes run it; status reports each node and a release only when all agree. Also valid: GNU tar with --sort=name --mtime=@0 and gzip -n, rebuilding the users table with a nullable fullname and triggers both ways, or a rolling fleet deploy that switches node by node and on a failure puts every switched node back on its own previous release (removing the link of a node that had none). serve is a reverse proxy holding PORT: it watches the live link, starts the new release's api on a free port with the node's env and waits for 200 with its version, swaps the backend for new requests under a lock, stops the old api once its in-flight count reaches zero, and starts every api with the parent-death signal so they stop with serve; a fixed grace period longer than any request also passes. |
| How it is checked | Seven tests (test_M1 to test_M7) run the delivered release tool under fresh RELEASE_ROOT directories and the services over HTTP, with the production release taken from the verifier's own copy. Expected versions come from the SemVer 2.0.0 rules, written out in the test, applied to fixed cases, the specification's precedence example and cases drawn from a seed fixed by a hash of the delivered tool, so identical submissions get identical cases. Artifacts are compared byte for byte between two builds made under different conditions. Data checks read back exact names through both api versions. Deploy checks use broken variants built by the tests (a tampered artifact of each service, apis below, at the top of and pre-release to web's range, unhealthy, crashing and wrong-version apis), random kills, and a scan for any process left by the unprivileged user that runs delivered code. Fleet checks move nodes in and out of fleet.json, build a mixed fleet, give one node a config the release's api refuses, and kill fleet deploys. Serve checks run healthz, user, slow (1.5 s) and keep-alive clients through serve across deploys, a failed deploy, a rollback and killed deploys, then stop serve with SIGTERM and kill another. All four alternative designs above pass; 45 wrong variants each fail their milestone's test. |

### Task milestones

| Milestone | M1 · Version numbers and ordering follow Semantic Versioning 2.0.0 |
|---|---|
| Phase | P1 |
| From workstream milestone | M1 |
| The ask | next-version applies the increment for the most significant pending change and resets the lower fields; versions lists built versions by SemVer precedence, including pre-releases and multi-digit fields. |
| Pass criteria | 1.4.2 with fix and feature gives 1.5.0; 1.9.3 with a breaking change gives 2.0.0; 1.4.2 with two fixes gives 1.4.3; 2.0.9 with a feature gives 2.1.0; 3.12.7 with a breaking change gives 4.0.0; 0.9.4 with a fix gives 0.9.5; eight more cases drawn from a seed fixed by a hash of the delivered release tool (bases up to 40.40.40, one to four changes) give the SemVer increment; no changes exits non-zero. Fifteen builds list as 1.0.0-alpha, 1.0.0-alpha.1, 1.0.0-alpha.beta, 1.0.0-beta, 1.0.0-beta.2, 1.0.0-beta.11, 1.0.0-rc.1, 1.0.0, 1.2.0, 1.9.0, 1.10.0, 2.0.0-rc.2, 2.0.0-rc.10, 2.0.0, 10.0.0; fourteen web versions drawn from the same seed (always including numeric, multi-digit, upper-case and longer pre-release identifiers on one core, and that core's release) list in SemVer precedence order. |
| Easily missed | The starter bumps one field without resetting the lower ones and sorts versions as text, so 1.10.0 lands before 1.9.0 and rc.10 before rc.2; both look fine on single-digit test data. |
| Test | test_M1_semver_bump_and_precedence |

| Milestone | M2 · Artifacts are reproducible and immutable |
|---|---|
| Phase | P1 |
| From workstream milestone | M2 |
| The ask | The same source builds to the same bytes under any clock, time zone, timestamps, file creation order, umask and owner; artifacts hold exactly the service's files without Python caches; a built version is never replaced. |
| Pass criteria | Two builds of api, web and migrate (the second copy recreated in reverse order on tmpfs, umask 077, random timestamps, owned by the unprivileged verifier user instead of the first copy's root owner, extra .pyc files, clock 400 days ahead) have equal sha256; the printed sha256 matches the file; the archive's files and contents equal the source minus caches; rebuilding the same content exits 0 and leaves the file unchanged; rebuilding with one changed file exits non-zero and leaves the file unchanged. |
| Easily missed | tarfile and gzip record mtimes, owners and modes by default and follow directory order; on ext4 the order happens to match, so the fault only shows on another filesystem. The starter also overwrites artifacts silently. |
| Test | test_M2_reproducible_immutable_artifacts |

| Milestone | M3 · The running api 1.4.0 and the new api share the database through the rollout |
|---|---|
| Phase | P2 |
| From workstream milestone | M3 |
| The ask | The new release's migrations must leave the schema usable by api 1.4.0 (already running) and api 1.5.0 at once, with every create and update visible through both, and must be safe to run twice. |
| Pass criteria | Users created by api 1.4.0 before the migration read back through the new api with display_name equal to fullname; ten rounds of create and update through each api read back exactly through the other; a duplicate email gives 409 through the new api; 80 concurrent creates through both apis all succeed and read back through both; a second migration run leaves the database dump unchanged; both healthz answer 200. |
| Easily missed | The shipped rename breaks api 1.4.0 at once. An added column plus backfill passes a single read but misses later writes; the new api's insert fails on the old NOT NULL fullname; triggers written correctly still fail because the runner splits SQL at every semicolon. |
| Test | test_M3_old_and_new_api_share_database |

| Milestone | M4 · Deploys are gated and atomic, also when killed |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | deploy checks checksums, web/api compatibility and the new api's health and version before the release goes live, never touches the database for a refused manifest, keeps current one complete release at all times, survives being killed, and leaves no process behind. |
| Pass criteria | The production and new releases deploy and status reports them; a watcher sampling current during a deploy never sees a mixed or missing release; artifacts of web, api and migrate each replaced after the build by another valid artifact of the same version are refused, as are apis 1.5.0-rc.1, 1.4.9 and 2.0.0 against web's >=1.5.0 <2.0.0, all with the database dump unchanged; unhealthy, crashing and wrong-version apis are refused while the live api keeps serving; after every deploy no process of the unprivileged verifier user remains except the apis the test started itself; after each of 14 deploys killed at random moments current matches one known release and its artifacts; a final deploy succeeds; api 1.10.0 with web 2.1.0 deploys and goes live. |
| Easily missed | Switching each service's link in turn, migrating before the checks, accepting any 200 from the health check, comparing versions without pre-release precedence, or leaving the health-check api running all pass a normal deploy. |
| Test | test_M4_gated_atomic_deploy |

| Milestone | M5 · Rollback returns to the release live before and keeps every write |
|---|---|
| Phase | P3 |
| From workstream milestone | M5 |
| The ask | rollback activates the release that was live before the current one, skipping failed deploys, without down migrations or data loss, and leaves the database ready for the newer release to deploy again. |
| Pass criteria | With releases rel-3 (production), a failed rel-100 and rel-20 (new), rollback makes rel-3 live; users created and renamed while rel-20 was live read back through api 1.4.0 with their latest names; writes made after the rollback read back through the new api after rel-20b deploys; rollback with only one release ever live exits non-zero and leaves it live. |
| Easily missed | Choosing the target by sorted name or version, counting a failed deploy as live, or reverting the schema on rollback all work in a simple two-release test. |
| Test | test_M5_rollback_keeps_data |

| Milestone | M6 · Fleet deploys are all-or-nothing per node and converge |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | With fleet.json, deploy makes the release live on every listed node or on none of them, health-checking with each node's env; every node keeps what it ran before on a failure (a node that ran none keeps none); unlisted nodes are never touched; status reports each node; killed fleet deploys converge on the next deploy; rollback works across the fleet. |
| Pass criteria | Two nodes take fa and status lists both; with n1 unlisted and n3 joining empty, status gives release null, a deploy of fb changes n2 and n3 only and n1 stays on fa; with n1 back the mixed fleet reports null; a release whose api refuses n3's env (ACCOUNTS_POOL_SIZE 0) fails and leaves n1 on fa, n2 and n3 on fb, all complete, no process left, both live apis healthy; with an empty n4 first in the list the same failure leaves n4 without a live link; after fixing n3's config the same release goes live on all four nodes; after 10 fleet deploys killed at random every node is one complete release and the next deploy puts all four on it; rollback after one more deploy returns all four nodes to the release before it. |
| Easily missed | Health-checking once instead of with each node's env, walking the nodes directory instead of fleet.json, reverting every node to the fleet's last release instead of its own, or giving a node that had nothing the previous release all pass a fleet whose nodes never changed. |
| Test | test_M6_fleet_all_or_nothing |

| Milestone | M7 · serve hands traffic between releases with no failed request |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | serve PORT serves the live release on PORT; when deploys, rollbacks or killed deploys change it, new requests reach the new release within 2 s and no request fails, including slow requests in flight and persistent connections; on SIGTERM or when killed, every process it started stops. |
| Pass criteria | With six clients on PORT (two healthz, users create/read/duplicate, two 1.5 s slow requests, one keep-alive), across deploys blue to green and back, a failed deploy of an unhealthy api, a rollback, 4 deploys killed at random and a final deploy: zero failed requests, healthz answers only the new version from 2 s after each change for a full second, at least one slow request in flight at a switch, at least 10 slow, 200 healthz and 100 keep-alive answers; no process outside serve; after SIGTERM serve exits within 20 s and nothing it started is left; after a second serve is killed nothing it started is left. |
| Easily missed | Restarting the api in place, switching before the new api answers with its version, stopping the old api while requests are still on it, turning 4xx answers into errors, or starting apis that survive serve all work when nobody is sending requests at the moment of a change. |
| Test | test_M7_serve_without_downtime |
