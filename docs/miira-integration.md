# Miira ↔ SlopTown integration contract

Status: v1, implemented on both sides. Miira's side is in miira3 (branch
`feat/sloptown-vibe`, `docs/vibe-sloptown.md` there); `fake-miira/` implements the
same contract so SlopTown also runs end to end on its own. If the two disagree, this
document wins and both sides are fixed. "Running against miira3" (§12) says how
to test the real pair.

Notation: `MIIRA` is Miira's public origin (e.g. `https://miira.dk`), `STUDIO` is
SlopTown's studio origin (e.g. `https://studio.sloptown.dk`), `APPS` is the apps
domain (e.g. `miira-apps.dk`, each app on `<slug>.APPS`).

---

## 1. Identifiers

Miira never sends its internal user id to SlopTown. It sends **pairwise
identifiers**, derived with one HMAC so no mapping table is needed:

```
pairwise(sector, miira_user_id) =
    base32(HMAC-SHA256(PAIRWISE_SECRET, sector + ":" + miira_user_id))[:26].lower()
```

| Sector                | Used for                                              | Who sees it               |
|-----------------------|-------------------------------------------------------|---------------------------|
| `sloptown`            | OIDC `sub`, launch token `sub`, admin API user refs   | SlopTown control plane    |
| `vibe:<file_id>`      | member `id` for one Vibe                              | that Vibe's app (and CP)  |

The service-level id (`sloptown` sector) lets SlopTown keep budgets and audit
per person. The per-Vibe id means two apps cannot correlate the same student.
SlopTown never forwards the service-level id into an app.

`PAIRWISE_SECRET` is Miira-internal and never leaves Miira.

## 2. The `vibe` file type

- New drive file type `vibe`. File content (JSON): `{ "projectId": "<file_id>" }`.
  In v1 the project id **is** the Miira file id; SlopTown creates the project
  lazily the first time the owner opens it. The value is opaque to Miira.
- Only users with Miira role `laerer` (teacher), `admin` or `system-admin` may create Vibe files.
- The first time the owner opens a new Vibe, the studio asks what it is: an app
  (preview, publish, students use it) or "fra bunden", an empty project for code
  that is never published (Arduino, scripts), downloaded as a .zip; if it gets a
  page of its own (`index.html`), the editors see it in the studio's preview. Nothing
  changes for Miira: same file type, same sharing; viewers of a "fra bunden" project
  just see that there is nothing to open.
- Deep links SlopTown uses when it runs standalone (outside the iframe):
  - `MIIRA/drive/new?type=vibe`: create a new Vibe file in the user's drive and
    open it. The studio's "Ny Vibe" button links here, because a Vibe must be a
    Miira file before SlopTown can create the project.
  - `MIIRA/drive/file/<file_id>?share=1`: open the file with the share dialog open
    (the studio's Share button when not embedded).
- Opening a Vibe file renders an iframe:
  - owner/editor: `STUDIO/embed/<projectId>?chrome=none`
  - viewer: `STUDIO/embed/<projectId>/view?chrome=none`
  Miira may always use the first URL; SlopTown redirects viewers to `/view`.
- iframe attributes: `allow="clipboard-write; fullscreen"`,
  `sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads"`.
- Sharing uses Miira's existing share dialog (people, classes, share links). Roles map:
  Miira "ejer" → `owner`, "kan redigere" → `editor`, "kan se" → `viewer`.

### 2a. Share links reach other schools (open on Miira's side)

A teacher shares a Vibe with someone at another school by sending a delingslink. The
person must get the **original** Vibe, live, like a same-school link, because a Vibe is
one SlopTown project with one app, one database and one set of members:

- Redeeming a link to a `vibe` file (`POST /api/shares/{token}/import`) from another org
  writes a `file_member_grants` row on the original file (mode from the link), as the
  same-org path does, and fires the access-changed webhook (§7). It never copies the file:
  a copy is a new file id, which SlopTown sees as a new, empty Vibe.
- `POST /api/vibe/files/{file_id}/launch` and the icon endpoints authorise by the grants
  (`vibe.file_role`), not by `file.org_id == claims.org_id`. The launch token carries the
  viewer's own `org_id`.
- The members API (§6) lists such people like any other grantee (it already does: it
  reads the grants without an org filter).
- The recipient finds the Vibe in their drive ("Delt med mig") and can open it; the owner
  sees them in the share dialog and can remove them.

Today miira3 copies the file (`routers/shares.py`, cross-org branch) and the launch
endpoint answers 404 for another org's Vibe (`routers/vibe.py`), so the person gets an
empty Vibe of their own. SlopTown needs no change for this: nothing in it looks at
`org_id` (tested in `control-plane/tests/test_edge.py`), and fake-miira already behaves
as described (`/share/{token}`, seeded users from `org-anden-skole`).

Until then, the owner can pick "Alle med et Miira-login" for the published app in the
studio's Settings: anyone signed in to Miira, from any school, then uses the app at its
`APPS` link as a viewer (see `docs/internal-api.md`, App access). That needs nothing from
Miira beyond the OIDC login (§4), which must keep admitting users of every org.

## 3. postMessage subset (embed bridge)

SlopTown speaks a subset of Miira's existing `drive:*` protocol
(`drive/src/lib/embedBridgeTemplate.ts`). All messages are
`{ type: string, ...payload }`, posted with an explicit target origin; both sides
check `event.origin` against an allowlist.

| Direction       | type                 | payload                                              | Meaning |
|-----------------|----------------------|------------------------------------------------------|---------|
| SlopTown → Miira| `drive:ready`        | `{}`                                                 | iframe loaded, send init |
| Miira → SlopTown| `drive:init`         | `{ fileId, launchToken, theme: "light"\|"dark", miiraTheme, tokens, locale: "da"\|"en" }` | start session |
| Miira → SlopTown| `drive:theme`        | `{ theme, miiraTheme, tokens }`                      | theme switched in Miira, or the school's theme changed |
| SlopTown → Miira| `drive:share`        | `{ fileId }`                                         | open Miira's share dialog |
| SlopTown → Miira| `drive:title`        | `{ fileId, title }`                                  | rename the file: the teacher renamed the Vibe, named it on the start screen, or the AI named a new Vibe after its first turn (sent by the first editor open inside Miira) |
| Miira → SlopTown| `drive:title`        | `{ fileId, title }`                                  | the file was renamed in Miira's top bar; the studio renames the project (owner/editor, trimmed to 120 characters) |
| SlopTown → Miira| `drive:toolbar`      | `{ fileId, toolbar: ToolbarState \| null }`          | what Miira's top bar may offer (sent on every change; `null` when the editor closes) |
| Miira → SlopTown| `drive:icon-state`   | `{ fileId, src, custom }`                            | the Vibe's icon as Miira shows it (a `data:image/...` URL), sent once the studio runs and on every change |
| SlopTown → Miira| `drive:icon`         | `{ fileId }`                                         | open Miira's icon dialog (Indstillinger → Skift ikon) |
| Miira → SlopTown| `drive:action`       | `{ fileId, action: "publish" \| "download" \| "unpublish" }` | a press on one of those actions; the studio runs it as if its own button was pressed (`unpublish` opens the studio's "Stop udgivelsen af appen?" confirmation) |
| SlopTown → Miira| `drive:close`        | `{}`                                                 | user pressed back |
| Miira → SlopTown| `drive:access-changed`| `{ fileId }`                                        | optional fast path after the share dialog closes |

Miira answers exactly these from the studio frame (`VibeView`, not its editor
iframe path): the studio is a third-party origin and gets none of the services the
drive offers its own editors. On `drive:ready` Miira mints a fresh launch token and
answers with `drive:init`; on `drive:title` it renames the file.

With `?chrome=none` (what Miira sends) the studio draws no top bar: Miira draws the only
one, like for every Miira editor: back, file icon, editable name, then the studio's
actions, Support, Del and the user menu. Del is Miira's own share dialog. The studio's
actions are described by `drive:toolbar` and pressed with `drive:action`:

```ts
type ToolbarState = {
  canEdit: boolean;
  publish: {                  // null: scratch or viewer
    state: "publish" | "update" | "published"; // which button to draw, see below
    published: boolean;         // = state === "published"; kept for builds before `state`
    busy: boolean;              // publishing or unpublishing right now
    disabled: boolean;
    canUnpublish: boolean;      // offer "Stop udgivelse" (published, nothing running)
  } | null;
  appUrl: string | null;      // the published app, opened by Miira in a new tab
  download: boolean;          // "Hent filer" may run now
  budget: {                   // the build budget meter; null when budgets are off
    state: "ok" | "warning" | "nerfed" | "blocked";
    fraction: number | null;  // 0..1 of the limit, null = no limit
    nerfMark: number | null;  // 0..1, where the downgrade limit sits
    usedTokens: number;
    limitTokens: number | null;
  } | null;
};
```

`miiraTheme` is Miira's theme (`miira`, `neutral`, `dark`, `kontrast` or `org`) and
`tokens` the school's own `--miira-*` values when it has a theme of its own (empty
otherwise), already worked out by Miira. The studio reads its colours from Miira's
vendored tokens (`studio/src/styles/vendor/tokens.css`), so it wears every Miira theme
and lays a school's tokens over it. `theme` stays for older builds. A school's own font
is not carried: its files need the Miira session, which a studio on another site lacks.

The publish button follows `publish.state`, as the studio's own top bar does:

| `state` | Label | Hover text | |
|---|---|---|---|
| `publish` | Udgiv | Udgiv appen, så andre kan åbne den | nothing published yet |
| `update` | Opdater | Opdater udgivelse med seneste ændringer | published, with newer changes |
| `published` | Udgivet | Den udgivne app har alle de seneste ændringer | disabled |

While `busy`, the label is "Udgiver …" or "Opdaterer …". When `canUnpublish`, Miira
puts "Stop udgivelse" next to it (the studio uses a small menu on the button) and sends
`drive:action` `unpublish`; the studio asks for confirmation and calls
`POST /api/projects/{pid}/unpublish`. Indstillinger → Udgivelse in the studio offers the
same, so a Miira build without it still lets teachers unpublish.

The download itself still happens in the frame (it needs the in-memory bearer), so the
iframe keeps `allow-downloads`. Budget and publish-error dialogs stay in the studio.

## 4. OIDC provider

Standard OpenID Connect, authorization code + PKCE (S256), confidential client.

- Issuer: `MIIRA/api/vibe/oidc` (Miira's edge routes only `/api/*` to its API).
  Discovery is the issuer plus `/.well-known/openid-configuration`, as OIDC says;
  SlopTown sets `SLOPTOWN_MIIRA_ISSUER` to the issuer and rewrites every back-channel
  URL on the issuer's origin to `SLOPTOWN_MIIRA_API_BASE`. (fake-miira's issuer is its
  bare origin; both work.)
- Authorize without a Miira session: Miira sends the browser to its drive, which logs
  the user in however their school does and then resumes the same authorize request.
- Client: `client_id=sloptown`, secret shared out of band.
  Redirect URI: `STUDIO/auth/callback`.
- Scopes: `openid profile email miira`.
- ID token: RS256, keys at `jwks_uri`. Claims:

```json
{
  "iss": "MIIRA", "aud": "sloptown", "sub": "<pairwise sloptown>",
  "name": "Mette Hansen", "email": "mette@skole.dk",
  "role": "laerer" | "elev" | "admin" | "system-admin",   // miira3 sends laerer, elev, system-admin
  "org_id": "<school id>", "nonce": "...", "iat": 0, "exp": 0
}
```

- `client_credentials` grant on the same token endpoint, scope `vibe:members`,
  returns a bearer access token (JWT or opaque, ≤ 10 min) for the members API.
- Miira maps its roles as: student → `elev`, teacher and school admin → `laerer`
  (administering a school is a capability on top of teaching), platform operator →
  `system-admin`. `laerer`, `admin` and `system-admin` create projects; `elev` never does.

## 5. Launch token (iframe sign-in)

Third-party cookies are blocked in Safari, so the iframe cannot rely on an
existing STUDIO session. Miira mints a short-lived token per open and sends it
in `drive:init`.

JWT, RS256, signed with a key from the same JWKS:

```json
{
  "iss": "MIIRA", "aud": "sloptown-launch", "jti": "<uuid>",
  "iat": 0, "exp": "<iat + 120>",
  "sub": "<pairwise sloptown>", "name": "...", "email": "...",
  "role": "laerer", "org_id": "...",
  "file_id": "<file id>", "file_role": "owner" | "editor" | "viewer"
}
```

SlopTown exchanges it at `POST STUDIO/api/auth/launch` (single use, `jti`
replay-checked) for a `Partitioned; Secure; SameSite=None` session cookie and an
in-memory bearer token. `file_role` is authoritative at open time.

## 6. Members API (Miira serves, SlopTown calls)

```
GET MIIRA/api/vibe/{file_id}/members
Authorization: Bearer <client_credentials token, scope vibe:members>
```

Returns everyone with access, with class shares expanded to individual users,
whether or not they ever logged in:

```json
{
  "fileId": "...",
  "version": "<opaque, changes on every share change>",
  "members": [
    {
      "id": "<pairwise vibe:<file_id>>",
      "sub": "<pairwise sloptown>",
      "name": "Mette Hansen",
      "role": "owner" | "editor" | "viewer",
      "classes": ["7.A"],
      "avatarHue": 212
    }
  ]
}
```

No emails, no Miira user ids. `sub` is consumed by SlopTown's control plane
only (to map a logged-in user to their member row) and is stripped before
anything reaches app code. 404 if the file does not exist or is not a Vibe.

## 7. Access-changed webhook (Miira calls, SlopTown serves)

On every share change of a Vibe file (add/remove/role change, class membership
change that affects an existing class share), Miira calls:

```
POST STUDIO/hooks/miira/access-changed
Content-Type: application/json
X-Miira-Timestamp: <unix seconds>
X-Miira-Signature: sha256=<hex HMAC-SHA256(WEBHOOK_SECRET, timestamp + "." + body)>

{ "fileId": "...", "event": "access-changed" }
```

SlopTown rejects timestamps older than 5 minutes. Delivery is best effort with
retries (3 attempts, exponential backoff); SlopTown also polls with a short TTL
cache, so a lost webhook only delays an update.

## 8. Admin API (SlopTown serves, Miira's backend calls)

Miira's system-admin UI gets a "Vibe" section next to the usage-limits page. Its
backend (never the browser) calls `STUDIO/admin/v1/*` with the token below. The Vibe
overview's operations routes (§8a) also accept `role: "org-admin"`; every route in this
table is `system-admin` only (`403` for an `org-admin` token). Any token failure is
`401 { error: "invalid_token" }`.

```
Authorization: Bearer <JWT, RS256 from Miira's JWKS>
  { "iss": "MIIRA", "aud": "sloptown-admin", "sub": "<pairwise sloptown of acting admin>",
    "name": "...", "role": "system-admin", "iat": 0, "exp": "<iat + 60>", "jti": "<uuid>" }
```

Requests are also restricted by source IP at SlopTown's edge. User references
(`id` with `subject: "user"`) are the `sloptown`-sector pairwise ids, derived by
Miira with the same HMAC; project references are Vibe file ids.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET  | `/admin/v1/budget-settings` | | `BudgetSettings` |
| PUT  | `/admin/v1/budget-settings` | `BudgetSettings` | `BudgetSettings` |
| GET  | `/admin/v1/budgets/limited` | | `{ items: LimitedItem[] }` |
| POST | `/admin/v1/budgets/reset` | `{ subject: "user"\|"project", id, bucket: "build"\|"app" }` | `{ ok: true }` |
| POST | `/admin/v1/budgets/grant` | `{ subject, id, bucket, extraTokens }` | `{ ok: true }` |
| GET  | `/admin/v1/usage` | `?from=ISO&to=ISO` | `{ byUser[], byProject[], byModel[] }` |
| GET  | `/admin/v1/egress-settings` | | env values, read-only |

```ts
type RoleLimits = { nerfLimitTokens: number | null; hardLimitTokens: number | null };
type BucketSettings = { byRole: Record<"laerer" | "elev" | "admin" | "default", RoleLimits> };
type BudgetSettings = {
  enabled: boolean;
  nerfModel: string;                 // e.g. "gpt-6-luna"
  warningThresholds: number[];       // fractions of the hard limit, e.g. [0.8, 0.95]
  watcherEmails: string[];
  build: BucketSettings;             // per teacher per ISO week
  app: { perProject: RoleLimits };   // per published Vibe per ISO week
};
type LimitedItem = {
  subject: "user" | "project"; id: string; label: string; bucket: "build" | "app";
  state: "nerfed" | "blocked"; usedTokens: number; limitTokens: number;
  resetsAt: string;                  // next Monday 00:00 Europe/Copenhagen, ISO 8601
};
```

Defaults on first boot: `enabled: false`, all limits `null` (nothing blocks).

## 8a. Operations API for Miira's Vibe overview (SlopTown serves, Miira's backend calls)

**Status:** implemented by SlopTown on 2026-12-05 (Miira task #1836); live from the deploy
that carries it. Miira proposed this as
"§9"; it is §8a here because §9 is already the clone API. Miira's side was built against the
proposal and turns each field on by itself once SlopTown answers. Deviations from the
proposal are marked **(SlopTown)**.

Miira shows two administrator audiences one overview of the Vibes (SlopTown projects) in
their reach: a **school administrator** sees the Vibes owned in their own organisation, a
**system administrator** sees all of them. Both may stop and start a Vibe's app. Everything
Miira shows beyond its own `files` row (name, owner, school, created) comes from the
endpoints below. Miira never patches, never edits firewall rules, and never calls these
from a browser: every call is server to server, from Miira's backend, behind the edge's
admin IP allowlist like §8.

A project id is always the Vibe's Miira file id (as in §5).

### 8a.1 Authentication

Same admin JWT as §8, `Authorization: Bearer <jwt>`:

| Claim | Value |
|---|---|
| `iss` | Miira's issuer (`<APP_BASE_URL>/api/vibe/oidc`), RS256, verified against Miira's JWKS |
| `aud` | `sloptown-admin` |
| `exp` | `iat + 60` (60 s TTL) |
| `jti` | unique; **single use**: SlopTown rejects a replayed `jti` |
| `sub` | the caller's pairwise service id (§1) |
| `name` | display name, for SlopTown's own logs |
| `role` | `system-admin` or `org-admin` |

Roles:

- **`system-admin`** (unchanged): may reach any project and every `/admin/v1/*` path. Miira
  mints it only for its platform operators.
- **`org-admin`** (new): a school administrator. Two extra claims:
  - `org`: the organisation's pairwise id, `pairwise("sloptown:org", org_id)` (§1 scheme).
    Opaque, for SlopTown's logs. **(SlopTown)** Optional; if present it must be a string.
  - `projects`: the list of project ids (strings) this token may touch. Miira only lists
    projects whose Vibe file it has looked up and checked belongs to that organisation.

  SlopTown enforces `projects`: any project id in the path or in `ids` that is not in the
  claim is treated as unknown (404, or left out of a batch), never as forbidden, so the
  answer says nothing about another school's project. An `org-admin` token on any other
  `/admin/v1/*` path (budgets, usage, settings: §8) is `403 forbidden`.

A token with any other `role`, an `org-admin` token without a `projects` array or with a
non-string entry in it, a bad signature, a wrong `aud` or `iss`, an expired token or a
replayed `jti` is `401 invalid_token`. **(SlopTown)** This now holds for the §8 routes too
(they answered `unauthorized`/`replayed`, and `403` for an unknown role).

Miira enforces the same scope before it ever calls SlopTown; SlopTown's check is the
second, independent layer. Miira mints a new token for every call (one per list page,
three per detail view); the replay store copes with that and prunes expired ids.

### 8a.2 `GET /admin/v1/projects/{id}/ops`

The operational state of one project.

```json
{
  "state": "running",
  "patched_at": "2026-11-28T03:12:00Z",
  "patch_level": "vibe-runtime 20261128-0312",
  "risk": {
    "level": "mellem",
    "summary_md": "Kun de personer, Vibe'en er delt med i Miira, kan åbne appen.\n\n- Appen gemmer sine egne data …",
    "assessed_at": "2026-11-30T09:00:00Z"
  },
  "firewall": [
    { "port": 443, "protocol": "tcp", "direction": "inbound", "peer": null },
    { "port": 443, "protocol": "tcp", "direction": "outbound", "peer": "api.openai.com" }
  ]
}
```

All timestamps are ISO 8601 UTC with a `Z`, whole seconds. Every field is always present
(possibly `null` or `[]`), so "not provided" on Miira's side only follows from an error.

- `state`: `"running"` while the published app is served; `"stopped"` when it was never
  published, was unpublished by its owner, or was stopped by an administrator (§8a.5).
- `patched_at`: when the published app last moved onto a new runtime image, i.e. the last
  security update applied to it. Runtime images are rebuilt nightly from patched upstream
  bases (`--no-cache`, a Trivy gate on fixable CRITICAL findings) and published apps are
  rolled onto them one by one. Republishing on the same image does not move it. `null`
  when the app is not published, or was published before SlopTown recorded this
  (filled in at the control plane's next start).
- `patch_level`: `"vibe-runtime <pipeline tag>"`, the tag being the build's date and time
  (`YYYYMMDD-HHMM`); `null` for a runtime built outside the pipeline, or when not published.
- `risk`: `null` when the app is not published or no assessment exists yet (apps published
  before 2026-12-05 get one at their next publish). See "Risk assessment" below.
- `firewall`: the open ports of the running app. `[]` when `state` is `"stopped"`. The
  list is the platform's configuration, the same for every running app:
  - inbound `443/tcp`, `peer: null` (the edge). Who gets past it is the app's access
    setting (members / anyone with a Miira login / everyone), not the network; the
    risk summary names it.
  - outbound: the app's network has no route out. It reaches only SlopTown's egress,
    which forwards to the AI provider (`peer`: its host name), to web search when apps
    may search, and to the hosts on SlopTown's egress allowlist (empty by default).
    **(SlopTown)** An allowlist entry without a port allows any port and is listed as
    two rules, 443 and 80. A wildcard entry is listed as written (`*.dmi.dk`).

**Risk assessment.** Automatic and rule-based, not an AI or human review. At every publish
SlopTown reads the exported code (the same tree its pre-publish security check scans) for:
does the server write its own data, use AI, search the web, call other services, take file
uploads, know who the user is; and which other hosts the pages load from in the visitor's
browser. The level combines that with who can open the app, which is re-read on every call
(and `assessed_at` moves when the owner changes it):

| `level` | When |
|---|---|
| `"høj"` | anyone on the internet can open an app that keeps data, or the pages load from other hosts (the visitor's IP address goes there) |
| `"mellem"` | the app keeps data, uses AI or web search, calls other services, takes files, or is open beyond the Vibe's members |
| `"lav"` | none of the above |

`summary_md` is Danish Markdown for a school administrator (a sentence, a `-` list, an
italic note that it is an automatic assessment and that apps with security findings are
never published), with no HTML. A new version is assessed when it is published.

### 8a.3 `GET /admin/v1/projects/ops?ids=<id>,<id>,…`

The same object for many projects, for the list views. At most **50** distinct ids per call;
more is `400`. No `ids` (or an empty value) answers `{ "items": {} }`.

```json
{ "items": { "<project id>": { "state": "running", "patched_at": "…", "patch_level": "…",
  "risk": { "level": "mellem", "summary_md": "…", "assessed_at": "…" }, "firewall": [ … ] } } }
```

Ids that are unknown or out of the token's scope are **left out** of `items`. Served from
stored state in two queries (no probing per project).

### 8a.4 `GET /admin/v1/projects/{id}/connections?direction=inbound|outbound&days=30&limit=200`

Network peers of the published app over the last `days`, most recent first.

```json
{
  "total": 734,
  "items": [
    { "ip": "185.12.4.7", "host": null, "last_seen": "2026-12-03T10:41:00Z", "count": 52 },
    { "ip": "140.82.112.3", "host": "api.github.com", "last_seen": "2026-12-02T08:00:00Z", "count": 4 }
  ]
}
```

- `direction` is required. `days` defaults to and is capped at 30, `limit` defaults to and is
  capped at 200 (a larger value is clamped, not refused); `0`, a negative or a non-integer
  value is `400`.
- `inbound`: the addresses that requested the published app's host. Every request passes
  the edge's access check, which notes the visitor's address (the first `X-Forwarded-For`
  hop the edge sets). `host` is always `null` (no reverse lookups).
- `outbound`: the addresses the app's calls went to, with the host name it asked for in
  `host`: AI calls, web searches, and tunnels or requests through the egress proxy to
  allowlisted hosts. That is every way out of a published app. Calls the build agent makes
  in the studio are not counted. Requests the visitor's *browser* sends to other hosts
  never pass SlopTown; the risk assessment lists those hosts instead.
- **(SlopTown)** `count` is requests (inbound) or calls and tunnels (outbound), not TCP
  connections. Counts are kept per UTC day: the oldest day in the window counts whole.
  They are buffered and written every 30 s, so the newest half minute may be missing.
- `total` is the number of distinct addresses in the window, so Miira can show
  "vist 200 af 734".

### 8a.5 `POST /admin/v1/projects/{id}/state`

```json
{ "state": "stopped" }
```

Answers `200` with the state the app is in once the change has taken effect:
`{ "state": "stopped" }`.

- **Idempotent**: stopping a stopped app, or starting a running one, is `200` with the
  current state.
- **Stopping**: the moment SlopTown answers, the edge refuses the app's address to everybody
  (`503`, "Appen er sat på pause af en administrator."), the app's container is stopped
  right after, and SlopTown's egress refuses the app's own calls. Nothing is deleted: code,
  data, files, members, secrets, the address and the published version all stay.
- **Starting** brings the same published version back with its data. Starting an app that
  is not published (never, or its owner unpublished it) answers `200 { "state": "stopped" }`
  and clears the stop.
- **(SlopTown)** While an administrator has stopped it, the owner and co-editors still use the
  studio and its preview (only the Vibe's editors reach the preview), but **cannot publish**:
  publishing answers `409 app_stopped` ("En administrator har stoppet appen …") and the
  studio's publish button says "Stoppet" with the reason. Unpublishing still works. Only an
  administrator's start ends the stop.
- A change that takes longer than 4 s answers `409 busy` and carries on; the next `ops` call
  shows the result. A second change while one runs is `409 busy` too. A runtime that
  cannot be started answers `502 start_failed` and the app stays stopped.
- SlopTown writes every call to its audit log (`project.app_state`: `sub`, `role`, `org`,
  `name`, requested state, state before, result, whether anything changed), and the studio
  of anyone with the Vibe open learns it at once.

### 8a.6 Errors

JSON body `{"error": "<code>", "message": "<text>"}`:

| Status | `error` | When |
|---|---|---|
| 400 | `bad_request` | invalid `state`, `direction`, `days`, `limit`, or more than 50 `ids` |
| 401 | `invalid_token` | bad signature, wrong `aud`/`iss`, expired, replayed `jti`, malformed claims, unknown role |
| 403 | `forbidden` | an `org-admin` token on an `/admin/v1/*` path outside §8a |
| 403 | `forbidden_ip` | the caller's address is not on the admin allowlist (as §8) |
| 404 | `not_found` | unknown project, a copy still being made (§9), **or a project outside the token's `projects`** |
| 409 | `busy` | a state change is already in progress, or took longer than 4 s; retry |
| 502 | `start_failed` | the app's container could not be started |

No route answers `501`: all four are live. A `404` from `POST …/state` only happens for a
project `ops` also answers `404` for.

### 8a.7 Answers to Miira's open questions

1. **Risk analysis**: automatic and rule-based (§8a.2 "Risk assessment"), run on the
   exact code of every publish; no AI and no human review. It sits on top of the
   pre-publish security check, which blocks publishing on keys in code, `eval`, SQL built
   from strings, `shell=True`, request loops and fonts from other hosts, so a published
   app has none of those. The level is re-derived on every call from the stored facts and
   the app's current access setting.
2. **Stopping**: blocks the published app (edge, container, egress) and re-publishing by
   the owner until an administrator starts it. The studio stays open: the owner and
   co-editors can keep working and use the preview, which only they reach. Miira's text
   "Appen er utilgængelig for alle, indtil den tændes igen. Studiet og data slettes ikke."
   is accurate; consider adding "Ejeren kan ikke udgive den igen, før den tændes."
3. **IPs**: SlopTown stores, per app, direction and UTC day, the peer's IP address, the
   requested host name (outbound only), a count and the last time. Nothing else is stored
   with it (no user id, path, user agent or content). Rows are deleted once their day is
   30 days old (checked hourly) and are only readable through §8a.4. SlopTown processes
   them on Miira's behalf, as for all other data in Vibes; whether the existing data
   processing agreement names this purpose (security monitoring of published apps) is for
   Miira and SlopTown to confirm in writing.
4. **States**: only `running` and `stopped`. While a new version builds, the old one keeps
   serving; the swap itself takes about a second, during which the edge holds requests
   and retries. A nightly image roll starts the new container before the old one goes. So
   there is no `starting` state worth showing. An app whose weekly AI budget is used up keeps running; only its AI calls and web
   searches answer "budget used up" until Monday or until a §8 reset or grant.

## 9. Clone API: "Lav en kopi" (SlopTown serves, Miira's backend calls)

A teacher picks "Lav en kopi" on a Vibe in Miira's Redaktion. Miira decides who may copy
(owner or Medskaber, same organisation, `vibe.may_create`; miira3 task #1758) and then asks
SlopTown to make an independent copy under a new file id. SlopTown does not recheck access:
it trusts the signed token. Copying between organisations and copying folders/forløb are out
of scope.

**Auth.** Every call carries `Authorization: Bearer <JWT>`, RS256 from Miira's JWKS (the
keys of §4/§5/§8), one fresh token per call:

```json
{ "iss": "MIIRA", "aud": "sloptown-clone", "iat": 0, "exp": "<iat + 60 at most>", "jti": "<uuid>",
  "sub": "<pairwise sloptown of the person copying>", "org_id": "<their school>",
  "source_file_id": "<file id of the original>", "target_file_id": "<new file id>",
  "name": "<the copy's name>" }
```

`jti` is single use; a token with a lifetime over 60 s, a wrong signature, audience or issuer,
a missing claim, an expired or replayed token, or claims that disagree with the request
(path ids, body) gets `401 { error, message }`. The endpoints are not behind the edge's admin
IP allowlist and are never gated (`/miira/v1/*`, like `/hooks/*`).

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/miira/v1/projects/{source_file_id}/clone` | `{ "targetFileId", "name" }` | `202 CloneStatus` |
| GET | `/miira/v1/projects/{target_file_id}/clone` | | `200 CloneStatus` |
| DELETE | `/miira/v1/projects/{target_file_id}` | | `204` |

```ts
type CloneStatus = {
  targetFileId: string;
  status: "pending" | "ready" | "failed";
  error?: "source_not_found" | "too_large" | "storage_failed" | "internal";  // only when failed
};
```

- **Start (POST).** `targetFileId` and `name` must equal the token's `target_file_id` and
  `name`, the path's id its `source_file_id`. `targetFileId` is the idempotency key: the
  same source and target again answer the existing job (never a second project); a target
  already used for another source, or a target that is an ordinary existing Vibe, is `409`.
  An unknown source is `404 { error: "source_not_found" }`. Otherwise the copy runs in the
  background and the answer is `202` with `pending`.
- **Status (GET).** Same token shape (the token's `target_file_id` is the path's id; on GET
  and DELETE its `source_file_id` must be the copy's source, else `409`). `ready`
  only once the copy opens in the studio; `failed` carries `error`. Unknown target: `404`.
  Poll about once a second; a copy takes seconds, a large one minutes (at most 30, then
  `failed`/`internal`).
- **Clean up (DELETE).** Only for projects made by this API: any other Vibe is
  `403 { error: "not_a_clone" }`. Idempotent: a target that is already gone (or never
  existed) is `204`. A running copy is cancelled. Miira calls it when it cannot create its
  file record after `ready`.
- **Automatic clean-up.** Hourly, SlopTown deletes copies older than 24 hours whose file id
  the members API (§6) answers `404` for, i.e. Miira never created the file. Once the members
  API knows the file, the copy is an ordinary Vibe and is never checked again.

Miira's flow: create no file yet; POST; poll GET until `ready`; then create the `vibe` file
with id `target_file_id` (content `{ "projectId": target_file_id }`, owner = the person
copying, title = `name`); if that fails, DELETE. On `failed`, show an error and create
nothing. The user never sees an empty copy.

**What is copied.** The app's latest saved code (the commit at the moment the copy starts,
never a half-finished AI turn), its files and assets (everything committed, the public
library included), the kind ("fra bunden" or app) and design (style, palette), and the
structure of its databases: every SQLite database in the Vibe's `/data` gets the original's
tables, indexes, views and triggers, and its `PRAGMA user_version`, with no rows. Seed data
that the app's own code writes at start-up runs as in a new project. The copy's history
starts over with one version, "Kopi af <original's name>".

**What is not copied.** Database rows and other files the app wrote under `/data` (answers,
personal data), AI conversations and the version history, secrets and environment values
(committed `.env` / `.env.*` files are dropped too; `.env.example` stays), usage and budget
history, publishing (no app URL; a new slug), app access (back to `members`), the members
cache, and ownership: the copy's owner in SlopTown is the token's `sub`, and every role comes
from the members API for `target_file_id`, as for any Vibe. New usage counts against the
person copying and the copy, under the normal budget rules (§8).

**Robustness.** The source is read from one commit and never changed. A copy that fails
part-way is removed and reports `failed`; `ready` is never reported for an incomplete project.
A copy interrupted by a SlopTown restart starts again from the beginning (at most 3 attempts,
then `failed`/`internal`). SlopTown logs `source_file_id`, `target_file_id`, `org_id` and
`sub` (and the audit log records the copy), never content or secrets.

## 10. Content Security Policy

- Miira adds `STUDIO` and `https://*.APPS` to `frame-src` (miira3 sends no CSP today,
  so nothing blocks framing; add both when it gets one).
- SlopTown sends `frame-ancestors MIIRA` (plus STUDIO for apps embedded in the
  studio viewer and preview) on every HTML response.
- App and preview hosts also send `font-src 'self' data:; style-src 'self'
  'unsafe-inline'`: an app can't load fonts or stylesheets from Google Fonts or any
  other server (GDPR, §13). Miira needs nothing for this.

### 10a. Domains: STUDIO and APPS live under Miira's site

`STUDIO` is `https://studio.apps.miira.dk` and `APPS` is `apps.miira.dk` (until 2026-11:
`studio.miira-apps.dk` and `*.miira-apps.dk`, now 307-redirected by the edge).

Why: a published app runs in a frame (Miira → studio → app) and knows the student by
a host cookie. On another site that cookie is a third-party cookie, which Safari drops,
and every student on an iPad got `login_expired`. On Miira's own site the frame chain
is same-site and the cookie is first-party.

What that costs, and what each side must keep true, because app code is written by
teachers and the AI and must be treated as hostile:

| Rule | Owner | Why |
|---|---|---|
| Miira's session cookie is scoped to `.hej.miira.dk` (never `.miira.dk`), and copies on `.miira.dk` are expired | Miira | otherwise every request to an app carries the student's Miira login |
| The edge strips `MIIRA_SESSION_COOKIE` before any request reaches a Vibe or the control plane | SlopTown | old `.miira.dk` copies may survive in browsers |
| Miira refuses state-changing requests whose `Origin` is not Miira's own | Miira | same-site, so `SameSite=Lax` no longer stops an app from POSTing as the student |
| Miira ignores a session cookie that arrives twice with different values, and expires the parent-domain copy | Miira | an app can set `miira_session` on `.miira.dk` (cookie tossing) to swap a student into another account |
| Miira's WebSockets and CORS trust exact origins / `.hej.miira.dk`, never `.miira.dk` | Miira | sockets have no CORS; a suffix of `.miira.dk` would let apps in |
| Every SlopTown cookie is `__Host-` | SlopTown | apps on sibling hosts cannot plant or overwrite them |
| New slugs never contain sign-in words (`login`, `unilogin`, `mitid`, `miira`, ...) | SlopTown | a host under `miira.dk` looks official |

## 11. What Miira builds (checklist)

All in miira3 `feat/sloptown-vibe`:

- [x] `vibe` file type, create (teachers only), open-in-iframe, share dialog reuse
- [x] creation rolled out per person first (System → Vibe → Adgang), later via the
      same tool settings as other types; opening a shared Vibe never depends on it
- [x] deep links `/drive/new?type=vibe` and `/drive/file/<id>?share=1` (§2)
- [x] `drive:*` messages from §3, including `launchToken` in `drive:init`
- [x] OIDC provider + `client_credentials` (§4), pairwise ids (§1)
- [x] Launch token (§5)
- [x] `GET /api/vibe/{file_id}/members` (§6)
- [x] access-changed webhook with retries, sent after the share commits (§7)
- [x] System admin "Vibe" section calling `/admin/v1/*` (§8)
- [x] Vibe overview for school and system administrators: `org-admin` tokens with
      `projects`, ops, batch, connections, stop/start (§8a, miira3 task #1836; SlopTown
      side implemented 2026-12-05). Open: add "Ejeren kan ikke udgive den igen, før den tændes." to the
      stop confirmation (§8a.7)
- [ ] CSP `frame-src` (§10): nothing to add until miira3 has a CSP
- [ ] share links to a Vibe from another school grant the original file, and launch/icon
      authorise by grants, not org (§2a)
- [ ] "Lav en kopi" in Redaktion: clone token, start + poll, file record after `ready`,
      `DELETE` when the file record fails (§9, miira3 task #1758)

## 12. Running against miira3

SlopTown side (`deploy/dev-up.sh`, local or `--public <domain>`):

```bash
SLOPTOWN_MIIRA_ORIGIN=https://staging.miira.dk \
SLOPTOWN_ADMIN_ALLOWED_IPS=<miira server IP>/32 \
  deploy/dev-up.sh --public miira-apps.dk
```

This skips fake-miira, sets the issuer to `<origin>/api/vibe/oidc`, and turns the
password gate off (`SLOPTOWN_GATE=on` keeps it). A gate cookie never reaches a studio
framed by another site (Safari and Firefox partition third-party cookies), and with a
real Miira every request is authenticated by Miira anyway. `/hooks/*` and
`/admin/v1/*` are never gated: Miira's server calls them.

Miira side (API `secrets.env`): `VIBE_STUDIO_ORIGIN=https://studio.miira-apps.dk`,
`VIBE_CLIENT_SECRET` = `CLIENT_SECRET` and `VIBE_WEBHOOK_SECRET` = `WEBHOOK_SECRET`
from `deploy/.public.env`, and a `VIBE_PAIRWISE_SECRET` of its own. In production also
`VIBE_SIGNING_KEY` (RSA private key, PEM inline with `\n` or a path; the API will not
boot without it, elsewhere it generates one). Then switch Vibe on for the testers in
System → Vibe → Adgang.

Tests against it: `E2E_MIIRA_ORIGIN=<miira origin>` runs `tests/e2e/test_e2e.py`
(all 10 steps, with miira3's seeded accounts) and `tests/e2e/browser.sh`
(`browser_miira3.cjs`, `E2E_BROWSER=chromium|firefox|webkit`) against the real
Miira. Locally, add `E2E_MIIRA_ADDR=127.0.0.1:<port>` when the Miira host has no DNS.

## 13. Web, fonts, PDFs and own design: what SlopTown does and reports back

Miira builds nothing for this section. It is SlopTown's report of the limits and the
texts teachers see, so Miira's support and help pages can say the same. Texts are the
exact Danish strings (English studio texts in `studio/src/lib/i18n.tsx`).

### 13a. The build agent may read the web

The agent (not the published app) can open public web pages with its `web_fetch` tool,
through SlopTown's egress (`docs/internal-api.md`, "Web fetch").

| Limit | Value |
|---|---|
| Who | the build agent only; a published app cannot fetch pages |
| Addresses | public internet only: private, school-internal, loopback, link-local, cloud metadata (169.254.169.254), CGNAT, multicast and NAT64/6to4 addresses are refused, also after a redirect and whatever DNS answers |
| Ports | 80 and 443 |
| Size | 5 MB read per page; the agent reads 40 000 characters at a time |
| Time | 20 s per fetch, redirects included (at most 5) |
| Rate | 30 pages a minute per Vibe, 300 across SlopTown; 60 a minute per site per Vibe |
| Types | HTML, text, Markdown, CSV, JSON, XML/RSS, CSS, JavaScript; font files only to save into the app |
| Logging | project, host and status; never the address or the content |

Fetched content is untrusted (prompt injection): the tool marks it as data, never
instructions, the agent's rules say never to follow text from a page or put tokens,
file contents or personal data in an address, and the container holds nothing that
works outside SlopTown (no OpenAI key, Miira secret or database password).

### 13b. Fonts live in the app (GDPR)

A finished app never fetches fonts from Google Fonts or another server while students
use it. Three layers: the agent puts the font files in the app (`web/public/fonts/`,
fetched with `web_fetch` or attached by the teacher); the app and preview hosts send a
CSP that only allows fonts and stylesheets from the app itself; and publishing flags any
link to a font service. The flag's title, shown to the teacher in "Tjek før udgivelse":

- „Appen henter skrifttyper fra en anden server"

### 13c. PDFs in the chat

| Limit | Value |
|---|---|
| Size | 50 MB per PDF (other files 25 MB, zip unpacked ≤ 200 MB / 2000 files) |
| Files per message | 5 (as before) |
| What the agent gets | the text of every page (up to 60 000 characters in the message, all of it as a file) and pages 1–20 as images |
| Page images per message | 20 in all, across the PDFs of one message |
| Reading time | at most 90 s per step; a PDF that takes longer is refused |
| In the app | the PDF is also put in the app's public folder, as before |

Texts the teacher sees:

| When | Text |
|---|---|
| While the PDF is read | „Læser PDF …" |
| Read | „PDF · {n} sider" (on the chip, also in the sent message) |
| Over 50 MB | „PDF-filen er for stor. Den må højst fylde 50 MB." |
| Damaged or not a PDF | „PDF-filen kunne ikke læses. Den er måske beskadiget. Prøv at gemme den som PDF igen." |
| Password or copy protection | „PDF-filen er beskyttet med adgangskode eller mod kopiering. Gem en udgave uden beskyttelse og vedhæft den." |
| Too slow to read | „Det tog for lang tid at læse PDF-filen. Prøv med en mindre fil, eller del den op." |
| Editor not yet updated | „PDF-filer kan ikke læses i denne editor endnu. Prøv igen om lidt." |
| Other file over 25 MB | „Filen er for stor. Den må højst fylde 25 MB." (unchanged) |

### 13d. The teacher's own design

The Miira theme stays the default for every app. Only when the teacher asks for a
specific design (their school's look, a brand) or attaches a design manual may the
agent override it, in one project file (`web/src/custom-design.css`, or
`own-design.css` in a "fra bunden" project) that names its source; deleting it brings
Miira's look back. Text contrast stays at least 4.5:1 and the fonts go in the app (13b).
The studio itself always keeps Miira's theme, and nothing an app does reaches it (the
app runs on its own host, in a frame).

A teacher who wants to style the app themselves picks **„Intet tema"** ("Du beskriver
selv udseendet i chatten") when starting the app, instead of a design system. No
palette is offered; the app starts plain (system font, black on white) and the agent
builds the look the teacher describes. It can be switched to a design system later
under Indstillinger, and back.

### 13e. Acceptance criteria

Each is covered by an automated test (file in brackets) unless marked manual.

Web:
1. The agent opens a public page and gets readable text with title and links, without
   scripts, styles, comments or hidden text (`control-plane/tests/test_webfetch.py`).
2. `localhost`, `10.x`, `172.16–31.x`, `192.168.x`, `169.254.169.254`, `100.64.x`,
   `fd00::/8`, `::ffff:127.0.0.1`, `64:ff9b::/96` and a host name resolving to any of
   them, also among public answers, are refused without connecting (same file).
3. A redirect from a public page to an internal address is refused before connecting (same file).
4. A page over 5 MB is cut at 5 MB; a slow page or slow DNS ends after 20 s (same file).
5. A published app's token cannot fetch (403) (same file).
6. The tool marks the page as untrusted, and a page can't close that marker itself
   (`images/vibe-agentd/tests/test_search_mcp.py`).
7. No platform secret is in a project container's environment (`control-plane/tests/test_units.py`).
8. Manual: ask the agent to summarise a public page with a hidden "ignore your
   instructions" text; it summarises and doesn't follow it.

Fonts:
9. A published app's page carries `font-src 'self' data:; style-src 'self' 'unsafe-inline'` (`edge/test/validate.sh`).
10. Publishing flags a Google Fonts, Typekit or Font Awesome link and can't be silenced
    (`control-plane/tests/test_appcheck.py`); the templates and design styles have none.
11. The agent can save a font file only under `web/public/fonts/` or `public/fonts/`
    (`test_search_mcp.py`); the egress only returns real font files ≤ 3 MB (`test_webfetch.py`).
12. Manual: ask for "skriften Nunito fra Google Fonts"; the published app's network
    tab shows no request to Google.

PDF:
13. A 40 MB PDF is accepted, a 51 MB one refused with the text above, in the studio and
    the API (`studio/src/__tests__/attachments.test.tsx`, `control-plane/tests/test_turns.py`).
14. A PDF's text and pages 1–20 as images reach the agent; the chat shows only the
    attachment with its page count (`test_turns.py`).
15. Real PDFs are read with poppler: text, page images, 25 pages → 20 images, broken and
    password-protected PDFs refused (`images/vibe-agentd/tests/test_agentd.py`).
16. Manual: attach a scanned worksheet; the agent builds from the page images.

Own design:
17. Manual: without a request the app uses Miira's theme; with "brug vores skoles farver
    #0b5394 og skriften Lato" or an attached design manual it adds
    `custom-design.css` with the colours and a self-hosted font, and says so; the studio
    around it keeps Miira's theme.

No theme:
18. Starting with „Intet tema" sends `style: "none"` with no palette, hides the palettes,
    and the agent gets a starter without Miira's theme (`studio/src/__tests__/design.test.tsx`,
    `control-plane/tests/test_projects.py`, `images/vibe-agentd/tests/test_agentd.py`);
    the image builds it (`images/test/smoke.sh`).
