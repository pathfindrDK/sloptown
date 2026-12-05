# control-plane — notes for coding agents

The control plane (`sloptown.app:app`, :8000) is SlopTown's brain: it signs teachers in
through Miira, owns projects and their containers, proxies chat to OpenCode, serves
files/history, gates app and preview hosts for the edge, and relays Miira's member
list to apps. The egress/inference proxy (`sloptown.egress`) lives in the same package
and database; its notes are in the second half of this file.

Contracts (change them first, then the code):
- `../docs/internal-api.md` — every endpoint, event, header, env var and table here.
- `../docs/miira-integration.md` — OIDC, launch token, members API, webhook, admin JWT (§8),
  the Vibe overview's operations API (§8a), clone API (§9).

## Control plane

### Module map

| Module | Owns |
|---|---|
| `app.py` | App factory, routers, error handlers, lifespan (create tables, recover turns, pool + editor rollover loops), `/api/projects/{pid}/events`, `/health` |
| `config.py` | `Settings` from `SLOPTOWN_*` env vars |
| `db.py` / `models.py` | Async engine/sessions; all tables (shared with egress/budgets) |
| `errors.py` | `ApiError` and handlers; every error body is `{error, message, ...}` |
| `auth.py` | OIDC login (code + PKCE), `/api/auth/launch` (launch token → partitioned session, jti replay check), sessions, `current_principal`, `/api/me` |
| `miira.py` | Miira client: discovery (issuer vs back-channel base), JWKS + RS256 verify, code exchange, `client_credentials` service token |
| `terms.py` | Terms text and acceptance |
| `access.py` | Role resolution: owner → launch `file_role` → cached members; `require_project` |
| `members.py` | Members API fetch + `members_cache` (TTL, stale fallback), `for_app` strips `sub` |
| `design.py` | Design systems and palettes: the catalog (`template-design/catalog.json`, copied into the image at `design_catalog`; repo copy as fallback), id lists, a random palette for Vibes started without one |
| `projects.py` | Project CRUD (a create without a title is "Ny Vibe", `title_state="default"`; any PATCH of the title is `"set"`), `POST /slug` (owner: a new slug from the current title, audit `project.slug`, SSE `project.updated`; old hosts stop answering), create = warm-pool claim (+ agentd `/design` with `starter` for a webapp, `/reset-scratch` for `kind="scratch"`); `PATCH` style/palette = agentd `/design` under the turn lock (`409 turn_running`), audit `project.design`; `GET /api/design` serves the catalog; unpublish, budget, one-time host-session URLs, `/download` (.zip). The owner's first open answers `not_started`; a scratch project is published as its files with an optional server (`publishing.static_site_tar`: `api/` stays at `api/`, the rest under `web/dist/`, no build; `require_webapp` only guards style/palette) |
| `publishing.py` | `POST /api/projects/{pid}/publish`: agentd `/export` → `appcheck` scan → release (orchestrator build + run), or an AI fix turn in the "Tjek før udgivelse" thread (`Turn.publish_attempt`); `after_fix_turn` (called by `TurnManager._run` while it still holds the turn slot) rescans HEAD and releases, retries (`MAX_FIX_ATTEMPTS` = 2) or emits `publish.failed` |
| `appcheck.py` | The pre-publish static scan of the exported tar: request loops without a delay, `useEffect` without deps, eval/exec, SQL from strings, `shell=True`, keys in code, fonts/stylesheets from font services (`external-font`, GDPR; not silenceable); `fix_prompt` for the AI |
| `naming.py` | The AI names a Vibe started without a name: after its first `done` turn (`TurnManager._run`, still holding the turn slot) the small model gets the prompt through the egress with the dev token (build budget); set only while `title_state` is still `"default"` (row lock), then `"ai"`, audit `project.rename { by: "ai" }`, SSE `project.updated`. Failures leave the title for the next turn. `sync_page_title`: the app's `<title>` follows the Vibe's title through agentd `POST /title` (create, PATCH, end of every turn, before publish; never fails its caller) |
| `pool.py` | Warm pool: `claim` (`FOR UPDATE SKIP LOCKED`), `refill_once`/`refill_loop` (advisory lock), stale-image discard |
| `orchestrator.py` | Podman libpod REST (hardened specs, networks, volumes, rename, publish via volume import, runtime roll, editor replace); `FakeOrchestrator` for tests |
| `containers.py` | httpx clients for vibe-agentd (:4097, bearer) and opencode serve (:4096, basic) in `vibe-dev` |
| `threads.py` | Threads (= OpenCode sessions) and `TurnManager`: one turn per project, a persistent queue (edit, delete, send now, paused by Stop), event mapping, commit after turn; a turn's `uploads` (manifests) become an `[Attachment]` text part for the agent (with the public-library path and URL when there is one) with `metadata.vibeUpload`, mapped back to an `upload` part (`public?`, `pdfPages?`); a PDF's text (≤ `PDF_TEXT_INLINE`) goes into that note and its page images (≤ `PDF_IMAGES_PER_TURN` per message) follow as `file` parts named `vibe-pdf-…`, read from agentd by `pdf_material` when the turn starts and never mapped into the chat |
| `files.py` | Files, history, diff, restore via agentd; `/raw` media bytes for the file preview (sandboxed, attachment, nosniff); `commit_turn`; agentd `files.changed` relay; chat attachments: `POST /api/projects/{pid}/uploads` (raw bytes ≤ 25 MB, a `.pdf` ≤ 50 MB → agentd `/uploads`, which reads a PDF's text and page images there; Danish errors in `UPLOAD_ERRORS`, audit `project.upload`) and `upload_manifests` for the message route: agentd `POST /uploads/{id}/public` copies a sent image/sound/video/PDF into the app's public library (falls back to `GET` on an older agentd), audit `project.upload.public` |
| `events.py` | In-process pub/sub (`project:<pid>`, `members:<pid>`) and SSE helpers |
| `edge.py` | Caddy `forward_auth` (`/edge/auth/app`: notes the visitor as an inbound peer, `503 app_stopped` for an app an administrator stopped; `/edge/auth/preview`), `/auth/app-login`, `/edge/session`, `/edge/tls-ask`, dev view-as. App access by `Project.app_access` (`members` / `miira` / `public`, docs/internal-api.md "App access"): with `miira`, a signed-in non-member gets `viewer` under `local_member_id` with the name from their own login |
| `platform.py` | `/platform/*` for app code via egress (members, members SSE, dev whoami) |
| `hooks.py` | `/hooks/miira/access-changed` (HMAC + timestamp), cache refresh, notifications |
| `ops.py` | Miira's Vibe overview (`/admin/v1/projects/*`, contract §8a): ops object (state, patch, risk, firewall), batch of ≤ 50, connections from `app_peers`, stop/start (`app_stopped_at`; one change per project, ≤ 4 s then `409 busy`; the container stop runs after the answer), `record_runtime` (publish, roll), `reconcile_loop` (stops a stopped app's runtime that came back, backfills the runtime image) |
| `risk.py` | The automatic risk assessment: `facts_from_tar` (at publish: server writes data, AI, web search, server calls, uploads, identity, hosts the pages load from) and `assess` (facts + current `app_access` → `lav`/`mellem`/`høj` and a Danish Markdown summary) |
| `peerlog.py` | Network peers of published apps: `note` (in memory, per project/direction/UTC day/ip/host), `flush` (upsert into `app_peers`), `flush_loop` (every 30 s, prune hourly, 30-day retention). Used by `edge.py` (inbound) and the egress (outbound) |
| `clones.py` | Miira's "Lav en kopi" (`/miira/v1/*`, contract §9): clone-token auth (`aud=sloptown-clone`, ≤ 60 s, `jti` single use as `clone:<jti>`), `clone_jobs` (target id = idempotency key), the background copy (source agentd `GET /clone/source` under the turn lock → claim a slot as a `status="cloning"` project → target `/reset-scratch` or `/design`, `/clone/databases`, `/clone/files` fed by the source's `/export` stream → editor restart → `ready`), failure clean-up (`orchestrator.remove_project`), `recover` at start-up (restart from scratch, ≤ 3 attempts), `DELETE` (copies only), the hourly `cleanup_loop` (copies > 24 h whose file the members API 404s) |
| `internal.py` | `/internal/images/rolled` and the idle-editor image rollover loop |
| `activity.py` | `touch(pid)` (debounced `last_active_at`), idle-stop loop for `vibe-dev` containers |
| `notify.py` | Budget notices to watchers: levels once per window, SMTP after commit (egress calls it) |
| `audit.py` | `audit(...)` helper; add the row in the same transaction as the change |
| `tokens.py` | Random tokens, SHA-256 hashing, derived container tokens (dev/runtime) |

### Run tests

Needs Postgres on 127.0.0.1:55432 (container `sloptown-test-db`, user/pass/db `sloptown`):

```bash
podman run -d --name sloptown-test-db -e POSTGRES_USER=sloptown -e POSTGRES_PASSWORD=sloptown \
  -e POSTGRES_DB=sloptown -p 127.0.0.1:55432:5432 docker.io/library/postgres:17   # once

cd control-plane
podman run --rm --network host -v $PWD:/src:Z -v sloptown-uv-cache:/root/.cache/uv -w /src \
  -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_LINK_MODE=copy \
  ghcr.io/astral-sh/uv:python3.13-bookworm-slim uv run pytest -q tests/
```

Control-plane tests: `test_auth`, `test_projects` (incl. pool), `test_publishing`, `test_appcheck`, `test_edge`,
`test_ops` (operations API: org-admin scope and 404-never-403, bad tokens, batch limits, ops values, risk
levels, patch level across publish and roll, stop/start/busy, publish racing a stop, reconcile, connections),
`test_members_hooks`, `test_turns`, `test_files`, `test_internal`, `test_clones` (clone API: tokens, idempotency,
409/404, failure clean-up, too large, old-image source, DELETE, cancel, restart recovery, orphan clean-up). Fixtures are in
`tests/a_support.py` (`env` fixture: ASGI client, `FakeMiira` on respx, `FakeOrchestrator`,
captured hub events). They reuse B's database fixtures (`sloptown_test_b`, truncated per
test), so both suites run in one session. Mock container services at
`a_support.dev_base(pid, port)` (`http://fake-vibe-dev-<pid>:<port>`).

Real-Podman integration tests (opt-in, needs the socket and `localhost/sloptown/vibe-dev:dev`):
see the command at the top of `tests/test_podman_integration.py` (`SLOPTOWN_PODMAN_IT=1`).
The end-to-end test of the whole stack is `../tests/e2e/run.sh`.

### Run locally

```bash
export SLOPTOWN_DATABASE_URL=postgresql+asyncpg://sloptown:sloptown@127.0.0.1:55432/sloptown
export SLOPTOWN_MIIRA_API_BASE=http://127.0.0.1:8100        # fake-miira
export SLOPTOWN_ORCHESTRATOR_ENABLED=false                   # no containers; or point PODMAN_URL at a socket
uv run uvicorn sloptown.app:app --port 8000                  # ONE worker
```

With real containers: `SLOPTOWN_PODMAN_URL=unix:///run/podman/podman.sock`,
`SLOPTOWN_DEV_IMAGE`/`RUNTIME_IMAGE`, `SLOPTOWN_OCI_RUNTIME=runsc` for gVisor. The control
plane must run as container `sloptown-cp` on the same Podman so it can join project networks.

### Invariants and gotchas

- **Publishing checks the code first.** A publish whose tree has `appcheck` findings
  doesn't build: the AI fixes them in a turn and publishing finishes after that turn,
  on the SSE stream. Keep each rule's signal strong (a network call *in* a loop with
  no delay): every false positive costs a teacher a fix turn, and two failed attempts
  block the publish. Add a test with ordinary code that must not be flagged for every
  new rule (`test_ordinary_timers_are_fine`, `test_the_template_is_clean`).
- **One turn per project.** All threads share one working tree. `TurnManager` holds a
  per-project lock; submit, finish→start-next, the queue edits (edit, delete, send now),
  stop and restore all take it. Up to `MAX_QUEUED` queued turns (`409 queue_full`); budget
  is checked at submit *and* when a queued turn starts.
- **The queue is persistent and the project's.** Queued turns are rows, ordered by
  `queued_at` ("Send nu" gives a turn an earlier one), and every change publishes the whole
  queue as `queue.changed`. Stop sets `projects.queue_paused` instead of dropping waiting
  messages; any send that starts a turn, or "Send nu", clears it. Never call the OpenCode
  abort while holding the project lock: the aborted turn's `_finish` needs it.
- **Idle editors are stopped, not removed.** `activity.idle_stop_loop` stops a `vibe-dev`
  after 30 min without activity, a running turn or an open project SSE stream; any later
  access (`containers.dev_host`, preview `forward_auth`) starts it again. Call
  `activity.touch(pid)` from new code paths that mean "someone is working here".
- **Editors restart `on-failure`, never `always`.** `podman-restart.service` starts every
  `always` container at boot, stopped ones included: one reboot woke ~90 idle editors at
  once and the host ran out of memory (load 370). Editors and pool slots are woken on
  access instead; only published `vibe-run-*` runtimes and platform containers are `always`.
- **Long-lived streams must not hold a DB connection.** A request's `Db` session lives
  until the response ends, which for SSE is hours. Every vibe container keeps
  `/platform/members/events` open and every editor `/api/projects/{pid}/events`, so
  call `await db.close()` after the access check and before returning the stream
  (`test_event_streams_do_not_hold_db_connections`). Otherwise the pool (5 + 10)
  runs dry and every request fails with 500.
- **Only the edge and egress may talk to the control plane.** It joins every project
  network, so Vibes can reach its port; `app.platform_peers_only` answers anything but the
  edge, egress and loopback with 404 (`peers.py`, addresses from Podman). uvicorn runs with
  `--no-proxy-headers` so that check sees the real peer; `X-Forwarded-For` is read only in
  `audit.client_ip`, and only from those peers. `SLOPTOWN_PEER_CONTAINERS` (dev stack only:
  `deploy/dev-up.sh` sets it to fake Miira, which calls the admin, clone and hook routes
  directly) lets more containers in without believing their `X-Forwarded-For`; never set
  it in production.
- **Platform paths never leave `/platform/`.** Egress adds the internal secret to a Vibe's
  `/platform/*` calls and httpx collapses dot segments, so `egress.app.platform_path` refuses
  any path with `.`/`..`/empty segments or a `%` left after decoding, and
  `internal.require_internal` refuses requests carrying `X-Vibe-Project`. Keep both.
- **One edge secret per Vibe.** `tokens.edge_secret_for(seed)` (HMAC of `edge_secret` and the
  token seed) is the container's `VIBE_EDGE_SECRET` and the edge's `X-Vibe-Edge-Secret`. A
  secret read out of one container is worthless for another.
- **The container tag covers spec and isolation.** `orchestrator.slot_tag` includes the image,
  `SLOT_SPEC`, the models and the isolation (userns, OCI runtime); pool slots, published apps
  (`sloptown.tag` label) and editors (`projects.image_tag`) are rolled when it changes. Bump
  `SLOT_SPEC` when the container environment or spec changes.
- **Cookies are `__Host-` on HTTPS** (`auth.cookie_name`): apps on sibling subdomains can set
  parent-domain cookies, which `__Host-` ones ignore.
- **Single process.** Turn state and SSE fan-out are in memory: run one uvicorn worker.
  On startup, turns left `running` are marked `error`; queued turns stay and start.
- **Pool claim locking.** `claim` uses `SELECT … FOR UPDATE SKIP LOCKED` and deletes the slot
  row in the caller's transaction; refill runs under a session advisory lock on a dedicated
  connection. An empty pool creates a container on demand (slow path).
- **Never forward `sub` to apps.** Members carry the service-level `sub` for our own mapping;
  `members.for_app`/`to_app` strip it. Apps get the per-Vibe `id` in `X-Vibe-User` (or a
  local HMAC fallback id), never `sub`.
- **The host name never follows the title.** `Project.slug` is made once from the title
  (`make_slug`: lookalike words → `vibe`, random suffix); a rename, by a person or the AI,
  only flips `slugMatchesTitle`. Moving it breaks every link people were given, so only
  the owner's `POST /api/projects/{pid}/slug` does, with no redirect from the old host.
  Nothing else is keyed by the slug: keep it that way (containers by project id, host
  sessions by project id, the cookie host-only).
- **A title a person set is never replaced.** `title_state`: `default` (the AI may name it,
  once), `ai` (the studio still has to send `drive:title` to Miira, then PATCHes it to
  `set`), `set`. Rows from before the column are `set`.
- **A copy never touches its source and is never half there.** `clones.py` reads the source
  (HEAD under its turn lock, `/export` of that sha) and writes only the target; until the
  last transaction the target is `status="cloning"`, which `require_project` and the project
  list treat as absent, and any failure removes it entirely. `clone_jobs` rows stay as long
  as the copy: they are what lets `DELETE /miira/v1/projects/{id}` and the orphan clean-up
  touch a project, so never delete one for a live copy. New per-project state (tables,
  settings) must be decided for copies too: copied (code-like) or reset (data, sharing,
  publishing, budgets, secrets), see contract §9.
- **An administrator's stop holds until an administrator starts the app.** `app_stopped_at`
  is checked by the edge (`forward_auth`), the egress (`resolve_token` refuses the runtime
  token), publishing (`409 app_stopped`, re-checked after the build: `ops.stop_if_stopped`),
  the image roll (skips it) and `ops.reconcile_loop` (stops the runtime if a reboot started
  it). New code that starts or recreates a `vibe-run-*` container must respect it too.
  Stopping never deletes anything.
- **Peer addresses are personal data.** `app_peers` holds only ip, host, day, count and
  last seen, is pruned at 30 days, and is read only by `ops.connections`. Don't log the
  addresses elsewhere or keep them longer.
- **Audit-log every state change** (`audit()` in the same transaction): login, launch,
  terms, project create/rename/publish/unpublish/restore, thread create/update, turn
  start/finish/stop, host sessions, member changes, image rollouts.
- **Tokens are derived, not stored.** Dev token = HMAC(internal_secret, seed); only hashes
  live in `projects.*_token_hash` (egress looks them up). Rotating `internal_secret`
  invalidates every container token.
- **Never force-remove a project network.** `podman network rm --force` also removes every
  attached container, i.e. sloptown-edge/-egress/-cp. `orchestrator._remove_network`
  disconnects whatever is attached (the reconnect loop may race it), then removes
  without force, retrying up to 3 times.
- **Project networks need `dns_enabled: true`** (the libpod API defaults it to false, the CLI
  to true); containers reach `sloptown-egress` by name. When the slot spec changes, bump
  `orchestrator.SLOT_SPEC` so unclaimed pool slots are rebuilt.
- **Platform containers lose project networks when recreated.** `app.reconnect_loop` re-attaches
  edge/egress/cp to every `vibe-net-*` network every 30 s (and at startup).
- **Containers are addressed by IP**, resolved per request (`orchestrator.address`), because
  claimed containers are renamed.
- **One user namespace per project.** The editor and the published app both write
  `<volume>/.data` (the app's SQLite), and the "U" mount option chowns it to the starting
  container's host ids. With two auto namespaces each start took `.data` from the other: a
  publish left the editor's API crashing with "attempt to write a readonly database" and the
  preview answering 500. So only a new pool slot gets `userns=auto`; `publish`, `roll_runtime`
  and `replace_dev` pass the mapping of a sibling that still exists (`_project_idmap`, explicit
  `idmappings` in `hardened_spec`). `replace_dev` creates the new editor before removing the
  old one, so the range is never free for the auto allocator. `SLOT_SPEC` 4 rolled every
  runtime onto its editor's ids (its "U" chown repairs a split `.data`). Unit tests:
  `tests/test_orchestrator_idmap.py` (in-memory libpod); real chown: `test_podman_integration.py`.
- **userns=auto needs host config**: a `containers` range in `/etc/subuid` and `/etc/subgid`
  (else container create fails with "not enough unused IDs"). `SLOPTOWN_USERNS_AUTO=false`
  turns it off for a dev box only.
- Columns added after a database exists go in `db.ADDED_COLUMNS` (idempotent DDL run by
  `create_all`), because `create_all` never alters a table. E.g. `projects.kind`.
- The runtime mounts `<volume>/.data` with a volume `SubPath`; publish creates the dir first
  via exec in `vibe-dev` (Podman refuses a missing subpath).
- A member missing from the cache triggers one forced recheck (at most every 10 s) before
  access is denied, so a fresh share works even if the webhook is late.
- `files.py` filters hidden paths (`.git/`, `node_modules/`, `.opencode/`, `.data/`) even
  if agentd returns them.
- OpenCode API targeted: opencode-ai **1.19.4** (`/session`, `/session/{id}/prompt_async`,
  `/session/{id}/message`, `/session/{id}/abort`, `/event`). Events used: `message.updated`,
  `message.part.updated`, `message.part.delta` (a text/reasoning part's words between its
  start and end: without it a reply only appears when the paragraph is done), `session.idle`,
  `session.status` (`idle` ends the turn, `retry`/`busy` → `turn.activity`), `session.error`,
  `permission.asked` (answered `POST /permission/{id}/reply {reply:"once"}` with a warning
  log: an unanswered ask would hold the turn until `TURN_TIMEOUT`).
  `_Relay` in `threads.py` folds deltas into the part (re-sent every `STREAM_INTERVAL`) and
  publishes `turn.activity` on each change of state; publish copies, since it keeps growing
  its own dict.


## Egress, budgets, admin API

### Module map

| Module | What |
|---|---|
| `sloptown/budgets.py` | Weekly budget engine: window, settings (seeded off), `budget_status`, `decide`, `check_build_allowed`, `record_usage`, `reset`, `grant`, `limited_items` |
| `sloptown/admin.py` | `router` for `/admin/v1/*` §8 routes (Miira system-admin backend only). JWT auth: `verify_admin` (both roles), dependency `admin_claims` (system-admin) |
| `sloptown/egress/app.py` | Egress ASGI app on :8200: `/v1/*` inference proxy, `/platform/*` relay, `/search/web` (web search via Brave for the build agent, free, and published apps, metered on the app budget as `brave-search`; `search_results` trims Brave's reply), `/health`. Starts the CONNECT proxy and the peer-log flush loop in its lifespan; notes a runtime token's AI and search calls as outbound peers (`note_outbound`, address from httpx's `network_stream`) |
| `sloptown/egress/webfetch.py` | `/fetch/web` for the build agent's `web_fetch` (dev token only): URL rules, every resolved address public (`address_allowed`), connection pinned to the checked IP (Host + SNI keep the name), manual redirects re-checked, one total timeout, byte cap, text-like types to text (HTML parser drops scripts, comments and hidden elements), `as=font` returns a font file as base64 |
| `sloptown/egress/connect.py` | Raw asyncio CONNECT + absolute-form HTTP forward proxy on `EGRESS_PROXY_PORT` (8201), allowlist only; notes a runtime token's upstream address as an outbound peer (`peerlog`) |
| `sloptown/egress/auth.py` | Project token -> `Caller(project_id, kind)`; kind `dev` = build bucket, `runtime` = app bucket; a stopped app's (`app_stopped_at`) runtime token is refused |
| `sloptown/egress/limits.py` | In-memory token bucket (RPS), sliding windows (inference, per-host and search RPM), concurrency counter |
| `sloptown/egress/config.py` | `EgressConfig.load()` from `edge/egress.env` + env overrides; `host_allowed` |
| `../edge/egress.env` | Throttling defaults (commented) |

Run the egress: `python -m sloptown.egress` (or `uvicorn sloptown.egress.app:app --port 8200`,
**one worker**: throttles and the CONNECT server live in-process).

### Tests

Postgres must be running on 127.0.0.1:55432 (container `sloptown-test-db`, user/pass/db
`sloptown`). The tests create and use their own database `sloptown_test_b`.

```bash
cd control-plane
podman run --rm --network host -v $PWD:/src:Z -v sloptown-uv-cache:/root/.cache/uv -w /src \
  -e UV_PROJECT_ENVIRONMENT=/tmp/venv ghcr.io/astral-sh/uv:python3.13-bookworm-slim \
  uv run pytest -q tests/test_budgets.py tests/test_egress.py tests/test_webfetch.py tests/test_admin.py
```

Fixtures are in `tests/b_support.py` (imported explicitly, not via conftest). OpenAI,
the control plane and Miira's JWKS are mocked with respx; the CONNECT test uses a
local echo server.

### Budget semantics

- Two buckets: **build** (per teacher, OpenCode usage from the dev container) and **app**
  (per published Vibe, usage by viewers through the runtime container). The token kind
  decides the bucket, never the request.
- Build usage is charged to `projects.active_turn_sub` (the author of the running turn),
  falling back to the project owner (e.g. the preview app calling AI between turns).
  App usage is charged to the project; `X-Vibe-User` is stored as `member_id` for reporting.
- Window: ISO week, Monday 00:00 **Europe/Copenhagen** (DST-safe). `resetsAt` = next Monday.
- `reset` inserts a `budget_overrides` row with `reset_at=now`, which moves the window
  floor forward for the current week. `grant` inserts `extra_tokens`, added to both the nerf
  and the hard limit for the current week. **The ledger (`usage_events`) is never updated
  or deleted.** Overrides only apply to the week they were made in.
- Limits: build limits per Miira role (`laerer`, `elev`, `admin`, `default`; `system-admin`
  maps to `admin`, unknown roles to `default`); app limits are one `perProject` pair.
  `null` = no limit.
- States: `blocked` (used >= hard), `nerfed` (used >= nerf: model swapped for `nerfModel`),
  `warning` (used >= lowest `warningThresholds` x hard), else `ok`. With `enabled: false`
  everything is `ok` and nothing is nerfed or blocked (the default on first boot).
- Blocked inference -> `429 {error:{type:"budget_exceeded", retry_at, bucket}}`. The control
  plane should call `check_build_allowed` before starting a turn so the teacher sees the
  modal instead of a failed agent run.
- Usage is metered after the call (from the response's `usage`), so the call that crosses a
  limit completes; the next one is nerfed/blocked.

### Throttling (`edge/egress.env`)

`EGRESS_ALLOWLIST` (forward-proxy hosts, `*.x.dk` and `:port` allowed; `/v1` and `/platform`
are always allowed), `EGRESS_RPS_PER_PROJECT` + `EGRESS_BURST_PER_PROJECT` (token bucket over
all egress), `EGRESS_MAX_CONCURRENT_PER_PROJECT` (open requests/tunnels; `/platform/*events`
streams exempt), `INFERENCE_RPM_PER_PROJECT` + `INFERENCE_RPM_GLOBAL` (sliding 60 s window),
`EGRESS_HOST_RPM_PER_PROJECT` + `EGRESS_HOST_RPM_GLOBAL` (requests or tunnels to one external
host per minute, per Vibe and across all; 429 with `Retry-After: 60`), `EGRESS_MAX_BODY_BYTES`
(413 above), `EGRESS_TIMEOUT_SECONDS` (connect and idle-read timeout, not total),
`EGRESS_PROXY_PORT` (0 disables the CONNECT server), `SEARCH_RPM_PER_PROJECT` +
`SEARCH_RPM_GLOBAL` (web searches per minute by the agent, and by all together; keep the global
one within the Brave plan), `SEARCH_RPM_PER_APP` (a published app's own window),
`SEARCH_TOKENS_PER_CALL` (what one app search costs on the app budget), `FETCH_RPM_PER_PROJECT` +
`FETCH_RPM_GLOBAL` (pages the build agent opens per minute), `FETCH_MAX_BYTES` (bytes read per page),
`FETCH_TIMEOUT_SECONDS` (total per fetch, redirects included), `FETCH_MAX_CHARS` (text per reply),
`FETCH_BLOCKED_NETS` (extra CIDRs never fetched: the host's public addresses). The file is found at
`SLOPTOWN_EGRESS_ENV_FILE` or `<repo>/edge/egress.env`; real environment variables override it.
`GET /admin/v1/egress-settings` returns the loaded values (read-only for now).

### Admin API auth

Bearer JWT from Miira: RS256 via Miira's JWKS (`sloptown.miira.miira.verify`), `aud=sloptown-admin`,
`jti` required and single-use (stored in `launch_jti` as `admin:<jti>`, expired ones pruned at most
once a minute). `admin.verify_admin` accepts `role=system-admin` and `role=org-admin` (a school
administrator; needs a `projects` array of strings, optional string `org`); anything else is
`401 invalid_token`, as is every other token failure. The §8 routes use `admin_claims`
(system-admin only, `403` for org-admin); `ops.py` uses `verify_admin` and `ops.visible`, which
answers `404` for ids outside `projects` (never `403`).
`settings.admin_allowed_ips` (CIDRs) is checked against `audit.client_ip`: the first
`X-Forwarded-For` hop when the edge (or loopback) sent the request, the peer otherwise. Every
write calls `audit(...)` with `actor_kind="admin"` and the admin's `sub`. Reset/grant only
accept `user+build` or `project+app`.

### Gotchas

- Run the egress with **one** worker. More workers multiply every limit and fight over port 8201.
- The token lookup cache is 30 s: a revoked token keeps working for up to 30 s.
- Streaming chat completions always get `stream_options.include_usage=true`, so clients see one
  extra final chunk with empty `choices` (OpenAI SDKs handle it). Without usage in the
  response nothing is recorded (logged as a warning).
- Upstream is asked for `Accept-Encoding: identity` so SSE can be scanned for usage.
- `/v1/*` only allows `chat/completions`, `responses`, `embeddings`, `models`; anything else is 404.
- The forward proxy does not resolve or block private IPs itself; it relies on the explicit
  allowlist (and nftables). Never put wildcards for internal domains in `EGRESS_ALLOWLIST`.
- Notifications (`notify.py`): after each usage event the egress records newly reached
  levels (each warning threshold, `nerfed`, `blocked`) in `budget_notifications`, once per
  subject, bucket and window floor (week start or last reset, so a reset re-arms them),
  and mails `watcherEmails` after commit via `SLOPTOWN_SMTP_*` (unset host = log only).
  A failing check never loses the usage row (separate transaction).
- Web fetch (`/fetch/web`, `webfetch.py`) is the one place the egress talks to arbitrary
  hosts, so it must stay SSRF-proof: check **every** address a name resolves to, connect
  to the checked address (never let httpx resolve the name again), re-check each redirect
  hop, keep `trust_env=False`, and never open it to runtime tokens. Tests replace
  `FETCH_RESOLVE` and `FETCH_TRANSPORT`; `test_webfetch.py` lists the address cases. What
  it returns is untrusted: the MCP tool wraps it, the agents' AGENTS.md say so. Logs carry
  the host, never the URL.
- Web search (`/search/web`) needs `SLOPTOWN_BRAVE_API_KEY` in the egress's environment
  (empty = `503 search_unavailable`); `SLOPTOWN_BRAVE_SEARCH_URL` points it elsewhere (the
  e2e stack uses `fake_openai.py`'s fake Brave). Apps may search too
  (`SLOPTOWN_APP_SEARCH_ENABLED`, default true; Brave is under a DPA, EU setup): each app
  search is checked against and charged to the app budget (`SEARCH_TOKENS_PER_CALL`), so
  existing warnings, block, reset and grant cover it. The agent's searches are free.
  The query is the teacher's work: `RedactSearchQuery` strips it from uvicorn's access
  log, and the route logs only project id and status. Keep it that way.
- In a container, set `SLOPTOWN_EGRESS_ENV_FILE` (the default path assumes the repo layout).
