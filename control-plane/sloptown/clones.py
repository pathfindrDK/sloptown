"""Copies of a Vibe for Miira's "Lav en kopi" (docs/miira-integration.md §9).

Miira decides who may copy and calls `/miira/v1/*` from its backend with a short-lived,
single-use RS256 token (aud `sloptown-clone`); SlopTown only checks the token and does
the copy. A copy is a background job (`clone_jobs`, keyed by the target file id):

1. the source's agentd, under its turn lock, names its HEAD and the structure of its
   databases (`GET /clone/source`): one consistent revision, never a running turn;
2. a warm-pool container is claimed for the target (project `status="cloning"`, which
   hides it from the studio), with the source's kind and design;
3. the target's agentd makes empty databases with that structure, then receives the
   tree of that HEAD, streamed from the source's `/export`, as its one first version;
4. the editor restarts (so the app's server starts on the new code and empty database)
   and the project becomes `ready`.

Nothing of the source is changed. Any failure removes the target and marks the job
`failed`; a job interrupted by a restart starts over (`recover`, at most MAX_ATTEMPTS).
Copies Miira never made a file for are removed after `clone_orphan_hours`
(`cleanup_loop`). Logs carry ids only, never content.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
import jwt
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .audit import audit
from .config import get_settings
from .containers import agentd
from .db import get_db, sessionmaker
from .errors import ApiError
from .members import file_known
from .miira import MiiraError, miira
from .models import CloneJob, EdgeCode, HostSession, LaunchJti, MembersCache, Project, User
from .orchestrator import OrchestratorError, dev_container_name, get_orchestrator, slot_tag
from .pool import claim
from .projects import make_slug, normalize_id

log = logging.getLogger(__name__)

AUDIENCE = "sloptown-clone"
MAX_TOKEN_LIFETIME = 60
CLAIMS = ("sub", "org_id", "source_file_id", "target_file_id", "name", "jti", "iat", "exp")
MAX_ATTEMPTS = 3
HEALTH_TIMEOUT = 120.0
CLEANUP_INTERVAL = 3600.0
CLEANUP_FIRST_DELAY = 60.0

Db = Annotated[AsyncSession, Depends(get_db)]
router = APIRouter(prefix="/miira/v1", tags=["miira"])

_tasks: dict[str, asyncio.Task[None]] = {}
_locks: dict[str, asyncio.Lock] = {}


class CloneFailed(Exception):
    """A copy that cannot finish. `code` is the contract's error; `detail` is for the log
    only and never holds content (status codes and exception names)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class _TooLarge(Exception):
    pass


def _lock(target: str) -> asyncio.Lock:
    return _locks.setdefault(target, asyncio.Lock())


def max_bytes() -> int:
    return get_settings().clone_max_mb * 1024 * 1024


# --- auth ------------------------------------------------------------------------------


async def clone_claims(request: Request, db: Db) -> dict[str, Any]:
    """Dependency: the verified clone token's claims (jti spent), or 401."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise ApiError(401, "unauthorized", "Mangler klon-token.")
    try:
        claims = await miira.verify(header[7:].strip(), AUDIENCE)
    except (jwt.PyJWTError, MiiraError) as exc:
        raise ApiError(401, "unauthorized", "Ugyldigt klon-token.", reason=type(exc).__name__) from exc
    missing = [c for c in CLAIMS if claims.get(c) in (None, "")]
    if missing:
        raise ApiError(401, "unauthorized", "Klon-token mangler oplysninger.", missing=missing)
    if int(claims["exp"]) - int(claims["iat"]) > MAX_TOKEN_LIFETIME:
        raise ApiError(401, "unauthorized", "Klon-token lever for længe.")
    try:
        async with db.begin_nested():
            db.add(LaunchJti(jti=f"clone:{claims['jti']}", exp=datetime.fromtimestamp(claims["exp"], UTC)))
    except IntegrityError as exc:
        raise ApiError(401, "replayed", "Klon-token er allerede brugt.") from exc
    await db.commit()
    return claims


Claims = Annotated[dict[str, Any], Depends(clone_claims)]


def _claim_id(claims: dict[str, Any], key: str) -> str:
    try:
        return normalize_id(str(claims[key]))
    except ApiError:
        raise ApiError(401, "token_mismatch", "Klon-tokenet passer ikke til forespørgslen.")


def _status(job: CloneJob, code: int = 200) -> JSONResponse:
    out: dict[str, Any] = {"targetFileId": job.target_id, "status": job.status}
    if job.status == "failed":
        out["error"] = job.error or "internal"
    return JSONResponse(out, status_code=code)


def _same_job(job: CloneJob, source: str) -> JSONResponse:
    if job.source_id != source:
        raise ApiError(409, "target_in_use", "Fil-id'et er allerede brugt til en anden kopi.")
    return _status(job, 202)


# --- endpoints ---------------------------------------------------------------------------


class CloneBody(BaseModel):
    targetFileId: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)


@router.post("/projects/{source_id}/clone", status_code=202)
async def start_clone(source_id: str, body: CloneBody, request: Request, db: Db, claims: Claims) -> JSONResponse:
    source, target = normalize_id(source_id), normalize_id(body.targetFileId)
    if (
        _claim_id(claims, "source_file_id") != source
        or _claim_id(claims, "target_file_id") != target
        or str(claims["name"]) != body.name
    ):
        raise ApiError(401, "token_mismatch", "Klon-tokenet passer ikke til forespørgslen.")
    if source == target:
        raise ApiError(409, "target_in_use", "En Vibe kan ikke kopieres over sig selv.")
    name = " ".join(body.name.split())[:120].strip() or "Kopi"
    if (job := await db.get(CloneJob, target)) is not None:
        return _same_job(job, source)
    if await db.get(Project, target) is not None:
        raise ApiError(409, "target_exists", "Der findes allerede en Vibe med det fil-id.")
    src = await db.get(Project, source)
    if src is None or src.status == "cloning":
        raise ApiError(404, "source_not_found", "Vibe'en, der skal kopieres, findes ikke.")
    sub, org = str(claims["sub"]), str(claims["org_id"])
    if await db.get(User, sub) is None:
        # Someone who never opened SlopTown (a Medskaber, say). Miira checked
        # vibe.may_create, so a creating role; their first login sets the real one.
        db.add(User(sub=sub, role="laerer", org_id=org))
    job = CloneJob(target_id=target, source_id=source, org_id=org, sub=sub, name=name)
    db.add(job)
    audit(db, "project.clone.start", actor_sub=sub, project_id=target,
          details={"source": source, "target": target, "orgId": org}, request=request)
    try:
        await db.commit()
    except IntegrityError:  # the same target, a moment ago
        await db.rollback()
        job = await db.get(CloneJob, target)
        if job is None:
            raise ApiError(409, "target_exists", "Der findes allerede en Vibe med det fil-id.")
        return _same_job(job, source)
    log.info("clone requested source=%s target=%s org=%s sub=%s", source, target, org, sub)
    start(target)
    return _status(job, 202)


@router.get("/projects/{target_id}/clone")
async def clone_status(target_id: str, db: Db, claims: Claims) -> JSONResponse:
    target = normalize_id(target_id)
    if _claim_id(claims, "target_file_id") != target:
        raise ApiError(401, "token_mismatch", "Klon-tokenet passer ikke til forespørgslen.")
    job = await db.get(CloneJob, target)
    if job is None:
        raise ApiError(404, "not_found", "Ingen kopi med det fil-id.")
    if job.source_id != _claim_id(claims, "source_file_id"):
        raise ApiError(409, "target_in_use", "Fil-id'et er brugt til en anden kopi.")
    return _status(job)


@router.delete("/projects/{target_id}", status_code=204)
async def delete_clone(target_id: str, request: Request, db: Db, claims: Claims) -> Response:
    """Remove a copy Miira could not keep. Only copies: any other Vibe is 403. Idempotent."""
    target = normalize_id(target_id)
    if _claim_id(claims, "target_file_id") != target:
        raise ApiError(401, "token_mismatch", "Klon-tokenet passer ikke til forespørgslen.")
    job = await db.get(CloneJob, target)
    if job is None:
        if await db.get(Project, target) is not None:
            raise ApiError(403, "not_a_clone", "Kun kopier kan slettes her.")
        return Response(status_code=204)
    if job.source_id != _claim_id(claims, "source_file_id"):
        raise ApiError(409, "target_in_use", "Fil-id'et er brugt til en anden kopi.")
    await db.close()  # the removal below uses its own sessions
    await cancel(target)
    async with _lock(target):
        await _remove_target(target)
        async with sessionmaker()() as s:
            job = await s.get(CloneJob, target)
            if job is not None:
                await s.delete(job)
                audit(s, "project.clone.delete", actor_sub=str(claims["sub"]), project_id=target,
                      details={"source": job.source_id, "status": job.status, "orgId": job.org_id}, request=request)
                await s.commit()
    log.info("clone deleted target=%s source=%s sub=%s", target, claims.get("source_file_id"), claims.get("sub"))
    return Response(status_code=204)


# --- the job -----------------------------------------------------------------------------


def start(target: str) -> None:
    task = _tasks.get(target)
    if task is not None and not task.done():
        return
    _tasks[target] = asyncio.create_task(_run(target), name=f"clone-{target}")


async def cancel(target: str) -> None:
    task = _tasks.get(target)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def wait(target: str) -> None:
    """Until the target's job has run (tests, and anything that must see its outcome)."""
    task = _tasks.get(target)
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


async def _run(target: str) -> None:
    try:
        async with _lock(target):
            await asyncio.wait_for(_attempt(target), timeout=get_settings().clone_timeout_seconds)
    except CloneFailed as e:
        await _fail(target, e.code, e.detail)
    except TimeoutError:
        await _fail(target, "internal", "timeout")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.exception("clone crashed target=%s", target)
        await _fail(target, "internal", type(e).__name__)
    finally:
        if _tasks.get(target) is asyncio.current_task():
            _tasks.pop(target, None)


async def _attempt(target: str) -> None:
    async with sessionmaker()() as db:
        job = await db.get(CloneJob, target)
        if job is None or job.status != "pending":
            return
        job.attempts += 1
        await db.commit()
        if job.attempts > MAX_ATTEMPTS:
            raise CloneFailed("internal", f"gave up after {MAX_ATTEMPTS} attempts")
        source_id, name, sub = job.source_id, job.name, job.sub
    await _remove_target(target, only_cloning=True)  # what an interrupted attempt left

    async with sessionmaker()() as db:
        source = await db.get(Project, source_id)
        if source is None or source.status == "cloning":
            raise CloneFailed("source_not_found")
    info = await _source_info(source)
    sha = str(info["sha"])

    async with sessionmaker()() as db:
        try:
            slot = await claim(db, target)
        except Exception as e:
            raise CloneFailed("storage_failed", f"claim: {type(e).__name__}") from e
        project = Project(
            id=target,
            title=name,
            title_state="set",  # Miira's file is named `name` already
            kind=source.kind,
            slug=make_slug(name),
            owner_sub=sub,
            container_name=dev_container_name(target),
            volume_name=slot.volume_name,
            network_name=slot.network_name,
            image_tag=slot.image_tag,
            token_seed=slot.token_seed,
            dev_token_hash=_hash_dev(slot.token_seed),
            runtime_token_hash=_hash_runtime(target, slot.token_seed),
            status="cloning",
            style=source.style,
            palette=source.palette,
            description=source.description,
        )
        db.add(project)
        await db.commit()
        await db.refresh(project)

    async with await agentd(project, timeout=120) as t:
        if project.kind == "scratch":
            _ok(await t.post("/reset-scratch"), "reset-scratch")
        elif project.style:
            _ok(await t.post("/design", json={"style": project.style, "palette": project.palette}), "design")
        _ok(await t.post("/clone/databases", json={"databases": info.get("databases", [])}), "databases")
    copy = await _copy_files(source, project, sha, info)
    await _restart(project, copy["sha"])

    async with sessionmaker()() as db:
        job = await db.get(CloneJob, target, with_for_update=True)
        project = await db.get(Project, target)
        if job is None or job.status != "pending" or project is None:
            return  # deleted meanwhile; DELETE cleans up
        project.status = "ready"
        job.status, job.error, job.source_sha = "ready", None, sha
        job.finished_at = datetime.now(UTC)
        audit(db, "project.clone", actor_sub=job.sub, project_id=target,
              details={"source": job.source_id, "sourceSha": sha, "orgId": job.org_id, "kind": project.kind,
                       "commit": copy["sha"], "databases": [d.get("name") for d in info.get("databases", [])],
                       "attempts": job.attempts})
        await db.commit()
        log.info("clone ready source=%s target=%s org=%s sub=%s sha=%s", job.source_id, target, job.org_id, job.sub, sha)


def _hash_dev(seed: str) -> str:
    from .tokens import dev_token, hash_token

    return hash_token(dev_token(seed))


def _hash_runtime(pid: str, seed: str) -> str:
    from .tokens import hash_token, runtime_token

    return hash_token(runtime_token(pid, seed))


def _ok(r: httpx.Response, step: str) -> Any:
    """A target agentd answer: 413 is too_large, 422 a tree or schema it cannot take
    (internal), anything else that fails is the copy's storage."""
    if r.status_code < 400:
        return r.json() if r.content else None
    if r.status_code == 413:
        raise CloneFailed("too_large", f"{step} 413")
    if r.status_code == 422:
        raise CloneFailed("internal", f"{step} 422")
    raise CloneFailed("storage_failed", f"{step} {r.status_code}")


async def _source_info(source: Project) -> dict[str, Any]:
    """HEAD and database structure, read under the source's turn lock so no turn's commit
    lands in between. An editor on an image from before the clone API is replaced first
    (never during a turn): the files stay, only the container is new."""
    from .threads import turns

    for attempt in (1, 2):
        async with turns.lock(source.id):
            try:
                async with await agentd(source, timeout=60) as c:
                    r = await c.get("/clone/source")
            except (httpx.HTTPError, OrchestratorError, ApiError) as e:
                raise CloneFailed("internal", f"source: {type(e).__name__}") from e
            if r.status_code == 200:
                return r.json()
            if r.status_code != 404 or attempt == 2 or turns.running_turn(source.id):
                raise CloneFailed("internal", f"source {r.status_code}")
            await _replace_old_editor(source)
    raise CloneFailed("internal", "source")  # not reached


async def _replace_old_editor(source: Project) -> None:
    orch = get_orchestrator()
    current = slot_tag(await orch.image_id(get_settings().dev_image))
    if source.image_tag == current:
        raise CloneFailed("internal", "source 404 on the current image")
    try:
        tag = await orch.replace_dev(source.id, source.container_name or "", source.network_name or "",
                                     source.volume_name or "", source.token_seed or "")
    except OrchestratorError as e:
        raise CloneFailed("internal", f"replace source editor: {type(e).__name__}") from e
    async with sessionmaker()() as db:
        p = await db.get(Project, source.id)
        if p is not None:
            p.image_tag = tag
            audit(db, "project.editor_replaced", actor_sub=None, actor_kind="system", project_id=source.id,
                  details={"image": tag, "reason": "clone"})
            await db.commit()
    source.image_tag = tag
    await _wait_healthy(source, None)


async def _copy_files(source: Project, project: Project, sha: str, info: dict[str, Any]) -> dict[str, Any]:
    """Stream the source's tree at `sha` into the target, counting bytes on the way."""
    limit, sent = max_bytes(), 0
    timeout = httpx.Timeout(600, connect=15)
    async with await agentd(source, timeout=60) as s, await agentd(project, timeout=60) as t:
        s.timeout = t.timeout = timeout
        async with s.stream("POST", "/export", json={"sha": sha, "check": False}) as export:
            if export.status_code != 200:
                raise CloneFailed("internal", f"export {export.status_code}")

            async def body() -> AsyncIterator[bytes]:
                nonlocal sent
                async for chunk in export.aiter_bytes():
                    sent += len(chunk)
                    if sent > limit:
                        raise _TooLarge()
                    yield chunk

            params = {
                "sourceSha": sha,
                "message": f"Kopi af {source.title}"[:200],
                "title": info.get("platformTitles", []),
                "pageTitle": project.title,
            }
            try:
                r = await t.post("/clone/files", params=params, content=body(),
                                 headers={"Content-Type": "application/x-tar"})
            except _TooLarge:
                raise CloneFailed("too_large", f"over {limit} bytes") from None
            except httpx.HTTPError as e:
                if sent > limit:
                    raise CloneFailed("too_large", f"over {limit} bytes") from e
                raise CloneFailed("storage_failed", f"files: {type(e).__name__}") from e
    return _ok(r, "files")


async def _wait_healthy(project: Project, head: str | None) -> None:
    deadline = asyncio.get_running_loop().time() + HEALTH_TIMEOUT
    last = ""
    while asyncio.get_running_loop().time() < deadline:
        try:
            async with await agentd(project, timeout=10) as c:
                r = await c.get("/health")
            if r.status_code == 200 and (head is None or r.json().get("head") == head):
                return
            last = str(r.status_code)
        except (httpx.HTTPError, OrchestratorError, ApiError) as e:
            last = type(e).__name__
        await asyncio.sleep(1)
    raise CloneFailed("storage_failed", f"editor not healthy: {last}")


async def _restart(project: Project, head: str) -> None:
    """Restart the copy's editor so its server starts on the copied code with the empty
    databases (a running process may hold the template's database open), then wait
    until agentd answers with the copy's commit."""
    orch = get_orchestrator()
    try:
        await orch.stop(project.container_name or "")
        await orch.ensure_running(project.container_name or "")
    except OrchestratorError as e:
        raise CloneFailed("storage_failed", f"restart: {type(e).__name__}") from e
    await _wait_healthy(project, head)


async def _fail(target: str, code: str, detail: str) -> None:
    async with sessionmaker()() as db:
        job = await db.get(CloneJob, target)
    log.warning("clone failed source=%s target=%s org=%s sub=%s error=%s detail=%s",
                job.source_id if job else None, target, job.org_id if job else None, job.sub if job else None,
                code, detail)
    try:
        await _remove_target(target, only_cloning=True)
    except Exception:
        log.exception("clone clean-up failed target=%s", target)
    async with sessionmaker()() as db:
        job = await db.get(CloneJob, target, with_for_update=True)
        if job is None or job.status != "pending":
            return
        job.status, job.error, job.finished_at = "failed", code, datetime.now(UTC)
        audit(db, "project.clone.failed", actor_sub=job.sub, actor_kind="system", project_id=target,
              details={"source": job.source_id, "error": code, "orgId": job.org_id, "attempts": job.attempts})
        await db.commit()


async def _remove_target(target: str, only_cloning: bool = False) -> None:
    """The target project and everything it has: containers, volume, network, rows.
    `only_cloning`: leave it if it is not a copy in the making."""
    async with sessionmaker()() as db:
        project = await db.get(Project, target)
        if project is None or (only_cloning and project.status != "cloning"):
            return
        try:
            await get_orchestrator().remove_project(
                target, project.container_name or "", project.volume_name or "", project.network_name or ""
            )
        except Exception as e:  # never keep the row of a half-made copy for a stuck container
            log.warning("could not remove containers of %s: %s", target, type(e).__name__)
        for model in (MembersCache, HostSession, EdgeCode):
            await db.execute(delete(model).where(model.project_id == target))
        await db.delete(project)  # threads and turns go with it (ON DELETE CASCADE)
        await db.commit()


async def recover() -> None:
    """At start-up: jobs a restart interrupted start over (each attempt first removes
    what the previous one left)."""
    async with sessionmaker()() as db:
        pending = (await db.execute(select(CloneJob.target_id).where(CloneJob.status == "pending"))).scalars().all()
    for target in pending:
        log.info("clone resumed after restart target=%s", target)
        start(target)


# --- copies Miira never kept -----------------------------------------------------------------


async def cleanup_once(now: datetime | None = None) -> int:
    """Remove copies older than `clone_orphan_hours` whose file Miira does not know (members
    API 404): Miira never created the file. A copy Miira knows is confirmed and left alone
    from then on. Failed jobs that old are forgotten. Returns how many copies were removed."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=get_settings().clone_orphan_hours)
    async with sessionmaker()() as db:
        jobs = (
            await db.execute(
                select(CloneJob).where(
                    CloneJob.created_at < cutoff, CloneJob.confirmed_at.is_(None), CloneJob.status != "pending"
                )
            )
        ).scalars().all()
    removed = 0
    for job in jobs:
        target = job.target_id
        if job.status == "failed":
            async with sessionmaker()() as db:
                await db.execute(delete(CloneJob).where(CloneJob.target_id == target, CloneJob.status == "failed"))
                await db.commit()
            continue
        try:
            known = await file_known(target)
        except (MiiraError, httpx.HTTPError) as e:
            log.warning("clone clean-up: Miira can't tell about %s: %s", target, type(e).__name__)
            continue
        async with _lock(target), sessionmaker()() as db:
            row = await db.get(CloneJob, target)
            if row is None:
                continue
            if known:
                row.confirmed_at = now
                await db.commit()
                continue
            await _remove_target(target)
            audit(db, "project.clone.expired", actor_sub=None, actor_kind="system", project_id=target,
                  details={"source": row.source_id, "orgId": row.org_id, "createdAt": row.created_at.isoformat()})
            await db.delete(row)
            await db.commit()
            log.info("clone removed, Miira never made its file target=%s source=%s org=%s sub=%s",
                     target, row.source_id, row.org_id, row.sub)
            removed += 1
    return removed


async def cleanup_loop() -> None:
    await asyncio.sleep(CLEANUP_FIRST_DELAY)
    while True:
        try:
            await cleanup_once()
        except Exception:
            log.exception("clone clean-up failed")
        await asyncio.sleep(CLEANUP_INTERVAL)
