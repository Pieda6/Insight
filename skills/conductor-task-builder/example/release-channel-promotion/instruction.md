`/app/relctl/relctl.py` is the tool every pipeline machine uses to publish service releases to the release registry and move them through the `dev`, `staging` and `prod` channels. The registry is an object store at the URL in the environment variable `REGISTRY_URL`; /app/store/README.md describes its HTTP API, and `python3 -m store --port PORT` (run from /app/store) starts a local copy. relctl works when one person runs it against a healthy store. Fix it so that everything below holds. Its commands, arguments, outputs and the registry layout stay as described here.

## Registry layout

- `blobs/<sha256>`: a file's bytes, under the sha256 hex digest of those bytes.
- `releases/<service>/<version>.json`: the manifest `{"service": ..., "version": ..., "files": {"<path relative to the release directory>": "<sha256>", ...}}`, listing every file of the release directory.
- `channels/<service>/<channel>.json`: `{"version": <current version>, "history": [{"action": "promote" | "rollback", "version": <version the channel then held>, ...}, ...]}`, oldest entry first. Entries may carry more fields.

A version is published once its manifest exists.

## Commands

- `relctl.py publish DIR`: publishes the release in DIR as service `<last path component of DIR>` at the version in `DIR/VERSION`.
- `relctl.py promote SERVICE VERSION CHANNEL`
- `relctl.py rollback SERVICE CHANNEL`
- `relctl.py versions SERVICE`: prints SERVICE's published versions, one per line.
- `relctl.py status SERVICE`: prints `{"dev": <version or null>, "staging": ..., "prod": ...}`.

Every command exits 0 when it did what it was asked (or that was already done) and non-zero otherwise.

## Requirements

1. versions prints every published version of SERVICE, lowest first by Semantic Versioning 2.0.0 precedence, which also decides which of two versions is older.
2. A manifest appears only once every blob it lists is stored with exactly those bytes. Publishing a version again with the same content succeeds and leaves the release complete: its manifest as it was and every blob it lists stored with exactly those bytes. With different content it fails, leaving the published release as it was.
3. Channels hold only intact releases, in pipeline order: a channel only ever points at a published version whose blobs are all stored with their bytes; a version reaches staging only after it has been on dev, and prod only after it has been on staging; and a promotion never takes a channel to an older version (going back is what rollback is for). promote moves CHANNEL to VERSION with one promote entry, or, when that would break one of these, fails and changes nothing. Promoting the version a channel already holds succeeds and changes nothing.
4. rollback undoes the channel's latest promotion that is still in effect (rolling back twice undoes the last two): the channel goes back to the version it held before that promotion, with one rollback entry. When there is no earlier version to go back to, or going back would break requirement 3, rollback fails and changes nothing.
5. Any number of relctl commands run at the same time, on machines that share nothing but the store. The registry always ends as if they had run one after another in some order, each counted once, and each command's exit status says whether it took effect.
6. All of this holds while the store misbehaves as its README describes: 503 answers, connections dropped before or after a request was carried out, slow answers and short list pages. relctl keeps trying until it knows the outcome.
7. A relctl process killed at any moment leaves nothing visible in the registry that breaks requirements 2 to 4, and later commands still work.

## How it is checked

Tests run relctl against their own copy of the store, also with its faults switched on, with many relctl processes at once and with processes killed at random moments, and read the registry back directly.
