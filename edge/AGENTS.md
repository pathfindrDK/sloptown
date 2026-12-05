# edge/ — Caddy front door and host firewall rules

Owner of everything between the internet and SlopTown's containers. `egress.env`
in this directory belongs to the egress proxy (see `control-plane/AGENTS.md`).

## Files

| Path | |
|---|---|
| `common.caddy` | snippets `(studio)` and `(apps)`, imported by both Caddyfiles. All routing lives here |
| `Caddyfile` | production: `{$STUDIO_HOST}` and `*.{$APPS_DOMAIN}`; the apps site takes its certificate from the `apps_tls` snippet (`TLS_MODE`) |
| `Caddyfile.dev` | plain http on :8080 for `studio.sloptown.localhost`, `miira.sloptown.localhost` (→ fake-miira), `*.apps.sloptown.localhost` |
| `Caddyfile.public` | public *test* on a real domain (`dev-up.sh --public`): Let's Encrypt, fake Miira on `miira.<domain>`, every host behind `gate.py`. Studio and miira hosts use `apps_tls` too, because Caddy treats them as covered by the `*.<domain>` site (in acme mode cp `/edge/tls-ask` approves them); the apex uses `apex_tls` |
| `gate-on.caddy` / `gate-off.caddy` | the `gate` snippet `Caddyfile.public` imports per `GATE_MODE` (default `on`). On: `forward_auth` to `gate.py` for everything but `/hooks/*`, `/admin/v1/*` and `/miira/v1/*` (Miira's server calls, which carry their own HMAC/JWT auth). Off: nothing, for a real Miira as IdP (`dev-up.sh` with `SLOPTOWN_MIIRA_ORIGIN`), where a gate cookie would never reach a studio framed by Miira's site |
| `tls-acme.caddy` / `tls-file.caddy` | the `apps_tls` and `apex_tls` snippets both Caddyfiles import per `TLS_MODE` (default `acme`). Acme: `tls { on_demand }` for app hosts, Let's Encrypt (50 new certificates per week per domain). File: one wildcard certificate for `*.APPS_DOMAIN` and `APPS_DOMAIN` from `/etc/caddy/tls/{fullchain.pem,priv.pem}` (mounted read-only from `/etc/sloptown/tls`), nothing requested from Let's Encrypt |
| `legacy-on.caddy` / `legacy-off.caddy` | imported by `Caddyfile` per `LEGACY_MODE` (default `off`). On: sites for `LEGACY_STUDIO_HOST` and `*.LEGACY_APPS_DOMAIN` that only 307 (temporary, so a rollback is instant) to the same path on `STUDIO_HOST` / `<label>.APPS_DOMAIN`. Certificates: `legacy-tls-file.caddy` (old wildcard at `/etc/caddy/tls-legacy`, `LEGACY_TLS_MODE=file`) or `legacy-tls-acme.caddy` (on demand; cp `/edge/tls-ask` vouches via `SLOPTOWN_LEGACY_*`). For the 2026-11 move from `miira-apps.dk` to `apps.miira.dk` |
| `gate.py` | stdlib password gate for the public test: one login sets a `Domain=<domain>` cookie checked by `forward_auth` on every host (basic auth can't work across subdomains and iframes). `common.caddy` strips its cookie before requests reach apps |
| `Containerfile` | xcaddy build with `caddy-ratelimit`, the studio SPA from `STUDIO_IMAGE`, the Caddyfiles |
| `nftables/sloptown.nft` | table `inet sloptown_vibe`: project bridges (`vb*`) may reach only aardvark-dns on the host; temporary chains `*_cve_2026_98432` drop every TCP packet carrying IPv4 options (interim mitigation until the host kernel is fixed; remove then, together with `GODEBUG=multipathtcp=0` in the `Containerfile` and the MPTCP sysctl in `deploy/harden-host.sh`) |
| `test/validate.sh` | builds the image, `caddy validate`s all three configs (and both with `TLS_MODE=file`), runs the dev config against mocks, and the public config with a self-signed `*.example.test` certificate: every host serves it and no ACME issuance starts (39 checks) |
| `test/test_gate.py` | pytest for `gate.py` (tokens, open-redirect guard, login and check flow) |
| `test/mock.py` | mock control plane (`forward_auth` answers) and echo app |

Env used by the Caddyfiles: `STUDIO_HOST`, `APPS_DOMAIN`, `STUDIO_ORIGIN`,
`MIIRA_ORIGINS` (space separated), `CP_UPSTREAM` (`sloptown-cp:8000`),
`ADMIN_ALLOWED_IPS` (space separated CIDRs), `ACME_EMAIL`, `TLS_MODE` (`acme`|`file`),
`FAKE_MIIRA_UPSTREAM` (dev), `MIIRA_SESSION_COOKIE` (default `miira_session`),
`LEGACY_MODE`, `LEGACY_STUDIO_HOST`, `LEGACY_APPS_DOMAIN`.

Miira's session cookie is stripped (`strip_miira_cookie`) from every request the edge
proxies to the control plane or a Vibe: studio and apps share Miira's site, and a
browser may still hold a copy scoped to `.miira.dk`.


Caching: the studio's `/assets/*` (hashed) are `immutable`; every other studio response and
every app page (a path without a file extension, or `.html`) gets `Cache-Control: no-cache`
unless the upstream set its own (`header ?Cache-Control`). Without it browsers guessed a
freshness of 10% of the page's age and kept an old studio, or an old app, for hours after a
deploy or a republish.

## Routing

Studio host:
- `/api/* /auth/* /hooks/* /admin/v1/* /miira/v1/*` → control plane (`flush_interval -1` for SSE).
  `/admin/v1/*` answers 403 unless the client IP is in `ADMIN_ALLOWED_IPS` (the §8 admin API
  and the Vibe overview's operations API, §8a: same Miira backend, same allowlist). `/miira/v1/*` (the
  clone API, `docs/miira-integration.md` §9) has no IP allowlist: every call carries a
  single-use Miira-signed JWT, and Miira's preview servers must reach it too.
- Everything else: SPA from `/srv/studio` with `index.html` fallback; `/assets/*` cached immutable.
- `/edge/*` and `/internal/*` are never proxied from here.

App and preview hosts (`<slug>.APPS`, `preview-<slug>.APPS`):
1. strip every incoming `X-Vibe-*` and `X-Sloptown-*` header;
2. preview only: set `X-Vibe-View-As` from the `vibe_view_as` cookie;
3. `/_vibe/session` → cp `/edge/session?<query>` (sets the host-only cookie);
4. `forward_auth` to cp `/edge/auth/preview` or `/edge/auth/app`, copying
   `X-Vibe-Edge-Secret X-Vibe-User X-Vibe-Name X-Vibe-Role X-Vibe-Classes X-Vibe-Upstream`.
   A non-2xx answer (302 to `/auth/app-login`, 403, `503 app_stopped` for an app an
   administrator stopped) goes straight to the client. The control plane reads the
   visitor's address from the `X-Forwarded-For` that `forward_auth` sets (inbound peers
   for Miira's overview), so never pass a client's own `X-Forwarded-For` through;
5. `reverse_proxy {http.request.header.X-Vibe-Upstream}`, removing
   `X-Vibe-Upstream`/`X-Vibe-View-As`; websockets (Vite HMR) pass through.

Both: `Content-Security-Policy: frame-ancestors …` set after the upstream
(`>` prefix), so apps cannot loosen it. App and preview hosts add
`font-src 'self' data:; style-src 'self' 'unsafe-inline'`: no fonts or stylesheets
from Google Fonts or any other server (GDPR: every pupil's browser would send its IP
there). Inline styles stay allowed (React `style={}`, Vite's dev styles). Never widen
it with a font CDN; the agent puts fonts in the app (`template/AGENTS.md` rule 3) and
publishing flags font links (`appcheck` `external-font`). Rate limits: rate limits: studio 1200/min per client IP,
apps 6000/min per client IP **and host** (`app_ip` keyed `"{remote_host} {host}"`).
Keying apps by host matters: with one bucket per IP, a Vibe polling ~10/s used up a
teacher's whole budget and the studio's `preview-*` iframe got 429s too. Request
loops are also caught before publishing (`control-plane/sloptown/appcheck.py`).

## Build and test

```bash
edge/test/validate.sh                               # builds edge:test with a placeholder studio
EDGE_IMAGE=localhost:5000/sloptown/edge:latest edge/test/validate.sh   # test a built image
nft -c -f edge/nftables/sloptown.nft                # syntax check only, applies nothing
```

## Invariants

- The edge is the **only** place identity headers come from. Never add a route
  on an app host that skips step 1 or 4.
- Matchers inside `route` are evaluated when each directive runs, so a `rewrite`
  changes what later matchers see. Rewrite inside `reverse_proxy { rewrite … }`
  instead (that is why `/_vibe/session` is written that way).
- Rate limiting needs the `caddy-ratelimit` plugin, hence the xcaddy build.
  `order rate_limit before basic_auth` must stay in both global blocks.
- `TLS_MODE=acme` issues one certificate per app host and hits Let's Encrypt's
  50-per-week limit with a few dozen Vibes. `TLS_MODE=file` serves one
  wildcard certificate (Sectigo `*.miira-apps.dk` + `miira-apps.dk`, valid to
  2027-05-15; renewal is manual: replace both files, restart the edge).
  `fullchain.pem` must start with the leaf certificate, then the chain.
  The private key is never in the repo or an image: it lives only in
  `/etc/sloptown/tls` and is mounted read-only.
- A wildcard covers one label: `x.miira-apps.dk`, not `a.b.miira-apps.dk`.
  App hosts are `<slug>.APPS` and `preview-<slug>.APPS`, so keep them single-label.
- nftables: measured on this host (podman 5.7 / netavark 1.16, rootful), an
  `--internal` network still reaches every host service on its gateway IP
  (sshd :5700, smtp :25 were open). The input chain closes that. Rootless
  project networks live in the rootless netns and have no such path. The rules
  match interface names `vb*`, so the control plane must create networks with
  `network_interface: "vb<8 hex>"`. Never load them with `nftables.service`:
  the stock `/etc/nftables.conf` flushes the whole ruleset, which wipes
  Docker's and netavark's rules on this shared host. `deploy/systemd/sloptown-nft.service`
  loads only this table.
- Traffic inside one project bridge (container ↔ egress, cp/edge → container)
  is layer 2 and not filtered. Services reachable there must authenticate.
