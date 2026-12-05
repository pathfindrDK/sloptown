"""Clone API for Miira's "Lav en kopi" (docs/miira-integration.md §9, sloptown/clones.py).

The source's and the copy's agentd are mocked with respx; FakeOrchestrator stands in for
Podman (a claimed slot is `vibe-dev-<target>`, reached at `fake-vibe-dev-<target>`).
"""

import io
import json
import tarfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select

from .a_support import bdb, db, dev_base, env, pytestmark, sign  # noqa: F401

OWNER = "sub-mette"
COPIER = "sub-jonas"
SRC = "src-quiz"
DST = "dst-kopi"
SHA = "c" * 40


def clone_token(source: str = SRC, target: str = DST, name: str = "Kopi af Quiz", sub: str = COPIER,
                ttl: int = 60, **over: Any) -> str:
    now = int(time.time())
    claims = {"sub": sub, "org_id": "org-skole", "source_file_id": source, "target_file_id": target,
              "name": name, "iat": now, "exp": now + ttl, **over}
    return sign({k: v for k, v in claims.items() if v is not None}, over.pop("aud", "sloptown-clone"))


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def source_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = b"export const MARK = 'genkendelig-kode'\n"
        info = tarfile.TarInfo("web/src/App.tsx")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


SCHEMA = [{"name": "app.sqlite", "userVersion": 2, "applicationId": 0,
           "schema": [{"type": "table", "name": "answers", "table": "answers", "sql": "CREATE TABLE answers (id INTEGER)"}]}]


class Agents:
    """respx routes for the source's and the copy's agentd; records what each got."""

    def __init__(self, env, source: str = SRC, target: str = DST) -> None:
        self.env, self.source, self.target = env, source, target
        self.copy_sha = "e" * 40
        self.files_calls: list[httpx.Request] = []
        self.files_body = b""
        src, dst = dev_base(source, 4097), dev_base(target, 4097)
        m = env.mock
        self.info = m.get(f"{src}/clone/source").respond(
            json={"sha": SHA, "kind": "webapp", "platformTitles": ["Quiz"], "databases": SCHEMA})
        self.export = m.post(f"{src}/export").respond(content=source_tar(), headers={"X-Vibe-Sha": SHA})
        self.databases = m.post(f"{dst}/clone/databases").respond(json={"databases": [{"name": "app.sqlite", "objects": 1}]})
        self.files = m.post(url__startswith=f"{dst}/clone/files").mock(side_effect=self._files)
        self.reset = m.post(f"{dst}/reset-scratch").respond(json={"kind": "scratch", "sha": "f" * 40})
        self.health = m.get(f"{dst}/health").mock(side_effect=lambda r: httpx.Response(200, json={"ok": True, "head": self.copy_sha}))

    async def _files(self, request: httpx.Request) -> httpx.Response:
        self.files_body = await request.aread()
        self.files_calls.append(request)
        return httpx.Response(200, json={"sha": self.copy_sha, "message": "Kopi af Quiz", "files": ["web/src/App.tsx"]})


async def setup_source(env, kind: str = "webapp") -> dict[str, str]:
    h = await env.user(OWNER)
    await env.project(SRC, OWNER, h, title="Quiz")
    if kind == "scratch":
        from sloptown.models import Project

        p = await env.db.get(Project, SRC)
        p.kind, p.style, p.palette = "scratch", None, None
        await env.db.commit()
    return h


async def start(env, token: str | None = None, source: str = SRC, body: dict | None = None) -> httpx.Response:
    body = body if body is not None else {"targetFileId": DST, "name": "Kopi af Quiz"}
    return await env.client.post(f"/miira/v1/projects/{source}/clone", json=body, headers=bearer(token or clone_token(source=source)))


async def status(env, target: str = DST, source: str = SRC) -> httpx.Response:
    return await env.client.get(f"/miira/v1/projects/{target}/clone", headers=bearer(clone_token(source=source, target=target)))


async def finish(target: str = DST) -> None:
    from sloptown import clones

    await clones.wait(target)


async def test_clone_copies_code_structure_and_nothing_else(env):
    from sloptown.models import AuditLog, CloneJob, Project, Thread, User

    await setup_source(env)
    from sloptown.models import Project as P

    src = await env.db.get(P, SRC)
    src.published_sha, src.app_access, src.public, src.description = "a" * 40, "miira", False, "En quiz om vikinger"
    await env.db.commit()
    src_design, src_slug, src_seed = (src.style, src.palette), src.slug, src.token_seed
    agents = Agents(env)
    containers_before = set(env.orch.containers)

    r = await start(env)
    assert r.status_code == 202, r.text
    assert r.json() == {"targetFileId": DST, "status": "pending"}
    await finish()
    r = await status(env)
    assert r.status_code == 200 and r.json() == {"targetFileId": DST, "status": "ready"}, r.text

    env.db.expire_all()
    p = await env.db.get(Project, DST)
    assert p.status == "ready" and p.owner_sub == COPIER and p.title == "Kopi af Quiz" and p.title_state == "set"
    assert p.kind == "webapp" and (p.style, p.palette) == src_design
    assert p.published_sha is None and p.app_access == "members" and not p.public, "never published, default access"
    assert p.slug != src_slug and p.token_seed and p.token_seed != src_seed, "own host name and tokens"
    assert p.description == "En quiz om vikinger"
    assert (await env.db.execute(select(func.count()).select_from(Thread).where(Thread.project_id == DST))).scalar() == 0
    assert (await env.db.get(User, COPIER)).role == "laerer", "a placeholder until the first login"

    # The copy got the source's database structure and its tree at the one commit.
    assert json.loads(agents.databases.calls.last.request.content) == {"databases": SCHEMA}
    assert agents.files_body == source_tar()
    q = dict(agents.files_calls[0].url.params.multi_items())
    assert q["sourceSha"] == SHA and q["message"] == "Kopi af Quiz" and q["pageTitle"] == "Kopi af Quiz"
    assert agents.files_calls[0].url.params.get_list("title") == ["Quiz"]
    assert json.loads(agents.export.calls.last.request.content) == {"sha": SHA, "check": False}
    # The source was only read: no other call reached its agentd.
    src_calls = [c.request for c in env.mock.calls if c.request.url.host == f"fake-vibe-dev-{SRC}"
                 and c.request.url.path not in ("/design", "/title")]
    assert {(c.method, c.url.path) for c in src_calls} == {("GET", "/clone/source"), ("POST", "/export")}
    assert f"vibe-dev-{DST}" in env.orch.containers and len(env.orch.containers) == len(containers_before) + 1

    # The person copying opens it in the studio like any Vibe they own.
    h = await env.user(COPIER, name="Jonas")
    r = await env.client.get(f"/api/projects/{DST}", headers=h)
    assert r.status_code == 200 and r.json()["myRole"] == "owner" and r.json()["appUrl"] is None
    assert DST in {x["id"] for x in (await env.client.get("/api/projects", headers=h)).json()}

    job = await env.db.get(CloneJob, DST)
    assert job.source_sha == SHA and job.attempts == 1
    actions = (await env.db.execute(select(AuditLog.action).where(AuditLog.project_id == DST))).scalars().all()
    assert {"project.clone.start", "project.clone"} <= set(actions)
    logged = json.dumps([a.details for a in (await env.db.execute(select(AuditLog))).scalars()])
    assert "genkendelig" not in logged


async def test_scratch_copy_is_a_scratch_project(env):
    from sloptown.models import Project

    await setup_source(env, kind="scratch")
    agents = Agents(env)
    assert (await start(env)).status_code == 202
    await finish()
    assert (await status(env)).json()["status"] == "ready"
    assert agents.reset.called
    assert not any(c.request.url.path == "/design" and c.request.url.host == f"fake-vibe-dev-{DST}" for c in env.mock.calls)
    env.db.expire_all()
    assert (await env.db.get(Project, DST)).kind == "scratch"


async def test_same_target_twice_is_one_project_and_conflicts_are_409(env):
    from sloptown.models import CloneJob, Project

    h = await setup_source(env)
    Agents(env)
    assert (await start(env)).status_code == 202
    await finish()
    again = await start(env)
    assert again.status_code == 202 and again.json()["status"] == "ready"
    await finish()
    assert (await env.db.execute(select(func.count()).select_from(Project).where(Project.id == DST))).scalar() == 1
    assert env.orch.removed == []

    # The same target with another source, and an ordinary Vibe as target.
    await env.project("andet", OWNER, h, title="Andet")
    r = await start(env, clone_token(source="andet"), source="andet")
    assert r.status_code == 409 and r.json()["error"] == "target_in_use"
    r = await start(env, clone_token(source="andet", target=SRC), source="andet", body={"targetFileId": SRC, "name": "Kopi af Quiz"})
    assert r.status_code == 409 and r.json()["error"] == "target_exists"
    assert await env.db.get(CloneJob, SRC) is None

    r = await start(env, clone_token(source="findes-ikke", target="ny"), source="findes-ikke",
                    body={"targetFileId": "ny", "name": "Kopi af Quiz"})
    assert r.status_code == 404 and r.json()["error"] == "source_not_found"
    assert (await status(env, target="ny", source="findes-ikke")).status_code == 404


async def test_bad_tokens_are_401(env):
    from sloptown.models import CloneJob

    await setup_source(env)
    Agents(env)
    cases = {
        "audience": clone_token(aud="sloptown-admin"),
        "expired": clone_token(iat=int(time.time()) - 200, exp=int(time.time()) - 100),
        "lifetime": clone_token(ttl=600),
        "no name": clone_token(name=None),
        "other target": clone_token(target="noget-andet"),
        "other source": clone_token(source="noget-andet"),
        "other name": clone_token(name="Et andet navn"),
    }
    for why, token in cases.items():
        r = await start(env, token)
        assert r.status_code == 401, (why, r.text)
    r = await env.client.post(f"/miira/v1/projects/{SRC}/clone", json={"targetFileId": DST, "name": "Kopi af Quiz"})
    assert r.status_code == 401
    jti = str(uuid.uuid4())
    assert (await start(env, clone_token(jti=jti))).status_code == 202
    replay = await start(env, clone_token(jti=jti))
    assert replay.status_code == 401 and replay.json()["error"] == "replayed"
    await finish()
    assert (await env.db.execute(select(func.count()).select_from(CloneJob))).scalar() == 1
    r = await env.client.get(f"/miira/v1/projects/{DST}/clone", headers=bearer(clone_token(target="x")))
    assert r.status_code == 401


async def test_failure_midway_leaves_no_project(env):
    from sloptown.models import AuditLog, Project

    await setup_source(env)
    agents = Agents(env)
    agents.files.mock(side_effect=lambda r: httpx.Response(500, text="disk full"))
    assert (await start(env)).status_code == 202
    await finish()
    r = await status(env)
    assert r.json() == {"targetFileId": DST, "status": "failed", "error": "storage_failed"}
    env.db.expire_all()
    assert await env.db.get(Project, DST) is None
    assert f"vibe-dev-{DST}" not in env.orch.containers and env.orch.removed == [DST]
    assert "project.clone.failed" in (await env.db.execute(select(AuditLog.action))).scalars().all()
    assert (await env.db.get(Project, SRC)).status == "ready", "the source is untouched"
    # Polling again keeps answering failed; a new POST of the same target too (no new job).
    assert (await start(env)).json()["status"] == "failed"


async def test_too_large_and_unreadable_source(env, monkeypatch):
    from sloptown import clones
    from sloptown.models import Project

    await setup_source(env)
    agents = Agents(env)
    monkeypatch.setattr(clones, "max_bytes", lambda: 100)
    assert (await start(env)).status_code == 202
    await finish()
    assert (await status(env)).json() == {"targetFileId": DST, "status": "failed", "error": "too_large"}
    assert await env.db.get(Project, DST) is None

    agents.info.mock(side_effect=lambda r: httpx.Response(500))
    r = await start(env, clone_token(target="dst-2"), body={"targetFileId": "dst-2", "name": "Kopi af Quiz"})
    assert r.status_code == 202
    await finish("dst-2")
    assert (await status(env, target="dst-2")).json()["error"] == "internal"


async def test_source_on_an_old_image_gets_a_new_editor_first(env):
    from sloptown.models import Project

    await setup_source(env)
    agents = Agents(env)
    src = await env.db.get(Project, SRC)
    src.image_tag = "old-image"
    await env.db.commit()
    answers = iter([httpx.Response(404), httpx.Response(200, json={"sha": SHA, "kind": "webapp", "platformTitles": [], "databases": []})])
    agents.info.mock(side_effect=lambda r: next(answers))
    env.mock.get(f"{dev_base(SRC, 4097)}/health").respond(json={"ok": True, "head": SHA})
    assert (await start(env)).status_code == 202
    await finish()
    assert (await status(env)).json()["status"] == "ready"
    env.db.expire_all()
    assert (await env.db.get(Project, SRC)).image_tag != "old-image"


async def test_delete_only_copies_and_is_idempotent(env):
    from sloptown.models import CloneJob, Project

    await setup_source(env)
    Agents(env)
    assert (await start(env)).status_code == 202
    await finish()

    def delete(target: str, source: str = SRC):
        return env.client.delete(f"/miira/v1/projects/{target}", headers=bearer(clone_token(source=source, target=target)))

    r = await delete(SRC, source="x")
    assert r.status_code == 403 and r.json()["error"] == "not_a_clone"
    assert (await delete(DST)).status_code == 204
    env.db.expire_all()
    assert await env.db.get(Project, DST) is None and await env.db.get(CloneJob, DST) is None
    assert f"vibe-dev-{DST}" not in env.orch.containers
    assert (await delete(DST)).status_code == 204, "already gone"
    assert (await delete("aldrig-set")).status_code == 204
    assert await env.db.get(Project, SRC) is not None


async def test_delete_cancels_a_running_copy(env):
    import asyncio

    from sloptown.models import Project

    await setup_source(env)
    agents = Agents(env)
    gate, reached = asyncio.Event(), asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        reached.set()  # respx marks a route called only once it has answered
        await gate.wait()
        return httpx.Response(200, json={"databases": []})

    agents.databases.mock(side_effect=slow)
    assert (await start(env)).status_code == 202
    await asyncio.wait_for(reached.wait(), 5)
    r = await env.client.delete(f"/miira/v1/projects/{DST}", headers=bearer(clone_token()))
    assert r.status_code == 204
    env.db.expire_all()
    assert await env.db.get(Project, DST) is None and f"vibe-dev-{DST}" not in env.orch.containers
    assert (await status(env)).status_code == 404


async def test_a_copy_in_the_making_is_invisible(env):
    import asyncio

    await setup_source(env)
    agents = Agents(env)
    gate, reached = asyncio.Event(), asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        reached.set()  # respx marks a route called only once it has answered
        await gate.wait()
        return httpx.Response(200, json={"databases": []})

    agents.databases.mock(side_effect=slow)
    assert (await start(env)).status_code == 202
    await asyncio.wait_for(reached.wait(), 5)
    h = await env.user(COPIER, file_id=DST, file_role="owner")
    assert (await env.client.get(f"/api/projects/{DST}", headers=h)).status_code == 404
    assert DST not in {x["id"] for x in (await env.client.get("/api/projects", headers=h)).json()}
    assert (await status(env)).json()["status"] == "pending"
    gate.set()
    await finish()
    assert (await env.client.get(f"/api/projects/{DST}", headers=h)).status_code == 200


async def test_restart_resumes_or_gives_up(env):
    from sloptown import clones
    from sloptown.models import CloneJob, Project, User

    await setup_source(env)
    Agents(env)
    env.db.add(User(sub=COPIER, role="laerer"))
    await env.db.commit()
    # A copy a restart interrupted after it claimed its container.
    env.db.add(CloneJob(target_id=DST, source_id=SRC, sub=COPIER, org_id="o", name="Kopi af Quiz", attempts=1))
    env.db.add(Project(id=DST, title="Kopi af Quiz", slug="kopi-af-quiz-123456", owner_sub=COPIER, status="cloning",
                       container_name=f"vibe-dev-{DST}", volume_name="v", network_name="n"))
    env.orch.containers[f"vibe-dev-{DST}"] = {"running": True, "network": "n"}
    # And one that already failed twice before.
    env.db.add(CloneJob(target_id="dst-3", source_id=SRC, sub=COPIER, org_id="o", name="x", attempts=3))
    await env.db.commit()

    await clones.recover()
    await finish()
    await finish("dst-3")
    env.db.expire_all()
    job = await env.db.get(CloneJob, DST)
    assert job.status == "ready" and job.attempts == 2
    assert DST in env.orch.removed, "the interrupted attempt's container went first"
    assert (await env.db.get(Project, DST)).status == "ready"
    stuck = await env.db.get(CloneJob, "dst-3")
    assert (stuck.status, stuck.error) == ("failed", "internal")


async def test_cleanup_removes_copies_miira_never_kept(env):
    from sloptown import clones
    from sloptown.models import AuditLog, CloneJob, Project

    await setup_source(env)
    Agents(env)
    for target in ("glemt", "kendt", "ny"):
        Agents(env, target=target)
        r = await start(env, clone_token(target=target), body={"targetFileId": target, "name": "Kopi af Quiz"})
        assert r.status_code == 202
        await finish(target)
    env.miira.share("kendt", COPIER, "owner")  # Miira made this file
    old = datetime.now(UTC) - timedelta(hours=25)
    for target in ("glemt", "kendt"):
        (await env.db.get(CloneJob, target)).created_at = old
    env.db.add(CloneJob(target_id="fejlet", source_id=SRC, sub=COPIER, name="x", status="failed", error="internal", created_at=old))
    await env.db.commit()

    assert await clones.cleanup_once() == 1
    env.db.expire_all()
    assert await env.db.get(Project, "glemt") is None and await env.db.get(CloneJob, "glemt") is None
    assert (await env.db.get(CloneJob, "kendt")).confirmed_at is not None
    assert await env.db.get(Project, "kendt") is not None and await env.db.get(Project, "ny") is not None
    assert await env.db.get(CloneJob, "fejlet") is None
    assert "project.clone.expired" in (await env.db.execute(select(AuditLog.action))).scalars().all()
    # A confirmed copy is an ordinary Vibe from then on, even if Miira loses it later.
    env.miira.members.pop("kendt")
    assert await clones.cleanup_once() == 0
    assert await env.db.get(Project, "kendt") is not None
