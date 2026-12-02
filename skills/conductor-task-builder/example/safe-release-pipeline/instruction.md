/app holds the accounts application and the tool its release pipeline runs. The application has three services, each a directory with a VERSION file: `api` (HTTP API on SQLite), `web` (static frontend; `compat.json` lists the api versions it works with) and `migrate` (database migrations). `/app/previous` is the release in production today (api 1.4.0, web 2.0.0, migrate 1.0.0). `/app/services` is the next release (api 1.5.0, web 2.1.0, migrate 1.1.0), in which a user's `fullname` became `display_name`.

The release tool, `/app/release/release.py`, is not safe to release with. Fix the tool and the services so that everything below holds. Any file under /app may change; the commands, their arguments and outputs, the services' HTTP interfaces and the way services are started stay as described here.

## Commands

All commands take the release area from the environment variable `RELEASE_ROOT` (created when missing). The database is the SQLite file `app.db` in its `data` directory.

- `release.py next-version DIR`: prints the next version of the service in DIR, from the released version in DIR/VERSION and the pending changes in `DIR/changes/*.json` (each `{"type": "breaking" | "feature" | "fix", ...}`). Exits non-zero when there are no changes.
- `release.py versions SERVICE`: prints every version built for SERVICE, one per line, lowest first.
- `release.py build DIR`: builds the service in DIR (its name is DIR's last path component, its version DIR/VERSION) into `$RELEASE_ROOT/artifacts/<service>/<version>.tar.gz` and prints `{"service", "version", "sha256", "path"}` as JSON on its last line.
- `release.py deploy MANIFEST`: MANIFEST is `{"release": "<id>", "services": {"api": {"version", "sha256"}, "migrate": {...}, "web": {...}}}`, naming built artifacts. Brings the database up to date with the release's migrate service and makes the release live: `$RELEASE_ROOT/current/<service>/` is that service's unpacked artifact. Exits 0 only when the release is live.
- `release.py rollback`: makes the release that was live before the current one live again.
- `release.py status`: prints `{"release": <id or null>, "services": {"<service>": "<version>", ...}}` for the live release; with a fleet it also prints `"nodes": {"<node>": <id or null>, ...}`, and gives a release and its services only when every listed node runs it (otherwise null and `{}`).
- `release.py serve PORT [NODE]`: serves the live release (with a fleet, node NODE's) on 127.0.0.1:PORT until it gets SIGTERM, running that release's api with the node's env. Clients of PORT see the api's HTTP interface.

The app may run on a fleet of nodes that share the database. Then the file `fleet.json` in the release area lists them, `{"nodes": [{"name": "<node>", "env": {"<VAR>": "<value>", ...}}, ...]}`, each node's live release is `$RELEASE_ROOT/nodes/<node>/current` (one release, as `current` is without a fleet), and on each node the api runs with that node's `env` added to its environment. Nodes join the list with no release and leave it; a node not in the list is not part of the fleet. Without fleet.json there is a single node, `$RELEASE_ROOT/current`.

Services run from an unpacked artifact directory: `python3 -m api --db PATH --port PORT` and `python3 -m migrate --db PATH` (their code is in /app/services/api/api/__main__.py and /app/services/migrate/migrate/__main__.py).

## Requirements

1. Versions follow Semantic Versioning 2.0.0: next-version applies its increment rules for the most significant pending change, and versions orders by its precedence rules.
2. Building the same source gives a byte-identical artifact whatever the clock, time zone, file timestamps, file creation order, umask or file owner. An artifact holds every file of the service directory except `__pycache__` directories and `.pyc` files. A built artifact never changes: building the same version again succeeds and leaves it untouched when the content is the same, and fails (non-zero exit) leaving it untouched when the content differs.
3. From the moment the new release's migrations have run, api 1.4.0 (as in /app/previous/api, possibly already running) and the new api can serve the same database at the same time, also under concurrent writes, and every user created or updated through either one reads back the same through the other. Running the migrations again changes nothing.
4. A deploy makes the release live only if every artifact matches its manifest sha256, the web artifact's `compat.json` accepts the release's api version, and the release's api answers `GET /healthz` with status 200 and its own version. Otherwise deploy exits non-zero and the previous release stays live and keeps working; when the manifest is refused for checksum or compatibility, the database is not touched. At every moment, also while a deploy runs and after a deploy is killed at any point, `$RELEASE_ROOT/current` is one complete release, and later deploys still work. Deploy leaves no process running (what serve runs is serve's).
5. Rollback needs no rebuild, never loses or reverts data written while the newer release was live, and leaves the database usable by the newer release so that it can be deployed again. A release whose deploy failed was never live. With no earlier release, rollback exits non-zero and changes nothing.
6. With a fleet, requirements 4 and 5 hold for every node, and a deploy makes the release live on every listed node or on none of them: if the api fails its health check with any node's env, every node keeps the release it ran before (a node that ran none keeps none). After a deploy is killed, the next deploy brings every listed node to its release.
7. serve never fails a request. When a deploy, a rollback or a killed deploy changes the live release, requests to PORT reach the new release within 2 seconds, and every request is answered as the live api answers it, also requests already in progress when the release changes and requests on persistent connections. When serve gets SIGTERM or is killed, every process it started stops.

## How it is checked

Tests copy the service directories, build them with your tool under fresh `RELEASE_ROOT`s, write their own manifests, run api 1.4.0 (from their own copy of /app/previous) and the new api over HTTP, build broken variants of the services, run fleets whose nodes join, leave and differ in config, send steady traffic (slow requests included) through serve while releases change, and kill deploys at random moments.
