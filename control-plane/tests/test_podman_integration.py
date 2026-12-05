"""PodmanOrchestrator against a real Podman socket (opt-in: SLOPTOWN_PODMAN_IT=1).

Mocks can't catch these, and each one broke the dev stack once:
- project networks must have DNS (the libpod API defaults dns_enabled to false),
- discarding a slot must never remove platform containers attached to its network,
- recreated platform containers must be reattached to existing project networks.

Run (needs the socket mounted and the dev image built by deploy/dev-up.sh):
  podman run --rm --network host -v $PWD:/src:Z -v /run/podman/podman.sock:/run/podman/podman.sock \
    --security-opt label=disable -v sloptown-uv-cache:/root/.cache/uv -w /src \
    -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e SLOPTOWN_PODMAN_IT=1 \
    ghcr.io/astral-sh/uv:python3.13-bookworm-slim uv run pytest -q tests/test_podman_integration.py
"""

import os
import uuid
from datetime import UTC, datetime

import httpx
import pytest

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(os.environ.get("SLOPTOWN_PODMAN_IT") != "1", reason="set SLOPTOWN_PODMAN_IT=1"),
]

SOCK = "/run/podman/podman.sock"
API = "http://podman/v5.0.0/libpod"
DEV_IMAGE = os.environ.get("SLOPTOWN_IT_DEV_IMAGE", "localhost/sloptown/vibe-dev:dev")
STUB_IMAGE = "ghcr.io/astral-sh/uv:python3.13-bookworm-slim"


@pytest.fixture
async def podman(monkeypatch):
    from sloptown.config import get_settings
    from sloptown.orchestrator import PodmanOrchestrator

    tag = uuid.uuid4().hex[:6]
    stub = f"it-platform-{tag}"
    s = get_settings()
    monkeypatch.setattr(s, "podman_url", f"unix://{SOCK}")
    monkeypatch.setattr(s, "dev_image", DEV_IMAGE)
    monkeypatch.setattr(s, "userns_auto", False)
    monkeypatch.setattr(s, "edge_container", stub)
    monkeypatch.setattr(s, "egress_container", "")
    monkeypatch.setattr(s, "cp_container", "")
    raw = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=SOCK), base_url="http://podman", timeout=60)
    r = await raw.post(f"{API}/containers/create", json={"name": stub, "image": STUB_IMAGE, "command": ["sleep", "600"]})
    assert r.status_code == 201, r.text
    await raw.post(f"{API}/containers/{stub}/start")
    orch = PodmanOrchestrator()
    try:
        yield orch, raw, stub
    finally:
        await raw.delete(f"{API}/containers/{stub}", params={"force": "true", "t": 0})
        await raw.aclose()


async def _networks_of(raw: httpx.AsyncClient, container: str) -> set[str]:
    r = await raw.get(f"{API}/containers/{container}/json")
    return set((r.json().get("NetworkSettings", {}).get("Networks") or {}).keys())


async def test_slot_network_has_dns_and_discard_spares_platform(podman):
    orch, raw, stub = podman
    spec = await orch.create_pool_slot()
    try:
        net = (await raw.get(f"{API}/networks/{spec.network_name}/json")).json()
        assert net["dns_enabled"] is True and net["internal"] is True
        # podman-restart.service must not start every editor at boot
        info = (await raw.get(f"{API}/containers/{spec.container_name}/json")).json()
        assert info["HostConfig"]["RestartPolicy"]["Name"] == "on-failure"
        assert spec.network_name in await _networks_of(raw, stub)
        # the dev container resolves the platform container by name
        r = await raw.post(f"{API}/containers/{spec.container_name}/exec",
                           json={"Cmd": ["getent", "hosts", stub], "AttachStdout": True})
        exec_id = r.json()["Id"]
        await raw.post(f"{API}/exec/{exec_id}/start", json={"Detach": False})
        assert (await raw.get(f"{API}/exec/{exec_id}/json")).json()["ExitCode"] == 0
    finally:
        await orch.discard(spec.container_name, spec.volume_name, spec.network_name)

    assert (await raw.get(f"{API}/containers/{stub}/json")).status_code == 200, "platform container survived"
    assert (await raw.get(f"{API}/networks/{spec.network_name}/json")).status_code == 404
    assert (await raw.get(f"{API}/containers/{spec.container_name}/json")).status_code == 404


async def test_reconnect_platform_reattaches(podman):
    orch, raw, stub = podman
    spec = await orch.create_pool_slot()
    try:
        await raw.post(f"{API}/networks/{spec.network_name}/disconnect", json={"Container": stub})
        assert spec.network_name not in await _networks_of(raw, stub)
        assert await orch.reconnect_platform() >= 1
        assert spec.network_name in await _networks_of(raw, stub)
        assert await orch.reconnect_platform() == 0 or spec.network_name in await _networks_of(raw, stub)
    finally:
        await orch.discard(spec.container_name, spec.volume_name, spec.network_name)


async def test_editor_and_published_app_share_data(podman, monkeypatch):
    """Both write <volume>/.data: with separate auto namespaces "U" took it from one
    of them (the editor's API: "attempt to write a readonly database"). Needs a host
    with userns=auto configured (subuid/subgid); publish runs with build=False."""
    import io
    import tarfile

    from sloptown.config import get_settings
    from sloptown.orchestrator import dev_container_name, runtime_container_name

    orch, raw, _stub = podman
    s = get_settings()
    monkeypatch.setattr(s, "userns_auto", True)
    monkeypatch.setattr(s, "runtime_image", os.environ.get("SLOPTOWN_IT_RUNTIME_IMAGE", "localhost/sloptown/vibe-runtime:dev"))

    async def sh(container: str, cmd: str) -> int:
        r = await raw.post(f"{API}/containers/{container}/exec", json={"Cmd": ["sh", "-c", cmd], "AttachStdout": True})
        exec_id = r.json()["Id"]
        await raw.post(f"{API}/exec/{exec_id}/start", json={"Detach": False})
        return (await raw.get(f"{API}/exec/{exec_id}/json")).json()["ExitCode"]

    async def ids(container: str):
        return (await raw.get(f"{API}/containers/{container}/json")).json()["HostConfig"]["IDMappings"]["UidMap"]

    pid = f"it{uuid.uuid4().hex[:6]}"
    spec = await orch.create_pool_slot()
    dev, run = dev_container_name(pid), runtime_container_name(pid)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("README.md")
        info.size = 2
        t.addfile(info, io.BytesIO(b"hi"))
    try:
        await orch.rename(spec.container_name, dev)
        assert await sh(dev, "mkdir -p /data && touch /data/from-dev") == 0
        await orch.publish(pid, spec.network_name, spec.volume_name, spec.token_seed, "a" * 40, buf.getvalue(), build=False)
        assert await ids(run) == await ids(dev)
        assert await sh(run, "touch /data/from-run") == 0
        assert await sh(dev, "touch /data/from-dev-after-publish") == 0, "publish took .data from the editor"
        # What Miira's overview reads (ops.record_runtime) and its stop/start (ops._change).
        info = await orch.runtime_info(pid)
        assert info is not None and info.running and info.image and info.created is not None
        assert abs((datetime.now(UTC) - info.created).total_seconds()) < 600
        await orch.stop(run)
        assert (await orch.runtime_info(pid)).running is False
        await orch.ensure_running(run)
        assert (await orch.runtime_info(pid)).running is True
        assert await sh(run, "test -f /data/from-run") == 0, "stop/start kept the app's data"
        await orch.replace_dev(pid, dev, spec.network_name, spec.volume_name, spec.token_seed)
        await raw.post(f"{API}/containers/{dev}/start")
        assert await ids(dev) == await ids(run)
        assert await sh(dev, "touch /data/from-new-dev") == 0
        assert await sh(run, "touch /data/from-run-after-replace") == 0, "the new editor took .data from the app"
        # podman's auto allocator must not hand the shared range to anyone else
        other = await orch.create_pool_slot()
        try:
            assert await ids(other.container_name) != await ids(dev)
        finally:
            await orch.discard(other.container_name, other.volume_name, other.network_name)
    finally:
        await orch.unpublish(pid)
        for v in (await raw.get(f"{API}/volumes/json")).json():
            if v["Name"].startswith(f"vibe-pub-{pid}"):
                await raw.delete(f"{API}/volumes/{v['Name']}", params={"force": "true"})
        await orch.discard(dev, spec.volume_name, spec.network_name)


async def test_copy_between_real_editors(podman):
    """'Lav en kopi' with the real agentd in two real editors: the source's HEAD and
    database structure into a fresh slot, streamed, then the copy's editor restarted (its
    server must come up on the copied code and the empty database), then removed whole.
    Mocks can't show that the image has the routes, that SQLite in the container takes the
    schema, or that a restart keeps the copy. Needs SLOPTOWN_IT_DEV_IMAGE with this agentd."""
    import json

    from sloptown.orchestrator import dev_container_name
    from sloptown.tokens import dev_token

    orch, raw, _stub = podman

    async def run(container: str, cmd: list[str]) -> tuple[int, str]:
        r = await raw.post(f"{API}/containers/{container}/exec",
                           json={"Cmd": cmd, "AttachStdout": True, "AttachStderr": True, "Tty": True})
        exec_id = r.json()["Id"]
        out = (await raw.post(f"{API}/exec/{exec_id}/start", json={"Detach": False, "Tty": True})).text
        return (await raw.get(f"{API}/exec/{exec_id}/json")).json()["ExitCode"], out

    async def sh(container: str, cmd: str) -> tuple[int, str]:
        return await run(container, ["sh", "-c", cmd])

    async def py(container: str, script: str) -> tuple[int, str]:
        return await run(container, ["python3", "-c", script])

    def agent(spec, name: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers={"Authorization": f"Bearer {dev_token(spec.token_seed)}"}, timeout=120)

    tag = uuid.uuid4().hex[:6]
    src, dst = await orch.create_pool_slot(), await orch.create_pool_slot()
    src_name, dst_name = dev_container_name(f"itsrc{tag}"), dev_container_name(f"itdst{tag}")
    try:
        await orch.rename(src.container_name, src_name)
        await orch.rename(dst.container_name, dst_name)
        s_url = f"http://{await orch.address(src_name, src.network_name)}:4097"
        d_url = f"http://{await orch.address(dst_name, dst.network_name)}:4097"
        sql = ("import sqlite3; c = sqlite3.connect('/workspace/.data/app.sqlite'); "
               "c.execute('CREATE TABLE IF NOT EXISTS svar (id INTEGER PRIMARY KEY, elev TEXT)'); "
               "c.execute(\"INSERT INTO svar (elev) VALUES ('Ali'), ('Freja')\"); c.execute('PRAGMA user_version = 4'); c.commit()")
        code, out = await py(src_name, sql)
        assert code == 0, out
        code, out = await sh(src_name, "mkdir -p /workspace/web/public && "
                                       "printf 'export const MARK = 1\\n' > /workspace/web/src/App.tsx && "
                                       "printf 'PNG' > /workspace/web/public/logo.png && printf 'KEY=x' > /workspace/.env")
        assert code == 0, out
        async with agent(src, "src") as s, agent(dst, "dst") as d:
            c = (await s.post(f"{s_url}/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1"}})).json()
            info = (await s.get(f"{s_url}/clone/source")).json()
            assert info["sha"] == c["sha"] and info["databases"][0]["userVersion"] == 4
            r = await d.post(f"{d_url}/clone/databases", json={"databases": info["databases"]})
            assert r.status_code == 200, r.text
            async with s.stream("POST", f"{s_url}/export", json={"sha": info["sha"], "check": False}) as export:
                assert export.status_code == 200
                r = await d.post(f"{d_url}/clone/files", content=export.aiter_bytes(),
                                 params={"sourceSha": info["sha"], "message": "Kopi af Quiz", "pageTitle": "Kopi af Quiz"})
            assert r.status_code == 200, r.text
            copy_sha = r.json()["sha"]

            await orch.stop(dst_name)
            await orch.ensure_running(dst_name)
            assert await orch._healthy(dst_name, dst.network_name, timeout=90, port=4097, path="/health")
            d_url = f"http://{await orch.address(dst_name, dst.network_name)}:4097"  # a restart may move it
            assert (await d.get(f"{d_url}/health")).json()["head"] == copy_sha
            hist = (await d.get(f"{d_url}/history")).json()["commits"]
            assert [x["message"] for x in hist] == ["Kopi af Quiz"]
        code, out = await sh(dst_name, "cat /workspace/web/src/App.tsx /workspace/web/public/logo.png && test ! -e /workspace/.env")
        assert code == 0 and "export const MARK = 1" in out and "PNG" in out, out
        code, out = await py(dst_name, "import sqlite3, json; c = sqlite3.connect('/workspace/.data/app.sqlite'); "
                                       "print(json.dumps([c.execute('SELECT count(*) FROM svar').fetchone()[0], "
                                       "c.execute('PRAGMA user_version').fetchone()[0]]))")
        assert code == 0 and json.loads(out.strip().splitlines()[-1]) == [0, 4], out
        code, out = await py(src_name, "import sqlite3; print(sqlite3.connect('/workspace/.data/app.sqlite')"
                                       ".execute('SELECT count(*) FROM svar').fetchone()[0])")
        assert out.strip().splitlines()[-1] == "2", "the source keeps its rows"
        # The copy's own server came up after the restart (the supervisor starts it on api/main.py).
        api = f"http://{await orch.address(dst_name, dst.network_name)}:8000"
        async with httpx.AsyncClient(timeout=5) as c:
            for _ in range(60):
                try:
                    if (await c.get(f"{api}/openapi.json")).status_code < 500:
                        break
                except httpx.HTTPError:
                    pass
                import asyncio

                await asyncio.sleep(1)
            else:
                raise AssertionError("the copy's API never came up")

        await orch.remove_project(f"itdst{tag}", dst_name, dst.volume_name, dst.network_name)
        assert (await raw.get(f"{API}/containers/{dst_name}/json")).status_code == 404
        assert (await raw.get(f"{API}/volumes/{dst.volume_name}/json")).status_code == 404
    finally:
        await orch.discard(src_name, src.volume_name, src.network_name)
        await orch.discard(dst_name, dst.volume_name, dst.network_name)
