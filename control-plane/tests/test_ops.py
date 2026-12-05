"""Operations API for Miira's Vibe overview (contract §8a, ops.py): org-admin scope, the
ops object, batch, connections (peerlog.py), stop/start, and the risk check (risk.py)."""

import asyncio
import io
import tarfile
import time
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import select

from .a_support import ISSUER, KEYS, bdb, db, dev_base, env, pytestmark  # noqa: F401

APPS = "apps.sloptown.localhost"


def token(role: str = "system-admin", aud: str = "sloptown-admin", exp_in: int = 60, jti: str | None = None, **extra) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": aud, "sub": "admin-sub", "name": "Lone Lærer", "role": role,
              "iat": now, "exp": now + exp_in, "jti": jti or str(uuid.uuid4()), **extra}
    return jwt.encode(claims, KEYS.private, algorithm="RS256", headers={"kid": "k1"})


def sys_admin() -> dict:
    return {"Authorization": f"Bearer {token()}"}


def org_admin(*projects: str, **extra) -> dict:
    return {"Authorization": f"Bearer {token('org-admin', org='org-pairwise', projects=list(projects), **extra)}"}


def tar_of(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


STORING_APP = {
    "api/main.py": (
        "from miira_vibe import db, current_user\n"
        "@app.post('/svar')\n"
        "async def svar(user = Depends(current_user)):\n"
        "    with db.session() as c:\n"
        "        c.execute('INSERT INTO svar (navn, tekst) VALUES (?, ?)', (user.name, 'x'))\n"
    ),
    "web/src/App.tsx": "export default function App() { return <p>Hej</p> }\n",
}


async def published(env, pid="o1", files=None, owner_sub="s-t"):
    owner = await env.user(owner_sub)
    p = await env.project(pid, owner_sub, owner)
    content = tar_of(files or {"web/src/App.tsx": "export default () => null\n"})
    env.mock.post(f"{dev_base(pid, 4097)}/export").respond(200, content=content, headers={"x-vibe-sha": "a" * 40})
    r = await env.client.post(f"/api/projects/{pid}/publish", json={"sha": "a" * 7}, headers=owner)
    assert r.status_code == 200, r.text
    return p, owner


async def settle() -> None:
    """Wait for state changes still running after their answer (the container stop)."""
    from sloptown import ops

    for _ in range(100):
        if not ops._changing:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("state change did not finish")


def fwd(host: str, ip: str = "203.0.113.7") -> dict:
    return {"X-Forwarded-Host": host, "X-Forwarded-Uri": "/", "X-Forwarded-Proto": "https", "X-Forwarded-For": ip}


# --- auth and scope ---------------------------------------------------------------------


async def test_system_admin_reaches_every_route(env):
    await published(env, "o1")
    owner2 = await env.user("s-u")
    await env.project("o2", "s-u", owner2)
    for pid in ("o1", "o2"):
        assert (await env.client.get(f"/admin/v1/projects/{pid}/ops", headers=sys_admin())).status_code == 200
        r = await env.client.get(f"/admin/v1/projects/{pid}/connections?direction=inbound", headers=sys_admin())
        assert r.status_code == 200 and r.json() == {"total": 0, "items": []}
    r = await env.client.get("/admin/v1/projects/ops?ids=o1,o2", headers=sys_admin())
    assert r.status_code == 200 and set(r.json()["items"]) == {"o1", "o2"}
    r = await env.client.post("/admin/v1/projects/o2/state", json={"state": "stopped"}, headers=sys_admin())
    assert r.status_code == 200 and r.json() == {"state": "stopped"}


async def test_org_admin_only_reaches_its_projects_and_never_gets_403(env):
    await published(env, "o1")
    await published(env, "o2", owner_sub="s-u")
    for path in ("/admin/v1/projects/o2/ops", "/admin/v1/projects/o2/connections?direction=outbound"):
        r = await env.client.get(path, headers=org_admin("o1"))
        assert r.status_code == 404 and r.json()["error"] == "not_found", path
    r = await env.client.post("/admin/v1/projects/o2/state", json={"state": "stopped"}, headers=org_admin("o1"))
    assert r.status_code == 404
    # Unknown and foreign look the same.
    unknown = await env.client.get("/admin/v1/projects/nope/ops", headers=org_admin("o1", "nope"))
    assert unknown.status_code == 404 and unknown.json() == (await env.client.get(
        "/admin/v1/projects/o2/ops", headers=org_admin("o1"))).json()
    r = await env.client.get("/admin/v1/projects/ops?ids=o1,o2,nope", headers=org_admin("o1"))
    assert r.status_code == 200 and list(r.json()["items"]) == ["o1"]
    r = await env.client.get("/admin/v1/projects/o1/ops", headers=org_admin("o1"))
    assert r.status_code == 200 and r.json()["state"] == "running"
    r = await env.client.post("/admin/v1/projects/o1/state", json={"state": "stopped"}, headers=org_admin("o1"))
    assert r.status_code == 200 and r.json() == {"state": "stopped"}
    # o2 was never touched.
    r = await env.client.get("/admin/v1/projects/o2/ops", headers=sys_admin())
    assert r.json()["state"] == "running"


async def test_org_admin_is_forbidden_outside_the_ops_routes(env):
    for method, path, body in (
        ("GET", "/admin/v1/budget-settings", None),
        ("GET", "/admin/v1/budgets/limited", None),
        ("GET", "/admin/v1/usage", None),
        ("GET", "/admin/v1/egress-settings", None),
        ("POST", "/admin/v1/budgets/reset", {"subject": "project", "id": "o1", "bucket": "app"}),
    ):
        r = await env.client.request(method, path, json=body, headers=org_admin("o1"))
        assert r.status_code == 403 and r.json()["error"] == "forbidden", path
    assert (await env.client.get("/admin/v1/budget-settings", headers=sys_admin())).status_code == 200


async def test_bad_tokens_are_401_invalid_token(env):
    await published(env, "o1")
    url = "/admin/v1/projects/o1/ops"
    jti = str(uuid.uuid4())
    assert (await env.client.get(url, headers={"Authorization": f"Bearer {token(jti=jti)}"})).status_code == 200
    bad = [
        {"Authorization": f"Bearer {token(jti=jti)}"},  # replayed
        {"Authorization": f"Bearer {token(aud='sloptown-clone')}"},
        {"Authorization": f"Bearer {token(exp_in=-120)}"},
        {"Authorization": f"Bearer {token('org-admin', org='o')}"},  # no projects
        {"Authorization": f"Bearer {token('org-admin', org='o', projects='o1')}"},  # not an array
        {"Authorization": f"Bearer {token('org-admin', org='o', projects=['o1', 7])}"},
        {"Authorization": f"Bearer {token('laerer')}"},  # any other role
        {"Authorization": f"Bearer {token('org-admin', org=5, projects=['o1'])}"},
        {},
    ]
    for h in bad:
        r = await env.client.get(url, headers=h)
        assert r.status_code == 401 and r.json()["error"] == "invalid_token", (h, r.text)
    # The §8 routes answer the same.
    r = await env.client.get("/admin/v1/budget-settings", headers={"Authorization": f"Bearer {token('laerer')}"})
    assert r.status_code == 401 and r.json()["error"] == "invalid_token"


async def test_batch_limits(env):
    await published(env, "o1")
    many = ",".join(f"x{i}" for i in range(51))
    r = await env.client.get(f"/admin/v1/projects/ops?ids={many}", headers=sys_admin())
    assert r.status_code == 400 and r.json()["error"] == "bad_request"
    fifty = ",".join(["o1"] + [f"x{i}" for i in range(49)])
    r = await env.client.get(f"/admin/v1/projects/ops?ids={fifty}", headers=sys_admin())
    assert r.status_code == 200 and list(r.json()["items"]) == ["o1"]
    r = await env.client.get("/admin/v1/projects/ops?ids=", headers=sys_admin())
    assert r.status_code == 200 and r.json() == {"items": {}}


async def test_a_copy_in_progress_is_unknown(env, db):
    from sloptown.models import Project

    await published(env, "o1")
    (await db.get(Project, "o1")).status = "cloning"
    await db.commit()
    assert (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).status_code == 404
    r = await env.client.get("/admin/v1/projects/ops?ids=o1", headers=sys_admin())
    assert r.json() == {"items": {}}


# --- the ops object ---------------------------------------------------------------------


async def test_ops_object_values(env, monkeypatch):
    from sloptown.config import get_settings

    monkeypatch.setattr(get_settings(), "brave_api_key", "k")
    monkeypatch.setenv("EGRESS_ALLOWLIST", "api.github.com:443,*.dmi.dk")
    owner = await env.user("s-t")
    await env.project("never", "s-t", owner)
    r = (await env.client.get("/admin/v1/projects/never/ops", headers=sys_admin())).json()
    assert r == {"state": "stopped", "patched_at": None, "patch_level": None, "risk": None, "firewall": []}

    await published(env, "o1", STORING_APP)
    r = (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()
    assert r["state"] == "running"
    assert r["patch_level"] == "vibe-runtime 20261128-0312"
    assert r["patched_at"].endswith("Z") and datetime.fromisoformat(r["patched_at"].replace("Z", "+00:00")) <= datetime.now(UTC)
    assert r["risk"]["level"] == "mellem" and r["risk"]["assessed_at"].endswith("Z")
    assert "gemmer sine egne data" in r["risk"]["summary_md"] and "<" not in r["risk"]["summary_md"]
    fw = r["firewall"]
    assert fw[0] == {"port": 443, "protocol": "tcp", "direction": "inbound", "peer": None}
    assert all(isinstance(rule["port"], int) and rule["direction"] in ("inbound", "outbound") for rule in fw)
    outbound = [(rule["peer"], rule["port"]) for rule in fw if rule["direction"] == "outbound"]
    assert outbound == [("openai.test", 443), ("api.search.brave.com", 443), ("api.github.com", 443), ("*.dmi.dk", 443), ("*.dmi.dk", 80)]
    assert all(rule["protocol"] == "tcp" for rule in fw)

    # Opening a data-keeping app to the whole internet makes it "høj" (UTF-8 ø).
    r = await env.client.patch("/api/projects/o1", json={"access": "public"}, headers=owner)
    assert r.status_code == 200, r.text
    raw = (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).content
    assert '"level":"høj"'.encode() in raw


async def test_risk_levels():
    from sloptown.risk import assess, facts_from_tar

    now = datetime.now(UTC)
    plain = facts_from_tar(tar_of({"index.html": "<h1>Hej</h1>"}), "scratch")
    assert assess(plain, "members", now)["level"] == "lav"
    assert assess(plain, "miira", now)["level"] == "mellem"
    assert assess(None, "members", now) is None

    template = facts_from_tar(tar_of({
        "api/main.py": "from miira_vibe import ai, current_user, members\nasync def f(user=Depends(current_user)):\n    return await ai.chat([], user=user)\n",
        "web/src/App.tsx": "const x = await fetch('/api/hej') // https://react.dev/learn\n",
    }))
    assert template["ai"] and template["identity"] and not template["storesData"] and template["browserHosts"] == []
    assert assess(template, "members", now)["level"] == "mellem"

    storing = facts_from_tar(tar_of(STORING_APP))
    assert storing["storesData"]
    assert assess(storing, "members", now)["level"] == "mellem"
    assert assess(storing, "public", now)["level"] == "høj"

    tracker = facts_from_tar(tar_of({"web/index.html": '<script src="https://cdn.tracker-analytics.dk/t.js"></script>'}))
    assert tracker["browserHosts"] == ["cdn.tracker-analytics.dk"]
    out = assess(tracker, "members", now)
    assert out["level"] == "høj" and "`cdn.tracker-analytics.dk`" in out["summary_md"]

    # Code outside api/ never runs on the server; node_modules is not the app's code.
    ignored = facts_from_tar(tar_of({
        "scripts/x.py": "c.execute('INSERT INTO t VALUES (1)')",
        "web/node_modules/x/index.js": "fetch('https://evil-host.dk/')",
    }))
    assert not ignored["storesData"] and not ignored["browserHosts"]


async def test_patch_level_follows_the_runtime_image(env, db):
    from sloptown.config import get_settings
    from sloptown.models import Project

    await published(env, "o1")
    first = (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()
    assert first["patch_level"] == "vibe-runtime 20261128-0312"
    earlier = datetime(2026, 11, 28, 3, 12, tzinfo=UTC)
    (await db.get(Project, "o1")).runtime_patched_at = earlier
    await db.commit()
    # Republishing on the same image applies no update.
    env.mock.post(f"{dev_base('o1', 4097)}/export").respond(200, content=b"T", headers={"x-vibe-sha": "b" * 40})
    owner = await env.user("s-t")
    assert (await env.client.post("/api/projects/o1/publish", json={"sha": "b" * 7}, headers=owner)).status_code == 200
    again = (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()
    assert again["patched_at"] == "2026-11-28T03:12:00Z"

    env.orch.runtime_image, env.orch.runtime_label = "sha256:fake-runtime-2", "20261205-0300"
    r = await env.client.post("/internal/images/rolled", json={}, headers={"X-Sloptown-Internal": get_settings().internal_secret})
    assert r.status_code == 200 and r.json()["runtimesRolled"] == 1
    rolled = (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()
    assert rolled["patch_level"] == "vibe-runtime 20261205-0300" and rolled["patched_at"] > "2026-11-28T03:12:00Z"
    db.expire_all()
    assert (await db.get(Project, "o1")).runtime_image == "sha256:fake-runtime-2"


# --- state --------------------------------------------------------------------------------


async def test_stop_and_start(env, db):
    from sloptown.models import AuditLog

    p, owner = await published(env, "o1")
    host = f"{p['slug']}.{APPS}"
    url = "/admin/v1/projects/o1/state"
    for _ in range(2):  # idempotent
        r = await env.client.post(url, json={"state": "stopped"}, headers=org_admin("o1"))
        assert r.status_code == 200 and r.json() == {"state": "stopped"}
        await settle()  # the container stop runs after the answer
    assert env.orch.containers["vibe-run-o1"]["running"] is False
    assert "o1" in env.orch.published  # nothing removed: code, volume, publishing identity

    r = await env.client.get("/edge/auth/app", headers=fwd(host))
    assert r.status_code == 503 and r.json()["error"] == "app_stopped"
    proj = (await env.client.get("/api/projects/o1", headers=owner)).json()
    assert proj["appStopped"] is True and proj["publishedSha"] == "a" * 40
    r = await env.client.post("/api/projects/o1/publish", json={"sha": "a" * 7}, headers=owner)
    assert r.status_code == 409 and r.json()["error"] == "app_stopped"
    # A stopped app has no open ports.
    assert (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()["firewall"] == []

    for _ in range(2):
        r = await env.client.post(url, json={"state": "running"}, headers=sys_admin())
        assert r.status_code == 200 and r.json() == {"state": "running"}
        await settle()
    assert env.orch.containers["vibe-run-o1"]["running"] is True
    assert (await env.client.get("/edge/auth/app", headers=fwd(host))).status_code in (200, 302)
    assert (await env.client.get("/api/projects/o1", headers=owner)).json()["appStopped"] is False

    rows = (await db.execute(select(AuditLog).where(AuditLog.action == "project.app_state").order_by(AuditLog.id))).scalars().all()
    assert [(a.details["requested"], a.details["result"], a.details["changed"]) for a in rows] == [
        ("stopped", "stopped", True), ("stopped", "stopped", False), ("running", "running", True), ("running", "running", False)]
    assert rows[0].actor_kind == "admin" and rows[0].actor_sub == "admin-sub"
    assert rows[0].details["role"] == "org-admin" and rows[0].details["org"] == "org-pairwise"
    assert [e for e in env.events("project.updated") if "appStopped" in e] == [{"appStopped": True}, {"appStopped": False}]


async def test_state_bad_requests(env):
    await published(env, "o1")
    for body in ({"state": "paused"}, {}, ["stopped"]):
        r = await env.client.post("/admin/v1/projects/o1/state", json=body, headers=sys_admin())
        assert r.status_code == 400 and r.json()["error"] == "bad_request"
    r = await env.client.post("/admin/v1/projects/nope/state", json={"state": "stopped"}, headers=sys_admin())
    assert r.status_code == 404


async def test_starting_a_never_published_app_answers_stopped(env):
    owner = await env.user("s-t")
    await env.project("o3", "s-t", owner)
    r = await env.client.post("/admin/v1/projects/o3/state", json={"state": "running"}, headers=sys_admin())
    assert r.status_code == 200 and r.json() == {"state": "stopped"}


async def test_concurrent_and_slow_changes_are_busy(env, monkeypatch):
    from sloptown import ops

    await published(env, "o1")
    await env.client.post("/admin/v1/projects/o1/state", json={"state": "stopped"}, headers=sys_admin())
    await settle()
    gate = asyncio.Event()
    original = env.orch.ensure_running

    async def slow(container):
        await gate.wait()
        await original(container)

    monkeypatch.setattr(env.orch, "ensure_running", slow)
    monkeypatch.setattr(ops, "STATE_TIMEOUT", 0.2)
    r = await env.client.post("/admin/v1/projects/o1/state", json={"state": "running"}, headers=sys_admin())
    assert r.status_code == 409 and r.json()["error"] == "busy"
    r = await env.client.post("/admin/v1/projects/o1/state", json={"state": "stopped"}, headers=sys_admin())
    assert r.status_code == 409 and r.json()["error"] == "busy"
    assert (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()["state"] == "stopped"
    gate.set()
    await settle()
    assert (await env.client.get("/admin/v1/projects/o1/ops", headers=sys_admin())).json()["state"] == "running"


async def test_publish_racing_a_stop_stays_stopped(env, db, monkeypatch):
    from sloptown.db import sessionmaker
    from sloptown.models import Project

    p, owner = await published(env, "o1")
    original = env.orch.publish

    async def stop_meanwhile(*a, **kw):
        out = await original(*a, **kw)
        async with sessionmaker()() as other:
            (await other.get(Project, "o1")).app_stopped_at = datetime.now(UTC)
            await other.commit()
        return out

    monkeypatch.setattr(env.orch, "publish", stop_meanwhile)
    env.mock.post(f"{dev_base('o1', 4097)}/export").respond(200, content=b"T", headers={"x-vibe-sha": "c" * 40})
    r = await env.client.post("/api/projects/o1/publish", json={"sha": "c" * 7}, headers=owner)
    assert r.status_code == 200
    assert env.orch.containers["vibe-run-o1"]["running"] is False
    proj = (await env.client.get("/api/projects/o1", headers=owner)).json()
    assert proj["publishedSha"] == "c" * 40 and proj["appStopped"] is True


async def test_reconcile_stops_a_stopped_app_that_came_back_and_rolls_skip_it(env):
    from sloptown import ops
    from sloptown.config import get_settings

    await published(env, "o1")
    await env.client.post("/admin/v1/projects/o1/state", json={"state": "stopped"}, headers=sys_admin())
    await settle()
    env.orch.containers["vibe-run-o1"]["running"] = True  # a reboot started it
    assert await ops.reconcile_stopped() == 1
    assert env.orch.containers["vibe-run-o1"]["running"] is False
    env.orch.runtime_image = "sha256:fake-runtime-2"
    r = await env.client.post("/internal/images/rolled", json={}, headers={"X-Sloptown-Internal": get_settings().internal_secret})
    assert r.json()["runtimesRolled"] == 0 and env.orch.containers["vibe-run-o1"]["running"] is False


# --- connections --------------------------------------------------------------------------


async def test_inbound_peers_are_noted_at_the_edge(env):
    from sloptown import peerlog

    peerlog.reset()
    p, _ = await published(env, "o1")
    host = f"{p['slug']}.{APPS}"
    for ip in ("203.0.113.7", "203.0.113.7", "::ffff:198.51.100.2"):
        await env.client.get("/edge/auth/app", headers=fwd(host, ip))
    await peerlog.flush()
    r = (await env.client.get("/admin/v1/projects/o1/connections?direction=inbound", headers=sys_admin())).json()
    assert r["total"] == 2
    assert {(i["ip"], i["count"], i["host"]) for i in r["items"]} == {("203.0.113.7", 2, None), ("198.51.100.2", 1, None)}
    out = (await env.client.get("/admin/v1/projects/o1/connections?direction=outbound", headers=sys_admin())).json()
    assert out == {"total": 0, "items": []}


async def test_connections_window_limit_and_order(env, db):
    from sloptown import peerlog
    from sloptown.models import AppPeer

    await published(env, "o1")
    now = datetime.now(UTC)
    for i in range(5):
        seen = now - timedelta(hours=i)
        db.add(AppPeer(project_id="o1", direction="outbound", day=seen.date(), ip=f"140.82.112.{i}", host="api.github.com", count=i + 1, last_seen=seen))
    old = now - timedelta(days=31)
    db.add(AppPeer(project_id="o1", direction="outbound", day=old.date(), ip="10.9.9.9", host="", count=3, last_seen=old))
    week = now - timedelta(days=8)
    db.add(AppPeer(project_id="o1", direction="outbound", day=week.date(), ip="140.82.112.0", host="", count=10, last_seen=week))
    await db.commit()

    url = "/admin/v1/projects/o1/connections?direction=outbound"
    r = (await env.client.get(f"{url}&limit=2", headers=sys_admin())).json()
    assert r["total"] == 5 and [i["ip"] for i in r["items"]] == ["140.82.112.0", "140.82.112.1"]
    assert r["items"][0]["count"] == 11 and r["items"][0]["host"] == "api.github.com"
    assert r["items"][0]["last_seen"].endswith("Z")
    r = (await env.client.get(f"{url}&days=7", headers=sys_admin())).json()
    assert r["total"] == 5 and r["items"][0]["count"] == 1
    capped = (await env.client.get(f"{url}&days=90&limit=1000", headers=sys_admin())).json()
    assert capped["total"] == 5 and len(capped["items"]) == 5  # 30 days at most: the 31-day-old row is out
    for q in ("direction=sideways", "direction=inbound&days=0", "direction=inbound&limit=abc", ""):
        bad = await env.client.get(f"/admin/v1/projects/o1/connections?{q}", headers=sys_admin())
        assert bad.status_code == 400 and bad.json()["error"] == "bad_request", q

    # Retention: whole days older than 30 are deleted.
    assert await peerlog.prune() == 1
    left = (await db.execute(select(AppPeer.ip).where(AppPeer.ip == "10.9.9.9"))).all()
    assert left == []


async def test_peerlog_buffers_and_upserts(env, db):
    from sloptown import peerlog
    from sloptown.models import AppPeer

    peerlog.reset()
    t = datetime(2026, 12, 3, 10, 41, tzinfo=UTC)
    peerlog.note("o1", "outbound", "140.82.112.3", "API.github.com", now=t)
    peerlog.note("o1", "outbound", "140.82.112.3", "api.github.com", now=t + timedelta(minutes=1))
    peerlog.note("o1", "inbound", "testclient")  # not an address: ignored
    assert peerlog.pending() == 1
    await peerlog.flush()
    peerlog.note("o1", "outbound", "140.82.112.3", "api.github.com", now=t - timedelta(minutes=5))
    await peerlog.flush()
    row = (await db.execute(select(AppPeer))).scalar_one()
    assert (row.count, row.host, row.last_seen) == (3, "api.github.com", t + timedelta(minutes=1))
