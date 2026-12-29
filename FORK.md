# Overslash fork of fast-mcp-telegram

This repository is [fast-mcp-telegram](https://github.com/leshchenko1979/fast-mcp-telegram)
(MIT) plus a short series of commits that add a **hosted mode**: one process
serving many Overslash tenants behind a shared gateway key. Everything else is
upstream's. The contract follows `docs/design/hosted-runtimes.md` (Phase 0) in
Overslash; `whatsapp-mcp-docker` implements the same contract for WhatsApp.

`master` is always **an upstream release tag + our commits**, nothing else.
Our code lives in new files where possible (`src/hosted/`, `tests/hosted/`,
`scripts/fork/`, `fork/`, `.github/workflows/fork-*.yml`, this file), so a
rebase touches few upstream lines.

| Commit | Upstream files touched |
|---|---|
| `fix(auth): accept S3 sessions whose local copy was evicted` | `src/server_components/auth.py`, `src/s3_session.py` (offered upstream) |
| `feat(hosted): multi-tenant gateway mode` | none |
| `feat(server): call the hosted-mode hooks` | `src/server.py` (4 calls) |
| `build(docker): include S3 support and default telemetry off` | `Dockerfile` (2 lines) |
| `ci: fork workflows and rebase script` | none |
| `docs: describe the fork` | none |
| `feat(hosted): two-step verification password for pairing` | none |
| `feat(hosted): Postgres session storage` | `Dockerfile` (one install step) |
| `ci: release-please for fork releases` | none |
| `fix(hosted): create SESSION_DIR at startup on every backend` | none |
| `fix(docker): apply Alpine security updates over the base image` | `Dockerfile` (1 line) |

Merge pull requests with **rebase merging** only (the repository allows nothing
else), so every commit stays separate and linear on top of the upstream tag.

## Hosted mode

Off unless `HOSTED_MODE=true`. Requires `SERVER_MODE=http-auth` (the image's
default) and refuses `BOT_API_TOKEN` and `ACL_ENABLED`.

| Variable | Default | Meaning |
|---|---|---|
| `HOSTED_MODE` | `false` | Turn hosted mode on. |
| `GATEWAY_KEY` / `GATEWAY_KEY_FILE` | — | Required, ≥ 32 characters. Every request but `GET /health` must send it as `X-Gateway-Key` (compared in constant time), or gets `401 gateway_key`. |
| `MAX_SESSIONS` | `20` | Stored sessions (paired or not). Past it, a new token gets `503 session_limit`. |
| `SESSION_IDLE_TTL` | unset (never) | Delete sessions idle this long (`720h`, `30d`; ≥ `1h`). Paired sessions count from their last use, unpaired ones from creation. Paired sessions are logged out of Telegram first. |
| `LOCK_WAIT` | `0` | How long a new process waits for the store's owner lock (rolling deploys). `0` refuses to start if another process holds it. |
| `LOCK_LEASE_TTL` | `30s` | S3 and Postgres: lease lifetime (Postgres: how often the lock is checked, every third of it, and how long a check may fail). |
| `DATABASE_URL` / `DATABASE_URL_FILE` | unset | Store sessions in Postgres (`postgres://user:pass@host:5432/db?sslmode=require`). Creates its two tables if missing. Not together with `S3_SESSION_STORAGE`. |
| `PAIRING_TTL` | `5m` | How long a QR pairing stays open (codes rotate inside it). |
| `MAX_ACTIVE_SESSIONS` | `10` | Upstream's: connected Telegram clients. Over it the least recently used one is disconnected (and, on S3, written back); its stored session is kept. |
| `MAX_IDLE_TIME` | `1800` | Upstream's: disconnect clients idle this many seconds (the session is kept). |
| `S3_SESSION_STORAGE`, `AWS_S3_BUCKET` | off | Store sessions in S3-compatible object storage instead of `SESSION_DIR`. Set `AWS_ENDPOINT_URL` for non-AWS endpoints. The backend must honour conditional writes (`If-None-Match`/`If-Match`; AWS S3, MinIO, Cloudflare R2 do); startup checks and refuses otherwise. |
| `SESSION_DIR` | `~/.config/fast-mcp-telegram` | Local session directory (only a working copy with S3 or Postgres). Created at startup if missing. On Cloud Run use a writable path such as `/tmp/sessions`. |
| `API_ID`, `API_HASH` | — | The deployment's Telegram application (my.telegram.org). |

### What a request goes through

1. `GET /health` (also `/healthz`) → `{"status": "ok"}` (or `"starting"`
   while waiting for the lock). No key, no session details. `/mcp` is served
   as an alias of `/v1/mcp`, the paths Overslash's gateway contract uses.
2. `X-Gateway-Key` must match → else `401 gateway_key`. This covers
   `/v1/mcp`, `/mtproto-api/*`, `/v1/attachments/*` and `/.well-known/*`.
3. `/setup*`, `/download-config/*` and `/v1/url_auth/*` do not exist → `404`.
4. Until this process owns the store → `503 starting` (`Retry-After: 5`).
5. `Authorization: Bearer <token>`, 32–512 characters of `A-Z a-z 0-9 - . _ ~`
   with at least 8 distinct ones → else `401 invalid_token`. The token is
   replaced by its session id, `base64url(SHA-256(token))`, before anything
   else runs. Files, objects, cache keys and log lines only ever see that id;
   the raw token, or a prefix of it, is never stored or logged.
6. On `/v1/mcp` an unknown token creates an **unpaired** session. Other routes
   never create one (`401 unknown_session`) and refuse unpaired ones
   (`403 not_paired`).

### Tools

Upstream's Telegram tools answer `not_paired` until the session is paired.
`report_issue` is removed, and telemetry is off (`DO_NOT_TRACK=1`) in hosted
mode: nothing about tenants goes to upstream's collector.

- `pairing_start` → `{"status": "awaiting_scan", "code": "tg://login?token=…", "timeout_ms", "pairing_expires_in_s"}`.
  Show `code` as a QR code; scan it in Telegram › Settings › Devices › Link
  Desktop Device. `already_paired` if the session is paired.
- `pairing_complete(wait_seconds=60)` blocks until the state changes:
  `awaiting_scan` with a **new** `code` when Telegram rotated it, `success`
  (`user_id`, `username`, `name`), `password_required` (two-step verification
  is on and no password was sent; nothing is stored), `password_invalid`
  (Telegram rejected it; nothing is stored), `timeout`, `error`, or
  `not_pairing`. A scan completes the pairing even if nobody calls this.
- `session_close(confirm=true)` → `{"closed": true, "remote_logout": bool}`.
  Logs out of Telegram (the device disappears from the account) and deletes the
  stored session. The next call with the same token starts a new, unpaired
  session.

### Two-step verification

For an account with two-step verification, send its password in an
`X-Telegram-Password` header (UTF-8, at most 1024 bytes) on `pairing_start`
and/or `pairing_complete`. Overslash does this from the instance's optional
`telegram_2fa_password` credential.

- The middleware takes the header off **every** request before anything else
  sees it, so no tool, log line or upstream code can read it.
- Only an unpaired session on `/v1/mcp` keeps it, in memory, for at most one
  pairing window (`PAIRING_TTL`). It is dropped when the pairing ends, on
  `session_close`, or when the window passes; never written anywhere.
- It is used once, only if Telegram asks for it after the scan. Telethon turns
  it into an SRP proof (`auth.checkPassword`); the password itself never goes
  to Telegram. A wrong one ends the pairing with `password_invalid` rather
  than retrying, since Telegram rate-limits wrong guesses.

Telegram docs: [two-step verification (SRP)](https://core.telegram.org/api/srp),
[QR login](https://core.telegram.org/api/qr-login).

### One owner per store

Telegram can revoke a session used from two places at once, so only one
process serves a store:

- **Local disk:** `flock` on `SESSION_DIR/hosted/owner.lock`. This only
  excludes processes on the same host (or sharing a filesystem with working
  `flock`).
- **Postgres:** `pg_try_advisory_lock` on the one connection every query
  uses, checked in `pg_locks` every `LOCK_LEASE_TTL / 3`. If the connection
  drops, Postgres releases the lock and the process never reconnects: every
  later write fails, the check fails, and it exits as below.
- **S3:** a lease object `hosted/owner.lock`, taken with `If-None-Match: *`,
  renewed with `If-Match` every `LOCK_LEASE_TTL / 3`, taken over only after it
  expires, and expired on shutdown so the next owner starts at once. A process
  that fails to renew it disconnects every client at once, writes nothing back
  and exits.

With `LOCK_WAIT`, a new revision answers `/health` while it waits and takes
over when the old one stops, after the old one has written every session back.

### Storage layout

| | Local disk | S3 | Postgres |
|---|---|---|---|
| Telethon session | `SESSION_DIR/<id>.session` | object `<id>.session` (cached at `SESSION_DIR/<id>.session`) | `hosted_session_data` row (bytea; cached likewise) |
| Session record (timestamps only) | `SESSION_DIR/hosted/<id>.json` | object `hosted/<id>.json` | `hosted_sessions` row |
| Owner lock | `SESSION_DIR/hosted/owner.lock` | object `hosted/owner.lock` | advisory lock |

Postgres reuses upstream's remote-storage path: with `DATABASE_URL`, hosted
mode turns upstream's `S3_SESSION_STORAGE` switch on and points the
`src.s3_session` storage functions (`download`, `upload`, `delete`, `exists`,
`health_check`, …) at Postgres, so upstream's load-on-connect and
write-back-on-eviction run unchanged. `asyncpg` is pinned in
`fork/requirements.txt` (hash-locked, `uv pip compile --universal
--generate-hashes`) rather than in `pyproject.toml`/`uv.lock`, which stay
upstream's; the Dockerfile and CI install it after `uv sync`.

Upstream's mtime-based `TELEGRAM_INACTIVE_SESSION_DAYS` sweep is off in hosted
mode; `SESSION_IDLE_TTL` replaces it on every backend.

Tests run on disk and fake S3 always, and on Postgres too when
`TEST_DATABASE_URL` names a disposable database (CI starts one); those tests
drop the hosted tables.

### Running it locally

```bash
docker build -t fast-mcp-telegram:hosted .
docker run --rm -p 8000:8000 -v "$PWD/sessions:/data" \
  -e HOSTED_MODE=true -e GATEWAY_KEY="$(openssl rand -hex 32)" \
  -e SESSION_DIR=/data -e API_ID=... -e API_HASH=... \
  fast-mcp-telegram:hosted
```

Then, with any 32+ character token, `tools/call pairing_start` on
`http://localhost:8000/v1/mcp` with `X-Gateway-Key` and `Authorization: Bearer
<token>`, scan the code, `pairing_complete`, restart the container (still
paired), and `session_close`.

## Upstream workflows

Disabled in this repository's Actions settings (`gh workflow disable`), so
they never run here even though their files stay unchanged for rebasing:

- `deploy.yml` (upstream's lint/test/build/push/deploy to their VDS),
- `deploy-collector.yml` (their telemetry collector),
- `publish.yml` (PyPI), `publish-registry.yml` (MCP registry).

`fork-ci.yml` runs the same lint and tests plus an image build. If upstream
adds a workflow, the rebase report lists it; disable it before `master` moves.

## Rebasing onto a new upstream release

`fork-upstream-rebase.yml` runs daily (and on demand, optionally with a
`target` tag or branch). It rebases our commits onto the latest upstream
release in branch `upstream-rebase/<tag>`, runs the tests, and opens one issue
per upstream release with the result. It reports conflicts instead of
resolving them, and never moves `master` or publishes anything.

Upstream code is treated as untrusted: the job that runs the tests has no
token and no secret, and the job that pushes the branch and writes the issue
never runs anything from it. Pushing needs the `FORK_REBASE_TOKEN` secret
(fine-grained, contents + workflows write) when the upstream range changes
workflow files, which `GITHUB_TOKEN` may not push; without it the issue still
has the result. A range that **adds** an upstream workflow is never pushed (a
push with that token would run it): disable the new workflow first.

The same steps by hand:

```bash
git remote add upstream https://github.com/leshchenko1979/fast-mcp-telegram.git  # once
git fetch origin
git checkout master && git reset --hard origin/master
scripts/fork/rebase-onto-upstream.sh            # or: … 0.48.0
```

The script fetches upstream tags into `refs/upstream-tags/*`, so upstream can
never move one of ours, and leaves you on the rebase branch. On
`status=conflict` it has aborted; redo the rebase by hand and resolve, keeping
each fork commit separate:

```bash
git checkout -B upstream-rebase/0.48.0 origin/master
git rebase --onto refs/upstream-tags/0.48.0 refs/upstream-tags/0.47.1  # new base, old base
# fix conflicts, `git add`, `git rebase --continue`, repeat
# then the release base commit the script adds after a clean rebase:
#   last-release-sha in fork/release-please-config.json = the new upstream tag's commit,
#   git commit -m "chore(fork): rebase onto upstream 0.48.0" -m "Release-As: 0.48.0-overslash.1"
uv sync --frozen --all-extras --dev
uv pip install --require-hashes --no-deps -r fork/requirements.txt
uv run ruff check && uv run ruff format --check
uv run pytest -m "not integration" && uv run pytest collector/tests -m "not e2e"
```

To adopt a rebased branch (a person, after review):

```bash
git push --force-with-lease=master:<old master sha> origin upstream-rebase/0.48.0:master
```

This is the one place `master` is force-pushed, and only to replace it with
the same commits on a newer base. Then disable any new upstream workflow, and
merge the release pull request release-please opens.

## Releases and images

Releases are named after the upstream version they are based on:
`<upstream>-overslash.<n>`, e.g. `0.47.1-overslash.1`, then the next fork
change on the same base `0.47.1-overslash.2`, and after a rebase
`0.48.0-overslash.1`.

release-please cuts them, as in `whatsapp-mcp-docker`. On every push to
`master`, `fork-release-please.yml` keeps a `chore(master): release …` pull
request with the next version and `fork/CHANGELOG.md`. **Merging that pull
request is the release**: release-please tags it and creates the GitHub
release, then dispatches `fork-release.yml`. Configuration is in `fork/`
(`release-please-config.json`, `.release-please-manifest.json`,
`version.txt`), so upstream's `pyproject.toml` version is never touched.

- Prerelease versioning with `prerelease-type: overslash`: a `fix:` or `feat:`
  bumps `<n>` (upstream is 0.x, so `feat` does not bump the minor). A breaking
  change would bump the minor; `fork-release.yml` then refuses the tag, as it
  no longer sits on the upstream tag it names. Fix that with a `Release-As:`
  commit.
- `last-release-sha` is the upstream release `master` sits on, so after a
  rebase release-please reads only our commits, not upstream's history. The
  rebase script adds a `chore(fork): rebase onto upstream <tag>` commit that
  moves it and carries `Release-As: <tag>-overslash.1`.
- The repository needs "Allow GitHub Actions to create and approve pull
  requests" (Settings → Actions → General).

`fork-release.yml` (also run by pushing a tag by hand, or dispatching with an
existing tag) checks that the tag sits on the upstream tag it names, runs the
tests, builds `linux/amd64` and `linux/arm64`, pushes
`ghcr.io/angel-manuel/fast-mcp-telegram:<tag>` (and
`docker.io/angelmanuel/fast-mcp-telegram:<tag>` when `DOCKERHUB_USERNAME` /
`DOCKERHUB_TOKEN` are set), and appends the manifest digest to the GitHub
release. Overslash pins that digest; Cloud Run pulls it from Docker Hub. A
new GHCR package is private until made public in its package settings.

## Upstream contributions

Generally useful fixes go upstream too, to keep this series short. When
upstream merges one, the rebase drops our copy (or the conflict shows it is
now redundant).

- S3 sessions evicted from the cache were reported as unregistered: our first
  commit, offered upstream.
