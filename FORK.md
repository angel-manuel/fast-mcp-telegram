# Overslash fork of fast-mcp-telegram

This repository is [fast-mcp-telegram](https://github.com/leshchenko1979/fast-mcp-telegram)
(MIT) plus a short series of commits that add a **hosted mode**: one process
serving many Overslash tenants behind a shared gateway key. Everything else is
upstream's. The contract follows `docs/design/hosted-runtimes.md` (Phase 0) in
Overslash; `whatsapp-mcp-docker` implements the same contract for WhatsApp.

`master` is always **an upstream release tag + our commits**, nothing else.
Our code lives in new files where possible (`src/hosted/`, `tests/hosted/`,
`scripts/fork/`, `.github/workflows/fork-*.yml`, this file), so a rebase
touches few upstream lines.

| Commit | Upstream files touched |
|---|---|
| `fix(auth): accept S3 sessions whose local copy was evicted` | `src/server_components/auth.py`, `src/s3_session.py` (offered upstream) |
| `feat(hosted): multi-tenant gateway mode` | none |
| `feat(server): call the hosted-mode hooks` | `src/server.py` (4 calls) |
| `build(docker): include S3 support and default telemetry off` | `Dockerfile` (2 lines) |
| `ci: fork workflows and rebase script` | none |
| `docs: describe the fork` | none |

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
| `LOCK_LEASE_TTL` | `30s` | S3 only: lease lifetime; renewed every third of it. |
| `PAIRING_TTL` | `5m` | How long a QR pairing stays open (codes rotate inside it). |
| `MAX_ACTIVE_SESSIONS` | `10` | Upstream's: connected Telegram clients. Over it the least recently used one is disconnected (and, on S3, written back); its stored session is kept. |
| `MAX_IDLE_TIME` | `1800` | Upstream's: disconnect clients idle this many seconds (the session is kept). |
| `S3_SESSION_STORAGE`, `AWS_S3_BUCKET` | off | Store sessions in S3-compatible object storage instead of `SESSION_DIR`. Set `AWS_ENDPOINT_URL` for non-AWS endpoints. The backend must honour conditional writes (`If-None-Match`/`If-Match`; AWS S3, MinIO, Cloudflare R2 do); startup checks and refuses otherwise. |
| `SESSION_DIR` | `~/.config/fast-mcp-telegram` | Local session directory (also the cache in S3 mode). On Cloud Run use a writable path such as `/tmp/sessions`. |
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
- **S3:** a lease object `hosted/owner.lock`, taken with `If-None-Match: *`,
  renewed with `If-Match` every `LOCK_LEASE_TTL / 3`, taken over only after it
  expires, and expired on shutdown so the next owner starts at once. A process
  that fails to renew it disconnects every client at once, writes nothing back
  and exits.

With `LOCK_WAIT`, a new revision answers `/health` while it waits and takes
over when the old one stops, after the old one has written every session back.

### Storage layout

| | Local disk | S3 |
|---|---|---|
| Telethon session | `SESSION_DIR/<id>.session` | object `<id>.session` (cached at `SESSION_DIR/<id>.session`) |
| Session record (timestamps only) | `SESSION_DIR/hosted/<id>.json` | object `hosted/<id>.json` |
| Owner lock | `SESSION_DIR/hosted/owner.lock` | object `hosted/owner.lock` |

Upstream's mtime-based `TELEGRAM_INACTIVE_SESSION_DAYS` sweep is off in hosted
mode; `SESSION_IDLE_TTL` replaces it on both backends.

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
uv sync --frozen --all-extras --dev
uv run ruff check && uv run ruff format --check
uv run pytest -m "not integration" && uv run pytest collector/tests -m "not e2e"
```

To adopt a rebased branch (a person, after review):

```bash
git push --force-with-lease=master:<old master sha> origin upstream-rebase/0.48.0:master
```

This is the one place `master` is force-pushed, and only to replace it with
the same commits on a newer base. Then disable any new upstream workflow, and
tag a release.

## Releases and images

Tag our releases with the upstream version they are based on:
`<upstream>-overslash.<n>`, e.g. `0.47.1-overslash.1`, then the next fork
change on the same base `0.47.1-overslash.2`, and after a rebase
`0.48.0-overslash.1`.

```bash
git tag -a 0.47.1-overslash.1 -m "0.47.1-overslash.1" origin/master
git push origin 0.47.1-overslash.1
```

`fork-release.yml` checks that the tag sits on the upstream tag it names, runs
the tests, builds `linux/amd64` and `linux/arm64`, pushes
`ghcr.io/angel-manuel/fast-mcp-telegram:<tag>` (and
`docker.io/angelmanuel/fast-mcp-telegram:<tag>` when `DOCKERHUB_USERNAME` /
`DOCKERHUB_TOKEN` are set), and writes the manifest digest into the GitHub
release. Overslash pins that digest. A new GHCR package is private until made
public in its package settings.

## Upstream contributions

Generally useful fixes go upstream too, to keep this series short. When
upstream merges one, the rebase drops our copy (or the conflict shows it is
now redundant).

- S3 sessions evicted from the cache were reported as unregistered: our first
  commit, offered upstream.
