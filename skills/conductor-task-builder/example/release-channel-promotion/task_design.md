# task_design.md

## Task Information

| Task ID | backend-engineering-release-engineering-3460bd69-546fdeb5d69b |
|---|---|
| Task | Make the release registry tool correct on a shared object store that fails ambiguously |
| Workstream | Backend Release Engineering and Deployment Reliability |
| Catalog persona | P01 · Backend Engineering |
| Catalog workstream | W6 · Release Engineering |
| Secondary tags | artifact registry, conditional writes, idempotency under lost answers, SemVer precedence |
| Situation | Every pipeline machine runs /app/relctl/relctl.py to publish releases (blobs plus a manifest) to the registry, an S3-style object store, and to promote them through dev, staging and prod or roll them back. The store is shared and misbehaves: 503 answers, connections dropped before or after a request was carried out, slow answers, short list pages. relctl works for one person on a healthy store, but it writes the manifest before its blobs, overwrites published releases, trusts damaged blobs, lists one page with a prefix that matches other services, orders versions as text, ignores channel order, read-modify-writes channel documents without a condition, never retries, and rolls back to the previous history entry. The registry layout and the command interface are what other tools rely on and stay as they are. |
| Why it is hard | Every fault passes a single-user run on a healthy store. Concurrent promoters need compare-and-swap on the channel document with the history inside it. A write whose answer is lost may have happened: a retried rollback that already landed rolls back twice, and a 412 after a lost answer is not a conflict but possibly the command's own write; the command must find out from the store, which needs something that identifies its write. Create-only publishing must still accept its own earlier attempt and refuse other content, check existing blobs against their key (also when publishing a release again, which restores it), and never show a manifest before its blobs; rollback, like promote, must not move a channel onto a release whose blobs are no longer intact. Listings must follow next through short pages with the exact service prefix and order by SemVer precedence. |
| Hard milestones | M4: through a store that drops answers after carrying out writes, every promotion and rollback must take effect exactly once and exit 0 exactly when it did, which a retry loop without a way to recognise its own write gets wrong. M3: concurrent promotions must lose no update and record each change once, which needs conditional writes on the channel document. |
| How it is solved | The reference relctl.py retries 503 answers and broken connections but decides outcomes by reading the store. publish reads the manifest first (same content: only restore its blobs), stores blobs with create-only or compare-and-swap writes after comparing existing bytes with the key, then creates the manifest and, on 412, compares the stored one. promote verifies the manifest and every blob, the channel below and SemVer precedence, then appends an entry with an operation id using compare-and-swap on the channel document; rollback pops the promotions still in effect the same way, after verifying the release it goes back to. After a failed or lost write a command re-reads the channel and stops if its operation id is there. versions follows next until null under the prefix releases/ plus the service name and a slash, and sorts by precedence. Other page sizes, backoff schedules or field names for the operation id also pass. |
| How it is checked | Six tests (test_M1 to test_M6) run the delivered relctl as an unprivileged user against the verifier's own store and read the registry through an admin view that bypasses faults. Expected listings come from SemVer 2.0.0 precedence written out in the test; expected channel histories and exit codes come from a model of serial execution. Faults are seeded; concurrency runs on a slow store so read-modify-write cycles overlap; killed commands are checked against registry invariants after every kill. The reference passes; 25 wrong variants each fail their milestone's test and a variant with other page sizes and backoff passes. |

### Task milestones

| Milestone | M1 · Release listings are complete and ordered by SemVer precedence |
|---|---|
| Phase | P1 |
| From workstream milestone | M1 |
| The ask | versions SERVICE prints every published version of SERVICE, and only SERVICE's, lowest first by SemVer 2.0.0 precedence, following every list page. |
| Pass criteria | With pages of at most 4 keys that are often shorter, billing's versions (7 fixed, including 1.9.0, 1.10.0, 1.10.0-rc.2, 1.10.0-rc.10 and 1.10.0-alpha, plus 18 drawn from a seed fixed by a hash of the delivered tool, always including numeric, multi-digit, upper-case and longer pre-release identifiers) print in precedence order; billing-api's three versions are not among them and print as 0.1.0, 1.9.1, 3.0.0. |
| Easily missed | Reading one page, stopping at the first page shorter than asked, listing with the prefix releases/billing (which also matches billing-api), or sorting version strings. |
| Test | test_M1_versions_complete_and_ordered |

| Milestone | M2 · Publishing is immutable, idempotent and never exposes a manifest before its blobs |
|---|---|
| Phase | P1 |
| From workstream milestone | M2 |
| The ask | publish stores every file's blob with exactly its bytes before the manifest appears; the same content again succeeds, leaves the manifest unchanged and restores its blobs, other content for a published version fails and leaves it as it was, also through a failing store. |
| Pass criteria | The manifest of payments 1.2.0 lists every file with its sha256 and each blob holds those bytes; republishing leaves the whole registry byte-identical; other content as 1.2.0 exits non-zero with the manifest unchanged; a blob planted under the right key with other bytes is repaired when 1.3.0 is published; after one blob of 1.2.0 is damaged and one deleted, publishing 1.2.0 again restores both and leaves its manifest unchanged; on a store with 25 ms delays a watcher never sees a manifest whose blobs are missing or wrong; through a store with 30 percent faults 8 publishes and 3 republishes (one over a damaged blob) exit 0, a conflicting publish exits non-zero, and every manifest is exact. |
| Easily missed | Writing the manifest first, overwriting with an unconditional write, taking an existing blob on trust, stopping a republish as soon as the manifest matches, treating 412 on the manifest as a conflict when the earlier attempt landed, or not retrying 503 and dropped connections. |
| Test | test_M2_publish_immutable_and_idempotent |

| Milestone | M3 · Promotions follow the channel rules and lose no concurrent update |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | promote moves a channel only to a published, intact version that has been on the channel below and is higher by precedence; the current version is a no-op; concurrent promotions are serializable and recorded once. |
| Pass criteria | Unpublished 9.9.9, 1.0.0 straight to staging, damaged 1.1.0 and 1.2.0 after 1.10.0 exit non-zero without a change; 1.0.0, 1.2.0-rc.1 and 1.10.0 enter dev (history exactly those three), 1.10.0 again is a no-op, 1.2.0-rc.1 cannot enter prod, 1.10.0 reaches staging then prod and status shows it on all three; in 3 rounds of 16 concurrent promotions on a store with 60 ms delays, the highest version's promotion exits 0, the promotions that exited 0 are exactly the recorded ones, none twice, histories rise in precedence and the channel ends at the highest; 12 concurrent promotions of the same version all exit 0 and record one entry. |
| Easily missed | An unconditional read-modify-write of the channel document (each command exits 0, some entries are lost), comparing version text, skipping blob verification or channel order, or appending an entry for the current version. |
| Test | test_M3_promotion_rules_and_concurrency |

| Milestone | M4 · Through ambiguous store failures every change happens once and exit codes are true |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | With 503 answers, connections dropped before or after writes and slow answers, each promote and rollback takes effect exactly once and exits 0 exactly when it took effect; concurrent commands through that store lose nothing. |
| Pass criteria | 27 promotes and rollbacks run one at a time through a store with 35 percent faults: after each, the exit code and the channel's full history equal a model of serial execution; then 10 promotions and 4 rollbacks at once through the same store: the rollbacks recorded equal those that exited 0 and the promotions recorded equal those that exited 0, and the history replays; then 20 rollbacks in a row over 21 promotions through a store failing half of all requests each exit 0 and add exactly one entry, ending at 6.0.0. |
| Easily missed | Retrying a rollback without recognising that its first attempt landed (two rollbacks recorded), treating a 412 after a lost answer as failure, or reporting failure when the answer to an applied write was lost. |
| Test | test_M4_ambiguous_failures_change_once |

| Milestone | M5 · Rollback undoes exactly the latest promotion still in effect |
|---|---|
| Phase | P3 |
| From workstream milestone | M5 |
| The ask | rollback returns the channel to the version before its latest promotion still in effect (undone promotions stay undone), records one entry, ignores precedence, and fails without a change when nothing is left or the release it would go back to is no longer intact; concurrent rollbacks each undo one promotion. |
| Pass criteria | 16 promotes and rollbacks on web match the model's history and exit codes step by step, including three rollbacks in a row, a rollback with one promotion left failing, and promotions after rollbacks; status shows the model's version; rollbacks onto shop 1.1.0 (a damaged blob) and 1.0.0 (a deleted blob) exit non-zero with the channel byte-identical, then succeed once that release is published again; on a store with 60 ms delays, 8 concurrent rollbacks over 6 promotions give exactly 5 successes, 5 rollback entries back to 4.0.4, 4.0.3, 4.0.2, 4.0.1, 4.0.0, and the channel at 4.0.0. |
| Easily missed | Going back to the previous history entry (which may be a rolled-back version) or to the highest older version instead of undoing the latest promotion still in effect, or going back to a release whose blobs were lost since it was promoted. |
| Test | test_M5_rollback_undoes_promotions_in_effect |

| Milestone | M6 · Killed commands leave a consistent registry and later commands work |
|---|---|
| Phase | P3 |
| From workstream milestone | M4 |
| The ask | A relctl process killed at any moment leaves nothing visible that breaks the publishing, promotion or rollback rules, and later commands still work. |
| Pass criteria | On a store with 30 ms delays, 14 publish, promote and rollback commands are killed at random moments; after each kill every manifest's blobs exist with their bytes, every channel history replays to its version, every held version is published and channel order holds; afterwards all 8 kiosk releases republish, promotions in order succeed or fail only when older than the channel, 5.7.0 reaches staging and status shows dev and staging at 5.7.0. |
| Easily missed | Writing the channel's version and its history in two steps, or a manifest before its blobs, which leave a broken registry when killed in between. |
| Test | test_M6_killed_commands_leave_consistent_registry |
