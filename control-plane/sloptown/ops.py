"""Operations API for Miira's Vibe overview (contract: docs/miira-integration.md §8a).

Miira's backend shows school administrators (`org-admin`, their own school's Vibes) and
its system administrators (`system-admin`, all of them) each Vibe's state, last
security update, risk assessment, open ports and network peers, and lets them stop
and start the published app. Auth is the §8 admin JWT (admin.verify_admin).

Scope: an org-admin token lists the project ids it may touch in `projects`. Any other
id is answered exactly like an unknown project (404, or left out of a batch), never
403, so nothing tells one school that another school's project exists.

Everything here is read from stored state (no probing per project): the list view
asks for up to 50 projects with a 5 s timeout.

Stopping (`POST .../state`) sets `projects.app_stopped_at`: from that commit on the
edge refuses the app's host (edge.py), the egress refuses its runtime token, and
publishing waits (publishing.py); the runtime container is then stopped. Code, data,
files, members, secrets, the slug and the runtime container itself all stay, so
starting it again brings the same app back. `reconcile_stopped` stops any stopped
app's runtime that came back (podman starts `always` containers at boot).
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .admin import Db, verify_admin
from .audit import audit
from .config import get_settings
from .db import sessionmaker
from .egress.config import EgressConfig
from .errors import ApiError
from .events import hub
from .models import AppPeer, Project
from .orchestrator import OrchestratorError, get_orchestrator, runtime_container_name
from .peerlog import RETENTION_DAYS
from .risk import assess, iso

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/v1/projects", tags=["ops"])

MAX_IDS = 50
MAX_DAYS = RETENTION_DAYS
MAX_LIMIT = 200
STATE_TIMEOUT = 4.0  # Miira waits 5 s; past this the answer is 409 busy and the change goes on
RECONCILE_INTERVAL = 300.0

_changing: set[str] = set()
_tasks: set[asyncio.Task[Any]] = set()


def bad_request(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


def not_found() -> ApiError:
    return ApiError(404, "not_found", "Ukendt projekt")


def in_scope(claims: dict[str, Any], pid: str) -> bool:
    return claims.get("role") == "system-admin" or pid in (claims.get("projects") or [])


async def visible(db: AsyncSession, claims: dict[str, Any], pid: str) -> Project:
    """The project, if it exists and the token may see it; else 404 (never 403)."""
    if not in_scope(claims, pid):
        raise not_found()
    project = await db.get(Project, pid)
    if project is None or project.status == "cloning":
        raise not_found()
    return project


# --- the ops object ---------------------------------------------------------------------


def app_state(p: Project) -> str:
    """"running" while a published app is served; "stopped" if never published,
    unpublished, or stopped by an administrator."""
    return "running" if p.published_sha and p.app_stopped_at is None else "stopped"


def _host_port(url: str) -> tuple[str, int] | None:
    u = urlparse(url)
    if not u.hostname:
        return None
    return u.hostname, u.port or (443 if u.scheme == "https" else 80)


def firewall_rules() -> list[dict[str, Any]]:
    """What a running published app may send and receive, from the platform's config.

    Inbound: only the edge's HTTPS port; who gets past it is the app's access setting,
    not the network. Outbound: the app's network has no route out; it reaches only the
    egress, which forwards to the AI provider, web search (when apps may search) and
    the hosts on EGRESS_ALLOWLIST. An allowlist entry without a port allows any port;
    it is listed as 443 and 80."""
    s = get_settings()
    rules: list[dict[str, Any]] = [{"port": 443, "protocol": "tcp", "direction": "inbound", "peer": None}]
    out: list[tuple[str, int]] = []
    if hp := _host_port(s.openai_base_url):
        out.append(hp)
    if s.app_search_enabled and s.brave_api_key and (hp := _host_port(s.brave_search_url)):
        out.append(hp)
    for entry in EgressConfig.load().allowlist:
        host, _, port = entry.partition(":")
        if not host:
            continue
        if port.isdigit():
            out.append((host, int(port)))
        else:
            out += [(host, 443), (host, 80)]
    seen: set[tuple[str, int]] = set()
    for host, port in out:
        if (host, port) not in seen:
            seen.add((host, port))
            rules.append({"port": port, "protocol": "tcp", "direction": "outbound", "peer": host})
    return rules


def ops_of(p: Project, rules: list[dict[str, Any]]) -> dict[str, Any]:
    state = app_state(p)
    return {
        "state": state,
        "patched_at": iso(p.runtime_patched_at) if p.published_sha and p.runtime_patched_at else None,
        "patch_level": p.runtime_patch_level if p.published_sha else None,
        "risk": assess(p.risk_facts, p.app_access or "members", p.risk_assessed_at) if p.published_sha else None,
        # A stopped app has no open ports.
        "firewall": rules if state == "running" else [],
    }


@router.get("/ops")
async def batch_ops(request: Request, db: Db) -> dict[str, Any]:
    claims = await verify_admin(request, db)
    raw = request.query_params.get("ids", "")
    ids = list(dict.fromkeys(i.strip() for i in raw.split(",") if i.strip()))
    if len(ids) > MAX_IDS:
        raise bad_request(f"Højst {MAX_IDS} ids pr. kald.")
    wanted = [i for i in ids if in_scope(claims, i)]
    items: dict[str, Any] = {}
    if wanted:
        rows = (await db.execute(select(Project).where(Project.id.in_(wanted), Project.status != "cloning"))).scalars().all()
        rules = firewall_rules()
        items = {p.id: ops_of(p, rules) for p in rows}
    await db.commit()
    return {"items": items}


@router.get("/{pid}/ops")
async def project_ops(pid: str, request: Request, db: Db) -> dict[str, Any]:
    claims = await verify_admin(request, db)
    project = await visible(db, claims, pid)
    await db.commit()
    return ops_of(project, firewall_rules())


# --- connections --------------------------------------------------------------------------


def _int(raw: str | None, name: str, default: int, top: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise bad_request(f"{name} skal være et heltal.") from None
    if value < 1:
        raise bad_request(f"{name} skal være mindst 1.")
    return min(value, top)


@router.get("/{pid}/connections")
async def connections(pid: str, request: Request, db: Db) -> dict[str, Any]:
    claims = await verify_admin(request, db)
    q = request.query_params
    direction = q.get("direction", "")
    if direction not in ("inbound", "outbound"):
        raise bad_request('direction skal være "inbound" eller "outbound".')
    days = _int(q.get("days"), "days", MAX_DAYS, MAX_DAYS)
    limit = _int(q.get("limit"), "limit", MAX_LIMIT, MAX_LIMIT)
    await visible(db, claims, pid)
    since = datetime.now(UTC) - timedelta(days=days)
    window = (
        AppPeer.project_id == pid,
        AppPeer.direction == direction,
        AppPeer.day >= since.date(),
        AppPeer.last_seen >= since,
    )
    last = func.max(AppPeer.last_seen).label("last_seen")
    rows = (
        await db.execute(
            select(AppPeer.ip, last, func.sum(AppPeer.count).label("count"), func.max(func.nullif(AppPeer.host, "")).label("host"))
            .where(*window)
            .group_by(AppPeer.ip)
            .order_by(desc(last), AppPeer.ip)
            .limit(limit)
        )
    ).all()
    total = (await db.execute(select(func.count(func.distinct(AppPeer.ip))).where(*window))).scalar_one()
    await db.commit()
    return {
        "total": int(total),
        "items": [{"ip": r.ip, "host": r.host, "last_seen": iso(r.last_seen), "count": int(r.count)} for r in rows],
    }


# --- state ----------------------------------------------------------------------------------


@router.post("/{pid}/state")
async def change_state(pid: str, request: Request, db: Db) -> dict[str, str]:
    claims = await verify_admin(request, db)
    try:
        body = await request.json()
    except ValueError:
        raise bad_request("Body skal være JSON.") from None
    want = body.get("state") if isinstance(body, dict) else None
    if want not in ("running", "stopped"):
        raise bad_request('state skal være "running" eller "stopped".')
    await visible(db, claims, pid)
    await db.commit()
    if pid in _changing:
        raise ApiError(409, "busy", "Appen er ved at blive startet eller stoppet. Prøv igen om lidt.")
    _changing.add(pid)
    result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    result.add_done_callback(lambda f: f.cancelled() or f.exception())  # retrieved even after a timeout
    task = asyncio.create_task(_change(pid, want, claims, request, result))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    try:
        state = await asyncio.wait_for(asyncio.shield(result), STATE_TIMEOUT)
    except TimeoutError:
        raise ApiError(409, "busy", "Ændringen tager længere tid end ventet. Den fortsætter; se status om lidt.") from None
    return {"state": state}


def _actor(claims: dict[str, Any], want: str) -> dict[str, Any]:
    return {"requested": want, "role": claims.get("role"), "org": claims.get("org"), "name": claims.get("name")}


async def _change(pid: str, want: str, claims: dict[str, Any], request: Request, result: asyncio.Future[str]) -> None:
    """Apply a state change in its own session (it may outlive the request). `result`
    gets the state once the change has taken effect for visitors; for a stop that is
    the commit (the edge refuses from then on), before the container is stopped."""
    orch = get_orchestrator()
    runtime = runtime_container_name(pid)
    sub = claims.get("sub")
    try:
        async with sessionmaker()() as db:
            p = await db.get(Project, pid, with_for_update=True)
            if p is None:
                raise not_found()
            before = app_state(p)
            if want == "stopped":
                changed = p.app_stopped_at is None
                if changed:
                    p.app_stopped_at = datetime.now(UTC)
                audit(db, "project.app_state", actor_sub=sub, actor_kind="admin", project_id=pid, request=request,
                      details={**_actor(claims, want), "before": before, "result": "stopped", "changed": changed})
                await db.commit()
                log.info("app state project=%s requested=stopped result=stopped changed=%s sub=%s role=%s org=%s",
                         pid, changed, sub, claims.get("role"), claims.get("org"))
                if changed:
                    hub.publish(f"project:{pid}", "project.updated", {"appStopped": True})
                result.set_result("stopped")
                if p.published_sha:
                    try:
                        await orch.stop(runtime)
                    except OrchestratorError as e:
                        log.warning("stopping %s failed (the edge refuses it anyway): %s", runtime, e)
                return
            changed = p.app_stopped_at is not None
            if changed and p.published_sha:
                try:
                    await orch.ensure_running(runtime)
                except OrchestratorError as e:
                    audit(db, "project.app_state", actor_sub=sub, actor_kind="admin", project_id=pid, request=request,
                          details={**_actor(claims, want), "before": before, "result": "stopped", "error": str(e)[:200]})
                    await db.commit()
                    raise ApiError(502, "start_failed", "Appen kunne ikke startes. Prøv igen, eller kontakt SlopTown.") from e
            if changed:
                p.app_stopped_at = None
            state = app_state(p)
            audit(db, "project.app_state", actor_sub=sub, actor_kind="admin", project_id=pid, request=request,
                  details={**_actor(claims, want), "before": before, "result": state, "changed": changed})
            await db.commit()
            log.info("app state project=%s requested=running result=%s changed=%s sub=%s role=%s org=%s",
                     pid, state, changed, sub, claims.get("role"), claims.get("org"))
            if changed:
                hub.publish(f"project:{pid}", "project.updated", {"appStopped": False})
            result.set_result(state)
    except ApiError as e:
        if not result.done():
            result.set_exception(e)
    except Exception:
        log.exception("app state change for %s failed", pid)
        if not result.done():
            result.set_exception(ApiError(500, "internal", "Ændringen mislykkedes."))
    finally:
        _changing.discard(pid)


async def stop_if_stopped(db: AsyncSession, project: Project) -> bool:
    """Publishing raced a stop: the new runtime must not serve. True if it was stopped."""
    await db.refresh(project, ["app_stopped_at"])
    if project.app_stopped_at is None:
        return False
    try:
        await get_orchestrator().stop(runtime_container_name(project.id))
    except OrchestratorError as e:
        log.warning("stopping %s after publish failed: %s", project.id, e)
    return True


# --- runtime patch level and reconciliation -----------------------------------------------


async def record_runtime(project: Project) -> None:
    """Note which runtime image the published app now runs on (after publish or a roll).
    `runtime_patched_at` moves only when the image changes: republishing on the same
    image applies no update."""
    try:
        info = await get_orchestrator().runtime_info(project.id)
    except Exception as e:  # never fail a publish over this
        log.warning("runtime info for %s failed: %s", project.id, e)
        return
    if info is None:
        return
    if info.image != project.runtime_image or project.runtime_patched_at is None:
        project.runtime_image = info.image
        project.runtime_patched_at = info.created or datetime.now(UTC)
    project.runtime_patch_level = f"vibe-runtime {info.patch_level}" if info.patch_level else None


async def reconcile_stopped() -> int:
    """Stop the runtime of every administrator-stopped app (a reboot starts them all),
    and fill in the runtime image of published apps from before it was recorded."""
    orch = get_orchestrator()
    stopped = 0
    async with sessionmaker()() as db:
        rows = (await db.execute(select(Project).where(Project.published_sha.is_not(None)))).scalars().all()
        for p in rows:
            if p.app_stopped_at is not None:
                info = await orch.runtime_info(p.id)
                if info is not None and info.running:
                    await orch.stop(runtime_container_name(p.id))
                    log.warning("stopped %s: an administrator stopped this app", runtime_container_name(p.id))
                    stopped += 1
            if p.runtime_image is None:
                await record_runtime(p)
        await db.commit()
    return stopped


async def reconcile_loop() -> None:
    await asyncio.sleep(10)
    while True:
        try:
            await reconcile_stopped()
        except Exception:
            log.exception("reconciling stopped apps failed")
        await asyncio.sleep(RECONCILE_INTERVAL)
