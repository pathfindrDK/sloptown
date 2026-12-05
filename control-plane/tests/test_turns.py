"""Threads and turns: OpenCode event mapping, one turn per project + a persistent queue, commit, stop, budget block."""

import asyncio
import json
from datetime import UTC, datetime

import httpx

from .a_support import bdb, db, dev_base, env, pytestmark  # noqa: F401

SID = "ses_1"


def ev(type_, **props):
    return f"data: {json.dumps({'type': type_, 'properties': props})}\n\n".encode()


class FakeOpenCode:
    """Mocks opencode serve + agentd for one project. Each prompt's event stream waits on a gate."""

    def __init__(self, env, pid):
        self.gates: list[asyncio.Event] = []
        self.prompts: list[dict] = []
        self.aborted = asyncio.Event()
        self.extra: list[bytes] = []  # events a test adds after the running tool, before the gate
        oc, ad = dev_base(pid, 4096), dev_base(pid, 4097)
        env.mock.post(f"{oc}/session").respond(json={"id": SID, "title": "x"})
        env.mock.patch(f"{oc}/session/{SID}").respond(json={"id": SID})
        env.mock.get(f"{oc}/event").mock(side_effect=self._events)
        env.mock.post(f"{oc}/session/{SID}/prompt_async").mock(side_effect=self._prompt)
        env.mock.post(f"{oc}/session/{SID}/abort").mock(side_effect=self._abort)
        self.permission = env.mock.post(url__regex=rf"{oc}/permission/[^/]+/reply").respond(204)
        self.commit = env.mock.post(f"{ad}/commit").respond(json={"sha": "c0ffee1", "files": ["web/src/App.tsx"]})
        env.mock.get(f"{oc}/session/{SID}/message").respond(json=[
            {"info": {"id": "m1", "sessionID": SID, "role": "user", "time": {"created": 1_700_000_000_000}},
             "parts": [{"id": "p1", "type": "text", "text": "Lav en quiz", "metadata": {"vibeAuthor": "Mette"}}]},
            {"info": {"id": "m2", "sessionID": SID, "role": "assistant", "time": {"created": 1_700_000_001_000}},
             "parts": [{"id": "p0", "type": "step-start"},
                       {"id": "p2", "type": "tool", "tool": "write", "callID": "c",
                        "state": {"status": "completed", "input": {"filePath": "a"}, "output": "ok", "title": "web/src/App.tsx", "metadata": {}}},
                       {"id": "p3", "type": "text", "text": "Færdig"}]},
        ])

    def _prompt(self, request):
        self.prompts.append(json.loads(request.content))
        return httpx.Response(204)

    def _abort(self, request):
        self.aborted.set()
        return httpx.Response(200, json=True)

    def _events(self, request):
        gate = asyncio.Event()
        self.gates.append(gate)
        aborted = self.aborted

        async def stream():
            yield ev("server.connected")
            yield ev("message.updated", info={"id": "other", "sessionID": "ses_other", "role": "assistant"})
            yield ev("message.updated", info={"id": "a1", "sessionID": SID, "role": "assistant", "time": {"created": 1}})
            yield ev("message.part.updated", part={"id": "t1", "messageID": "a1", "sessionID": SID, "type": "text", "text": "Jeg"})
            yield ev("message.part.updated", part={"id": "s1", "messageID": "a1", "sessionID": SID, "type": "step-start"})
            yield ev("message.part.updated", part={"id": "k1", "messageID": "a1", "sessionID": SID, "type": "tool", "tool": "edit", "callID": "c1",
                                                   "state": {"status": "running", "input": {}, "title": "App.tsx", "time": {"start": 1}}})
            for e in self.extra:
                yield e
            done, _ = await asyncio.wait([asyncio.ensure_future(gate.wait()), asyncio.ensure_future(aborted.wait())],
                                         return_when=asyncio.FIRST_COMPLETED)
            if aborted.is_set():
                yield ev("session.error", sessionID=SID, error={"name": "MessageAbortedError", "data": {}})
            yield ev("message.part.updated", part={"id": "t1", "messageID": "a1", "sessionID": SID, "type": "text", "text": "Jeg er færdig"})
            yield ev("session.idle", sessionID=SID)

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream())


async def until(pred, timeout=3.0):
    end = asyncio.get_event_loop().time() + timeout
    while not pred():
        assert asyncio.get_event_loop().time() < end, "timed out"
        await asyncio.sleep(0.01)


async def setup(env, pid="t1"):
    owner = await env.user("s-t")
    await env.project(pid, "s-t", owner)
    oc = FakeOpenCode(env, pid)
    thread = (await env.client.post(f"/api/projects/{pid}/threads", json={"title": "Quiz"}, headers=owner)).json()
    return owner, oc, thread


async def test_turn_queue_commit_and_events(env, monkeypatch):
    from sloptown import threads as threads_mod
    from sloptown.models import Project, Turn
    from sloptown.threads import turns
    from sqlalchemy import select

    owner, oc, thread = await setup(env)
    tid = thread["id"]
    r = await env.client.post(f"/api/threads/{tid}/messages", json={"text": "Lav en quiz"}, headers=owner)
    assert r.status_code == 202 and r.json()["queued"] is False
    await until(lambda: len(oc.gates) == 1 and env.events("message.part"))

    proj = await env.db.get(Project, "t1")
    await env.db.refresh(proj)
    assert proj.active_turn_sub == "s-t"
    assert oc.prompts[0]["parts"][0]["metadata"]["vibeAuthor"] == "Mette"

    r = await env.client.post(f"/api/threads/{tid}/messages", json={"text": "Gør den blå"}, headers=owner)
    assert r.json()["queued"] is True
    threads = (await env.client.get("/api/projects/t1/threads", headers=owner)).json()
    assert threads[0]["status"] == "running"
    monkeypatch.setattr(threads_mod, "MAX_QUEUED", 1)
    r = await env.client.post(f"/api/threads/{tid}/messages", json={"text": "En til"}, headers=owner)
    assert r.status_code == 409 and r.json()["error"] == "queue_full"

    oc.gates[0].set()
    await until(lambda: len(oc.gates) == 2)
    oc.gates[1].set()
    await turns.wait_idle("t1")

    parts = env.events("message.part")
    assert {"type": "tool", "tool": "edit", "title": "App.tsx", "status": "running", "input": {}} in [p["part"] for p in parts]
    texts = [p for p in parts if p["part"]["type"] == "text"]
    assert all(p["index"] == 0 for p in texts) and texts[-1]["part"]["text"] == "Jeg er færdig"
    assert not any(m["id"] == "other" for m in env.events("message.created"))
    finished = env.events("turn.finished")
    assert [f["status"] for f in finished] == ["done", "done"] and finished[0]["commitSha"] == "c0ffee1"
    assert env.events("files.changed")[0]["paths"] == ["web/src/App.tsx"]
    body = json.loads(oc.commit.calls[0].request.content)
    assert body["trailers"] == {"Vibe-Thread": tid, "Vibe-Author": "Mette"} and body["message"] == "Lav en quiz"

    await env.db.refresh(proj)
    assert proj.active_turn_sub is None
    statuses = (await env.db.execute(select(Turn.status).order_by(Turn.created_at))).scalars().all()
    assert statuses == ["done", "done"]


async def test_streamed_text_reasoning_and_retry_are_relayed(env, monkeypatch):
    """OpenCode sends a part's words as deltas and its retries as session.status; the
    studio gets the growing text and what the agent is doing (turn.activity)."""
    from sloptown import threads as threads_mod
    from sloptown.threads import turns

    monkeypatch.setattr(threads_mod, "STREAM_INTERVAL", 0)
    owner, oc, thread = await setup(env)
    part = lambda **p: ev("message.part.updated", part={"messageID": "a1", "sessionID": SID, **p})  # noqa: E731
    delta = lambda pid, d, field="text": ev("message.part.delta", sessionID=SID, messageID="a1",  # noqa: E731
                                           partID=pid, field=field, delta=d)
    oc.extra = [
        part(id="k1", type="tool", tool="edit", callID="c1",
             state={"status": "completed", "input": {}, "output": "ok", "title": "App.tsx", "time": {"start": 1, "end": 2}}),
        part(id="s2", type="step-start"),
        ev("session.status", sessionID=SID, status={"type": "retry", "attempt": 2, "message": "Rate limited", "next": 1_700_000_000_000}),
        ev("session.status", sessionID=SID, status={"type": "retry", "attempt": 2, "message": "Rate limited", "next": 1_700_000_000_000}),
        ev("session.status", sessionID=SID, status={"type": "busy"}),
        part(id="r1", type="reasoning", text="", time={"start": 3}),
        delta("r1", "Jeg skal "),
        delta("r1", "gemme lokalt"),
        part(id="r1", type="reasoning", text="Jeg skal gemme lokalt", time={"start": 3, "end": 4}),
        part(id="t2", type="text", text="", time={"start": 5}),
        delta("t2", "Nu "),
        delta("t2", "gemmer"),
        delta("t2", "x", field="other"),
        delta("unknown", "ignored"),
        part(id="t2", type="text", text="Nu gemmer den i browseren", time={"start": 5, "end": 6}),
        ev("permission.asked", id="per_1", sessionID=SID, permission="external_directory", patterns=["/tmp/vibe-logs/*"]),
        ev("permission.asked", id="per_other", sessionID="ses_other", permission="bash", patterns=["x"]),
    ]
    await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "Gem lokalt"}, headers=owner)
    await until(lambda: len(oc.gates) == 1 and any(p["part"].get("text") == "Nu gemmer den i browseren" for p in env.events("message.part")))
    await until(lambda: oc.permission.call_count == 1)
    oc.gates[0].set()
    await turns.wait_idle("t1")
    # An ask nobody can answer would hold the turn until it times out: the control plane allows it once.
    req = oc.permission.calls[0].request
    assert req.url.path.endswith("/permission/per_1/reply") and json.loads(req.content) == {"reply": "once"}
    assert oc.permission.call_count == 1  # another session's ask is not ours to answer

    parts = env.events("message.part")
    # a1's parts: t1 (0), the edit tool (1), r1 (2, on its first words), t2 (3)
    t2 = [p for p in parts if p["part"]["type"] == "text" and p["index"] == 3]
    assert [p["part"]["text"] for p in t2] == ["", "Nu ", "Nu gemmer", "Nu gemmer den i browseren"]
    reasoning = [p for p in parts if p["part"]["type"] == "reasoning"]
    # The empty start isn't shown; the part gets its index on its first words.
    assert [(p["index"], p["part"]["text"], p["part"]["status"]) for p in reasoning] == [
        (2, "Jeg skal ", "running"), (2, "Jeg skal gemme lokalt", "running"), (2, "Jeg skal gemme lokalt", "done")]
    states = [(a["state"], a.get("attempt")) for a in env.events("turn.activity")]
    assert states[:6] == [("thinking", None), ("tool", None), ("thinking", None), ("retrying", 2), ("thinking", None), ("writing", None)]
    retry = next(a for a in env.events("turn.activity") if a["state"] == "retrying")
    assert retry["message"] == "Rate limited" and retry["retryAt"].startswith("2023-11-14")
    assert all(a["threadId"] == thread["id"] and a["turnId"] for a in env.events("turn.activity"))


async def test_stop_running_turn(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "Lav noget"}, headers=owner)
    await until(lambda: len(oc.gates) == 1)
    r = await env.client.post(f"/api/threads/{thread['id']}/stop", headers=owner)
    assert r.json() == {"stopped": True}
    await turns.wait_idle("t1")
    assert env.events("turn.finished")[-1]["status"] == "stopped"


async def test_budget_blocked(env, monkeypatch):
    from sloptown import budgets

    owner, oc, thread = await setup(env)
    retry = datetime(2026, 11, 2, tzinfo=UTC)

    async def blocked(db, sub, now=None):
        return False, retry

    monkeypatch.setattr(budgets, "check_build_allowed", blocked)
    r = await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "x"}, headers=owner)
    assert r.status_code == 429 and r.json()["error"] == "budget_blocked" and r.json()["retryAt"].startswith("2026-11-02")


async def test_messages_mapping_and_permissions(env):
    owner, oc, thread = await setup(env)
    msgs = (await env.client.get(f"/api/threads/{thread['id']}/messages", headers=owner)).json()
    assert msgs[0]["role"] == "user" and msgs[0]["authorName"] == "Mette"
    assert msgs[1]["parts"] == [
        {"type": "tool", "tool": "write", "title": "web/src/App.tsx", "status": "done", "input": {"filePath": "a"}, "output": "ok"},
        {"type": "text", "text": "Færdig"},
    ]
    await env.share("t1", "s-v", "viewer")
    viewer = await env.user("s-v", role="elev")
    r = await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "x"}, headers=viewer)
    assert r.status_code == 403


async def test_rename_archive_and_images(env):
    owner, oc, thread = await setup(env)
    r = await env.client.patch(f"/api/threads/{thread['id']}", json={"title": "Farver", "archived": True}, headers=owner)
    assert r.json()["title"] == "Farver" and r.json()["archived"] is True
    assert (await env.client.get("/api/projects/t1/threads", headers=owner)).json() == []
    assert len((await env.client.get("/api/projects/t1/threads?archived=1", headers=owner)).json()) == 1
    r = await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "x"}, headers=owner)
    assert r.status_code == 409
    t2 = (await env.client.post("/api/projects/t1/threads", json={}, headers=owner)).json()
    bad = {"text": "se", "images": [{"mime": "image/png", "dataUrl": "https://x/y.png"}]}
    assert (await env.client.post(f"/api/threads/{t2['id']}/messages", json=bad, headers=owner)).status_code == 400


async def test_restore_blocked_while_running(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    env.mock.post(f"{dev_base('t1', 4097)}/restore").respond(json={"sha": "d00d", "files": ["a"], "message": "Gendan"})
    await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "x"}, headers=owner)
    await until(lambda: len(oc.gates) == 1)
    r = await env.client.post("/api/projects/t1/restore", json={"sha": "abcdef1"}, headers=owner)
    assert r.status_code == 409
    oc.gates[0].set()
    await turns.wait_idle("t1")
    r = await env.client.post("/api/projects/t1/restore", json={"sha": "abcdef1"}, headers=owner)
    assert r.status_code == 200 and r.json()["sha"] == "d00d"


def prompt_texts(oc):
    return [p["parts"][0]["text"] for p in oc.prompts]


async def queue(env, owner, pid="t1"):
    return (await env.client.get(f"/api/projects/{pid}/queue", headers=owner)).json()


async def test_queue_edit_delete_and_send_now(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    tid = thread["id"]
    for text in ["Lav en quiz", "Gør den blå", "Tilføj point", "Tilføj lyd"]:
        await env.client.post(f"/api/threads/{tid}/messages", json={"text": text}, headers=owner)
    await until(lambda: len(oc.gates) == 1)
    q = await queue(env, owner)
    assert [i["text"] for i in q["items"]] == ["Gør den blå", "Tilføj point", "Tilføj lyd"] and q["paused"] is False
    blue, points, sound = (i["id"] for i in q["items"])

    r = await env.client.patch(f"/api/turns/{blue}", json={"text": "Gør den grøn"}, headers=owner)
    assert [i["text"] for i in r.json()["items"]][0] == "Gør den grøn"
    r = await env.client.delete(f"/api/turns/{points}", headers=owner)
    assert [i["id"] for i in r.json()["items"]] == [blue, sound]
    assert env.events("queue.changed")[-1]["items"][1]["id"] == sound

    # Send nu jumps the queue and interrupts its own thread's turn.
    r = await env.client.post(f"/api/turns/{sound}/send-now", headers=owner)
    assert [i["id"] for i in r.json()["items"]] == [sound, blue]
    await until(lambda: oc.aborted.is_set() and len(oc.gates) == 2)
    assert prompt_texts(oc)[1] == "Tilføj lyd"
    oc.aborted.clear()
    oc.gates[1].set()
    await until(lambda: len(oc.gates) == 3)
    oc.gates[2].set()
    await turns.wait_idle("t1")
    assert prompt_texts(oc) == ["Lav en quiz", "Tilføj lyd", "Gør den grøn"]
    assert [f["status"] for f in env.events("turn.finished")] == ["stopped", "done", "done"]

    r = await env.client.patch(f"/api/turns/{blue}", json={"text": "for sent"}, headers=owner)
    assert r.status_code == 409 and r.json()["error"] == "not_queued"


async def test_stop_pauses_the_queue_and_the_next_send_resumes_it(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    tid = thread["id"]
    await env.client.post(f"/api/threads/{tid}/messages", json={"text": "Lav en quiz"}, headers=owner)
    await until(lambda: len(oc.gates) == 1)
    await env.client.post(f"/api/threads/{tid}/messages", json={"text": "Gør den blå"}, headers=owner)
    r = await env.client.post(f"/api/threads/{tid}/stop", headers=owner)
    assert r.json() == {"stopped": True}
    await turns.wait_idle("t1")
    q = await queue(env, owner)
    assert [i["text"] for i in q["items"]] == ["Gør den blå"] and q["paused"] is True
    assert prompt_texts(oc) == ["Lav en quiz"]

    # A new message starts at once and lifts the pause; the waiting one follows it.
    oc.aborted.clear()
    await env.client.post(f"/api/threads/{tid}/messages", json={"text": "Lav den om"}, headers=owner)
    await until(lambda: len(oc.gates) == 2)
    assert (await queue(env, owner))["paused"] is False
    oc.gates[1].set()
    await until(lambda: len(oc.gates) == 3)
    oc.gates[2].set()
    await turns.wait_idle("t1")
    assert prompt_texts(oc) == ["Lav en quiz", "Lav den om", "Gør den blå"]


async def test_queue_survives_a_restart(env):
    from sloptown.models import Turn
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    env.db.add(Turn(id="left", project_id="t1", thread_id=thread["id"], author_sub="s-t", text="Lav en quiz", images=[], status="running"))
    env.db.add(Turn(id="waits", project_id="t1", thread_id=thread["id"], author_sub="s-t", text="Gør den blå", images=[], status="queued"))
    await env.db.commit()

    await turns.recover()
    await until(lambda: len(oc.gates) == 1)
    assert prompt_texts(oc) == ["Gør den blå"]
    oc.gates[0].set()
    await turns.wait_idle("t1")
    left = await env.db.get(Turn, "left")
    await env.db.refresh(left)
    assert left.status == "error"


async def test_queue_needs_an_editor(env):
    owner, oc, thread = await setup(env)
    stranger = await env.user("s-x")
    assert (await env.client.get("/api/projects/t1/queue", headers=stranger)).status_code in (403, 404)
    assert (await env.client.delete("/api/turns/nope", headers=owner)).status_code == 404


async def test_zip_attachment_is_uploaded_audited_and_described_to_the_agent(env):
    from sqlalchemy import select

    from sloptown.models import AuditLog, Turn
    from sloptown.threads import map_part, turns

    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    manifest = {"id": "abcdef012345", "name": "Professor.zip", "kind": "zip", "dir": ".uploads/abcdef012345",
                "bytes": 1234, "fileCount": 2, "files": ["index.html", "app.js"]}
    put = env.mock.post(f"{ad}/uploads").respond(json=manifest)
    env.mock.post(f"{ad}/uploads/abcdef012345/public").respond(json=manifest | {"public": None})
    env.mock.post(f"{ad}/uploads/000000000000/public").respond(404, json={"detail": "unknown upload"})

    r = await env.client.post("/api/projects/t1/uploads?name=Professor.zip", content=b"PK\x03\x04zip", headers=owner)
    assert r.status_code == 201 and r.json()["id"] == "abcdef012345"
    assert put.calls.last.request.content == b"PK\x03\x04zip" and put.calls.last.request.url.params["name"] == "Professor.zip"
    rows = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.upload"))).scalars().all()
    assert len(rows) == 1 and rows[0].details["name"] == "Professor.zip" and rows[0].project_id == "t1"

    url = f"/api/threads/{thread['id']}/messages"
    gone = {"text": "Byg en app", "uploads": ["000000000000"]}
    assert (await env.client.post(url, json=gone, headers=owner)).json()["error"] == "unknown_upload"
    assert (await env.client.post(url, json={"text": "x", "uploads": ["../../etc"]}, headers=owner)).status_code == 422

    r = await env.client.post(url, json={"text": "Byg en app ud fra min zip", "uploads": ["abcdef012345"]}, headers=owner)
    assert r.status_code == 202
    await until(lambda: len(oc.prompts) == 1)
    note = oc.prompts[0]["parts"][1]
    assert ".uploads/abcdef012345/index.html" in note["text"] and "read-only reference" in note["text"]
    assert "public library" not in note["text"]
    assert map_part(note) == {"type": "upload", "name": "Professor.zip", "fileCount": 2}
    turn = await env.db.get(Turn, r.json()["turnId"])
    await env.db.refresh(turn)
    assert turn.uploads[0]["name"] == "Professor.zip"
    oc.gates[0].set()
    await turns.wait_idle("t1")


async def test_sent_image_goes_into_the_public_library(env):
    from sqlalchemy import select

    from sloptown.models import AuditLog
    from sloptown.threads import map_part, turns

    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    manifest = {"id": "0123456789ab", "name": "Klassens billede.png", "kind": "file", "dir": ".uploads/0123456789ab",
                "bytes": 5, "fileCount": 1, "files": ["Klassens billede.png"], "public": "web/public/Klassens-billede.png"}
    pub = env.mock.post(f"{ad}/uploads/0123456789ab/public").respond(json=manifest)
    r = await env.client.post(f"/api/threads/{thread['id']}/messages",
                              json={"text": "Vis billedet på forsiden", "uploads": ["0123456789ab"]}, headers=owner)
    assert r.status_code == 202 and pub.called
    await until(lambda: len(oc.prompts) == 1)
    note = oc.prompts[0]["parts"][1]
    assert "`web/public/Klassens-billede.png`" in note["text"] and '<img src="/Klassens-billede.png">' in note["text"]
    assert map_part(note) == {"type": "upload", "name": "Klassens billede.png", "fileCount": 1,
                              "public": "web/public/Klassens-billede.png"}
    rows = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.upload.public"))).scalars().all()
    assert len(rows) == 1 and rows[0].details["path"] == "web/public/Klassens-billede.png"
    oc.gates[0].set()
    await turns.wait_idle("t1")


async def test_upload_from_an_agentd_without_the_library(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    manifest = {"id": "0123456789ab", "name": "lyd.mp3", "kind": "file", "dir": ".uploads/0123456789ab",
                "bytes": 3, "fileCount": 1, "files": ["lyd.mp3"]}
    env.mock.post(f"{ad}/uploads/0123456789ab/public").respond(404, json={"detail": "Not Found"})
    env.mock.get(f"{ad}/uploads/0123456789ab").respond(json=manifest)
    r = await env.client.post(f"/api/threads/{thread['id']}/messages",
                              json={"text": "Brug lyden", "uploads": ["0123456789ab"]}, headers=owner)
    assert r.status_code == 202
    await until(lambda: len(oc.prompts) == 1)
    assert "public library" not in oc.prompts[0]["parts"][1]["text"]
    oc.gates[0].set()
    await turns.wait_idle("t1")


async def test_upload_errors_and_access(env):
    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    env.mock.post(f"{ad}/uploads").respond(400, json={"detail": "encrypted_zip"})
    r = await env.client.post("/api/projects/t1/uploads?name=x.zip", content=b"PK", headers=owner)
    assert r.status_code == 400 and "adgangskode" in r.json()["message"]
    big = b"x" * (25 * 1024 * 1024 + 1)
    r = await env.client.post("/api/projects/t1/uploads?name=x.zip", content=big, headers=owner)
    assert r.status_code == 413 and r.json()["error"] == "upload_too_large"
    await env.share("t1", "s-v", "viewer")
    viewer = await env.user("s-v", role="elev")
    assert (await env.client.post("/api/projects/t1/uploads?name=x.zip", content=b"PK", headers=viewer)).status_code == 403


async def test_pdf_goes_to_the_agent_as_text_and_page_images(env):
    from sqlalchemy import select

    from sloptown.models import AuditLog
    from sloptown.threads import PDF_IMAGES_PER_TURN, map_part, turns

    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    pdf = {"pages": 30, "imagePages": 20, "text": "Grammatik.txt", "textChars": 9000,
           "images": [f"sider/side-{n:02d}.jpg" for n in range(1, 21)], "scanned": False}
    manifest = {"id": "abcabcabcabc", "name": "Grammatik.pdf", "kind": "file", "dir": ".uploads/abcabcabcabc",
                "bytes": 40 * 1024 * 1024, "fileCount": 1, "files": ["Grammatik.pdf"], "pdf": pdf}
    put = env.mock.post(f"{ad}/uploads").respond(json=manifest)
    # A 40 MB PDF is allowed (50 MB for PDFs), the same size of anything else is not.
    r = await env.client.post("/api/projects/t1/uploads?name=Grammatik.pdf", content=b"%PDF-" + b"x" * (40 * 1024 * 1024), headers=owner)
    assert r.status_code == 201 and r.json()["pdf"]["pages"] == 30 and put.called
    rows = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.upload"))).scalars().all()
    assert rows[-1].details["pdfPages"] == 30

    env.mock.post(f"{ad}/uploads/abcabcabcabc/public").respond(json=manifest | {"public": "web/public/Grammatik.pdf"})
    env.mock.get(f"{ad}/uploads/abcabcabcabc/pdf/text").respond(text="Ordklasser\n\nNavneord ... " + "x" * 70_000)
    page = env.mock.get(url__regex=rf"{ad}/uploads/abcabcabcabc/pdf/pages/\d+").respond(content=b"\xff\xd8jpeg")
    r = await env.client.post(f"/api/threads/{thread['id']}/messages",
                              json={"text": "Lav en quiz ud fra PDF'en", "uploads": ["abcabcabcabc"]}, headers=owner)
    assert r.status_code == 202
    await until(lambda: len(oc.prompts) == 1)
    parts = oc.prompts[0]["parts"]
    note = parts[1]
    assert "PDF of 30 pages" in note["text"] and "`.uploads/abcabcabcabc/Grammatik.txt`" in note["text"]
    assert "Pages 1-20 are attached" in note["text"] and "Ordklasser" in note["text"]
    assert "<<<PDF TEXT>>>" in note["text"] and "read the .txt for the rest" in note["text"]
    images = parts[2:]
    assert len(images) == PDF_IMAGES_PER_TURN == page.call_count
    assert images[0] == {"type": "file", "mime": "image/jpeg", "url": "data:image/jpeg;base64,/9hqcGVn",
                         "filename": "vibe-pdf-abcabcabcabc-side-01.jpg"}
    # The teacher's chat shows the attachment, never the 20 page images.
    assert map_part(note) == {"type": "upload", "name": "Grammatik.pdf", "fileCount": 1,
                              "public": "web/public/Grammatik.pdf", "pdfPages": 30}
    assert all(map_part(p) is None for p in images)
    oc.gates[0].set()
    await turns.wait_idle("t1")


async def test_pdf_upload_limits_and_errors(env):
    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    r = await env.client.post("/api/projects/t1/uploads?name=stor.pdf", content=b"%PDF-" + b"x" * (50 * 1024 * 1024), headers=owner)
    assert r.status_code == 413 and r.json()["message"] == "PDF-filen er for stor. Den må højst fylde 50 MB."
    for detail, words in (("encrypted_pdf", "adgangskode"), ("bad_pdf", "kunne ikke læses"), ("pdf_timeout", "for lang tid")):
        env.mock.post(f"{ad}/uploads").respond(400, json={"detail": detail})
        r = await env.client.post("/api/projects/t1/uploads?name=a.pdf", content=b"%PDF-1", headers=owner)
        assert r.status_code == 400 and words in r.json()["message"], (detail, r.json())
    env.mock.post(f"{ad}/uploads").respond(500, json={"detail": "pdf_tools_missing"})
    r = await env.client.post("/api/projects/t1/uploads?name=a.pdf", content=b"%PDF-1", headers=owner)
    assert r.status_code == 503 and r.json()["error"] == "pdf_unavailable"


async def test_pdf_material_missing_still_describes_the_files(env):
    from sloptown.threads import turns

    owner, oc, thread = await setup(env)
    ad = dev_base("t1", 4097)
    pdf = {"pages": 2, "imagePages": 2, "text": "scan.txt", "textChars": 0, "images": ["sider/side-01.jpg", "sider/side-02.jpg"], "scanned": True}
    manifest = {"id": "abcabcabcab0", "name": "scan.pdf", "kind": "file", "dir": ".uploads/abcabcabcab0",
                "bytes": 10, "fileCount": 1, "files": ["scan.pdf"], "pdf": pdf, "public": None}
    env.mock.post(f"{ad}/uploads/abcabcabcab0/public").respond(json=manifest)
    env.mock.get(f"{ad}/uploads/abcabcabcab0/pdf/text").respond(404)
    env.mock.get(url__regex=rf"{ad}/uploads/abcabcabcab0/pdf/pages/\d+").respond(404)
    r = await env.client.post(f"/api/threads/{thread['id']}/messages",
                              json={"text": "Brug scanningen", "uploads": ["abcabcabcab0"]}, headers=owner)
    assert r.status_code == 202
    await until(lambda: len(oc.prompts) == 1)
    parts = oc.prompts[0]["parts"]
    assert len(parts) == 2 and "probably scanned" in parts[1]["text"] and "sider/" in parts[1]["text"]
    oc.gates[0].set()
    await turns.wait_idle("t1")


async def unnamed(env, pid):
    """A Vibe started without a name (titleState "default"), its OpenCode and the egress."""
    from sloptown.config import get_settings

    owner = await env.user("s-t")
    env.miira.share(pid, "s-t", "owner", name="Mette")
    p = (await env.client.post("/api/projects", json={"fileId": pid}, headers=owner)).json()
    assert p["title"] == "Ny Vibe" and p["titleState"] == "default"
    oc = FakeOpenCode(env, pid)
    thread = (await env.client.post(f"/api/projects/{pid}/threads", json={"title": "Quiz"}, headers=owner)).json()
    egress = env.mock.post(get_settings().egress_url_for_containers + "/v1/chat/completions")
    return owner, oc, thread, egress


async def one_turn(env, oc, owner, thread, text):
    from sloptown.threads import turns

    n = len(oc.gates)
    await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": text}, headers=owner)
    await until(lambda: len(oc.gates) == n + 1)
    oc.gates[n].set()
    await turns.wait_idle(thread["projectId"])


async def test_the_first_turn_names_an_unnamed_vibe_once(env):
    from sqlalchemy import select

    from sloptown.config import get_settings
    from sloptown.models import AuditLog, Project
    from sloptown.tokens import dev_token

    owner, oc, thread, egress = await unnamed(env, "nm1")
    egress.respond(json={"choices": [{"message": {"role": "assistant", "content": '"Brøkquiz for 5.a."'}}]})
    await one_turn(env, oc, owner, thread, "Lav en quiz om brøker til 5.a")

    row = await env.db.get(Project, "nm1")
    await env.db.refresh(row)
    req = egress.calls[0].request
    assert req.headers["authorization"] == f"Bearer {dev_token(row.token_seed)}"
    body = json.loads(req.content)
    assert body["model"] == get_settings().agent_small_model
    assert body["messages"][-1] == {"role": "user", "content": "Lav en quiz om brøker til 5.a"}

    p = (await env.client.get("/api/projects/nm1", headers=owner)).json()
    assert p["title"] == "Brøkquiz for 5.a" and p["titleState"] == "ai"
    assert p["slug"].startswith("ny-vibe-") and p["slugMatchesTitle"] is False  # the host stays
    assert env.events("project.updated")[-1] == {"title": "Brøkquiz for 5.a", "titleState": "ai", "slugMatchesTitle": False}
    audit = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.rename"))).scalar_one()
    assert audit.actor_kind == "system" and audit.details == {"from": "Ny Vibe", "to": "Brøkquiz for 5.a", "by": "ai"}

    # The tab follows: agentd /title after the naming, still inside the turn's slot.
    assert json.loads(env.mock.routes["agentd-title"].calls.last.request.content) == {"title": "Brøkquiz for 5.a"}

    await one_turn(env, oc, owner, thread, "Gør den blå")
    assert egress.call_count == 1


async def test_a_title_the_teacher_set_is_never_replaced(env):
    owner, oc, thread, egress = await unnamed(env, "nm2")
    egress.respond(json={"choices": [{"message": {"content": "Noget andet"}}]})
    await env.client.post(f"/api/threads/{thread['id']}/messages", json={"text": "Lav en ugeplan"}, headers=owner)
    await until(lambda: len(oc.gates) == 1)
    # Renamed (in the studio or in Miira) while the first turn runs.
    await env.client.patch("/api/projects/nm2", json={"title": "Min ugeplan"}, headers=owner)
    oc.gates[0].set()
    from sloptown.threads import turns

    await turns.wait_idle("nm2")
    assert egress.call_count == 0
    assert (await env.client.get("/api/projects/nm2", headers=owner)).json()["title"] == "Min ugeplan"


async def test_naming_that_fails_leaves_the_title_and_tries_again(env):
    import httpx

    owner, oc, thread, egress = await unnamed(env, "nm3")
    egress.mock(side_effect=[
        httpx.Response(429, json={"error": {"type": "budget_exceeded"}}),
        httpx.Response(200, json={"choices": [{"message": {"content": "Ugeplan"}}]}),
    ])
    await one_turn(env, oc, owner, thread, "Lav en ugeplan")
    p = (await env.client.get("/api/projects/nm3", headers=owner)).json()
    assert p["title"] == "Ny Vibe" and p["titleState"] == "default"
    await one_turn(env, oc, owner, thread, "Med farver")
    assert (await env.client.get("/api/projects/nm3", headers=owner)).json()["title"] == "Ugeplan"


async def test_clean_title():
    from sloptown.naming import clean_title

    assert clean_title('Navn: "Brøkquiz for 5.a."') == "Brøkquiz for 5.a"
    assert clean_title("**Ugeplan**\nEn app til ugeplaner") == "Ugeplan"
    assert clean_title("  \n ") is None
    long = clean_title("ord " * 40)
    assert long is not None and len(long) <= 60 and not long.endswith(" ")
