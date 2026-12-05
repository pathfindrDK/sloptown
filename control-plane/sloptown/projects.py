"""Projects (Vibes): list, create (claims a warm-pool container), rename, unpublish, budget, host sessions.

A project's id is the Miira file id. Creation requires a teacher who accepted the
terms and who Miira says owns the file (launch-token `file_role`, or the members API).
"""

import io
import re
import secrets
import tarfile
import zipfile
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from . import budgets, design
from .access import require_project
from .audit import audit
from .auth import ROLES_THAT_CREATE, CurrentPrincipal, Db, Principal
from .config import get_settings
from .containers import agentd, raise_for
from .errors import ApiError
from .events import hub
from .members import MembersUnavailable, get_members, member_by_sub
from .models import EdgeCode, MembersCache, Project
from .orchestrator import get_orchestrator
from .pool import claim
from .terms import terms_accepted
from .tokens import dev_token, hash_token, random_token, runtime_token

router = APIRouter()

PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
EDGE_CODE_TTL = timedelta(minutes=2)
DEFAULT_TITLE = "Ny Vibe"


def host_url(slug: str, preview: bool = False) -> str:
    s = get_settings()
    host = f"preview-{slug}" if preview else slug
    return f"{s.apps_scheme}://{host}.{s.apps_domain}{s.apps_port}"


KINDS = ("webapp", "scratch")


def is_webapp(p: Project) -> bool:
    return p.kind != "scratch"


def require_webapp(p: Project) -> None:
    """Only a webapp has a design system (style and palette). A "fra bunden" project
    is published as its files, with its server if it has api/ (publishing.release), and
    has no design."""
    if not is_webapp(p):
        raise ApiError(409, "not_a_webapp", "Projektet er ikke en webapp og har intet designsystem")


def project_json(p: Project, role: str) -> dict[str, Any]:
    return {
        "id": p.id,
        "title": p.title,
        "kind": p.kind,
        "slug": p.slug,
        "titleState": p.title_state or "set",
        "slugMatchesTitle": slug_matches_title(p),
        "ownerSub": p.owner_sub,
        "myRole": role,
        "status": p.status,
        "previewUrl": host_url(p.slug, preview=True) + "/",
        "appUrl": host_url(p.slug) + "/" if p.published_sha else None,
        "publishedSha": p.published_sha,
        # An administrator stopped the published app (ops.py): it is offline and can't be
        # published again until an administrator starts it.
        "appStopped": p.app_stopped_at is not None,
        "public": (p.app_access or "members") == "public",
        "access": p.app_access or "members",
        "description": p.description,
        "style": p.style,
        "palette": p.palette,
        "createdAt": p.created_at.isoformat() if p.created_at else None,
        "updatedAt": p.updated_at.isoformat() if p.updated_at else None,
    }


# Apps live under Miira's own domain, so a host like `unilogin-log-ind-1a2b3c.apps.miira.dk`
# would look like a real sign-in page. Titles with these words get a neutral host name.
MISLEADING_SLUG_WORDS = frozenset({
    "login", "logind", "signin", "unilogin", "mitid", "nemid", "miira", "hej",
    "password", "adgangskode", "kodeord", "konto", "account", "support", "admin", "sikkerhed", "security",
})


def slug_base(title: str) -> str:
    """The readable part of a host name for `title` (make_slug adds a random suffix)."""
    base = title.lower()
    for a, b in (("æ", "ae"), ("ø", "oe"), ("å", "aa")):
        base = base.replace(a, b)
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:24].strip("-") or "vibe"
    if MISLEADING_SLUG_WORDS & set(base.split("-")) or "log-ind" in base or "sign-in" in base:
        base = "vibe"
    if base.startswith("preview"):
        base = "vibe-" + base
    return base


def make_slug(title: str) -> str:
    return f"{slug_base(title)}-{secrets.token_hex(3)}"


def slug_matches_title(p: Project) -> bool:
    """False once the title has moved on from the one the host name was made from. The
    host never follows a new title by itself: links people were given would break, so
    the owner updates it on purpose (POST /api/projects/{pid}/slug)."""
    return p.slug.rsplit("-", 1)[0] == slug_base(p.title)


def normalize_id(file_id: str) -> str:
    pid = file_id.strip().lower()
    if not PROJECT_ID_RE.match(pid):
        raise ApiError(400, "bad_file_id", "Ugyldigt fil-id")
    return pid


async def _assert_can_create(db: Db, principal: Principal, pid: str) -> None:
    if principal.user.role not in ROLES_THAT_CREATE:
        raise ApiError(403, "teachers_only", "Kun lærere og administratorer kan oprette en Vibe")
    if not terms_accepted(principal.user):
        raise ApiError(403, "terms_required", "Du skal acceptere vilkårene først", version=get_settings().terms_version)
    sess = principal.session
    if sess.file_id is not None:
        if sess.file_id != pid or sess.file_role != "owner":
            raise ApiError(403, "not_owner", "Kun ejeren af filen kan oprette Vibe'en")
        return
    try:
        payload = await get_members(db, pid, force=True)
    except MembersUnavailable:
        raise ApiError(503, "miira_unavailable", "Miira svarer ikke lige nu. Prøv igen om lidt.")
    m = member_by_sub(payload, principal.sub)
    if not m or m.get("role") != "owner":
        raise ApiError(403, "not_owner", "Kun ejeren af filen kan oprette Vibe'en")


def check_design(style: str | None, palette: str | None) -> None:
    if style is not None and style not in design.style_ids():
        raise ApiError(400, "bad_style", "Ukendt designsystem")
    if palette is not None and palette not in design.palette_ids():
        raise ApiError(400, "bad_palette", "Ukendt farvepalet")


async def create_project(
    db: Db, principal: Principal, pid: str, title: str | None, request: Request, kind: str = "webapp",
    style: str | None = None, palette: str | None = None,
) -> Project:
    if kind not in KINDS:
        raise ApiError(400, "bad_kind", "Ukendt projekttype")
    check_design(style, palette)
    if kind == "webapp":
        # Skipping the choice gives Miira's look and a random palette.
        style, palette = style or "miira", palette or design.random_palette()
    else:
        style = palette = None
    await _assert_can_create(db, principal, pid)
    if await db.get(Project, pid) is not None:
        raise ApiError(409, "exists", "Vibe findes allerede")
    slot = await claim(db, pid)
    named = (title or "").strip()[:120].strip()
    title = named or DEFAULT_TITLE
    project = Project(
        id=pid,
        title=title,
        # No name given: the AI names the Vibe after its first turn (naming.py).
        title_state="set" if named else "default",
        kind=kind,
        slug=make_slug(title),
        owner_sub=principal.sub,
        container_name=f"vibe-dev-{pid}",
        volume_name=slot.volume_name,
        network_name=slot.network_name,
        image_tag=slot.image_tag,
        token_seed=slot.token_seed,
        dev_token_hash=hash_token(dev_token(slot.token_seed)),
        runtime_token_hash=hash_token(runtime_token(pid, slot.token_seed)),
        status="ready",
        style=style,
        palette=palette,
    )
    db.add(project)
    audit(db, "project.create", actor_sub=principal.sub, project_id=pid,
          details={"title": title, "kind": kind, "container": slot.container_name, "style": style, "palette": palette},
          request=request)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ApiError(409, "exists", "Vibe findes allerede")
    await db.refresh(project)
    # The warm pool only holds plain webapp containers: lay the chosen design over
    # the claimed one, or convert it to "fra bunden". Its workspace holds nothing
    # but the platform's seed, so nothing is lost. A failure leaves the project in
    # "error" rather than half set up.
    try:
        async with await agentd(project, timeout=60) as client:
            if kind == "scratch":
                raise_for(await client.post("/reset-scratch"), "Start fra bunden")
            else:
                raise_for(await client.post("/design", json={"style": style, "palette": palette, "starter": True}),
                          "Design")
    except Exception:
        project.status = "error"
        await db.commit()
        raise
    from .naming import sync_page_title  # naming imports this module

    await sync_page_title(project)  # a name typed on the start screen goes in the tab too
    return project


@router.get("/api/projects/{pid}/download")
async def download(pid: str, principal: CurrentPrincipal, db: Db, sha: str = "HEAD") -> Response:
    """The project's files at `sha` as a .zip: how a "fra bunden" project leaves
    SlopTown (e.g. an Arduino sketch for the IDE), and a copy of any webapp."""
    project, _ = await require_project(db, principal, pid, "editor")
    async with await agentd(project, timeout=120) as client:
        r = await client.post("/export", json={"sha": sha})
    if r.status_code == 422:
        raise ApiError(422, "locked_files_changed", "Platformens filer er ændret", paths=r.json().get("paths", []))
    if r.status_code >= 400:
        raise_for(r, "Eksport")
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(r.content)) as tar, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for m in tar.getmembers():
            if m.isfile():
                z.writestr(m.name, tar.extractfile(m).read())  # type: ignore[union-attr]
    name = make_slug(project.title).rsplit("-", 1)[0]
    return Response(
        buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}.zip"'},
    )


@router.get("/api/projects")
async def list_projects(principal: CurrentPrincipal, db: Db) -> list[dict[str, Any]]:
    shared_ids = select(MembersCache.project_id).where(
        MembersCache.payload["members"].contains([{"sub": principal.sub}])
    )
    rows = (
        await db.execute(
            select(Project)
            .where(or_(Project.owner_sub == principal.sub, Project.id.in_(shared_ids)))
            .where(Project.status != "cloning")
            .order_by(Project.updated_at.desc())
        )
    ).scalars().all()
    out = []
    for p in rows:
        if p.owner_sub == principal.sub:
            role = "owner"
        else:
            cache = await db.get(MembersCache, p.id)
            m = member_by_sub(cache.payload if cache else {}, principal.sub)
            if not m:
                continue
            role = m["role"]
        out.append(project_json(p, role))
    return out


class CreateBody(BaseModel):
    fileId: str
    title: str | None = None
    kind: Literal["webapp", "scratch"] = "webapp"
    style: str | None = None
    palette: str | None = None


@router.post("/api/projects", status_code=201)
async def post_project(body: CreateBody, principal: CurrentPrincipal, db: Db, request: Request) -> dict[str, Any]:
    project = await create_project(
        db, principal, normalize_id(body.fileId), body.title, request, body.kind, body.style, body.palette
    )
    return project_json(project, "owner")


@router.get("/api/design")
async def get_design(principal: CurrentPrincipal) -> dict[str, Any]:
    """The design systems and palettes a webapp can have (template-design/catalog.json)."""
    return design.catalog()


@router.get("/api/projects/{pid}")
async def get_project(pid: str, principal: CurrentPrincipal, db: Db, request: Request) -> dict[str, Any]:
    pid = normalize_id(pid)
    sess = principal.session
    if await db.get(Project, pid) is None and sess.file_id == pid and sess.file_role == "owner":
        # The owner opening a new Vibe chooses what it is (webapp or "fra bunden")
        # before anything is created; the studio answers with POST /api/projects.
        await _assert_can_create(db, principal, pid)
        raise ApiError(404, "not_started", "Vælg hvad du vil bygge", canStart=True)
    project, role = await require_project(db, principal, pid)
    from .publishing import pending_fix  # publishing imports this module

    return {**project_json(project, role), "publishPending": await pending_fix(db, pid) is not None}


AppAccess = Literal["members", "miira", "public"]


class PatchBody(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    # Who opens the published app: "members" < "miira" < "public". `public` is the older
    # two-way switch (true = "public", false = "members"); `access` wins when both come.
    access: AppAccess | None = None
    public: bool | None = None
    style: str | None = None
    palette: str | None = None


@router.patch("/api/projects/{pid}")
async def patch_project(pid: str, body: PatchBody, principal: CurrentPrincipal, db: Db, request: Request) -> dict[str, Any]:
    project, role = await require_project(db, principal, pid, "editor")
    access = body.access or (None if body.public is None else ("public" if body.public else "members"))
    if access is not None and role != "owner":
        raise ApiError(403, "owner_only", "Kun ejeren kan ændre, hvem der kan åbne appen")
    if body.title is not None:
        old = project.title
        project.title = body.title.strip()
        # A person's title (or the studio confirming it mirrored the AI's to Miira): the
        # AI never renames it again. The host name stays (slug_matches_title).
        project.title_state = "set"
        if project.title != old:
            audit(db, "project.rename", actor_sub=principal.sub, project_id=pid, details={"from": old, "to": project.title}, request=request)
    if body.description is not None and body.description.strip() != project.description:
        project.description = body.description.strip()
        audit(db, "project.describe", actor_sub=principal.sub, project_id=pid, details={"length": len(project.description)}, request=request)
    if access is not None and access != project.app_access:
        old_access = project.app_access
        project.app_access = access
        project.public = access == "public"
        if project.risk_facts is not None:
            project.risk_assessed_at = datetime.now(UTC)  # the risk level depends on who can open it
        audit(db, "project.visibility", actor_sub=principal.sub, project_id=pid,
              details={"from": old_access, "access": access, "public": project.public}, request=request)
    if (body.style is not None and body.style != project.style) or (
        body.palette is not None and body.palette != project.palette
    ):
        await change_design(db, project, principal, request, body.style, body.palette)
    await db.commit()
    await db.refresh(project)
    if body.title is not None:
        await sync_title_now(project)
    return project_json(project, role)


async def sync_title_now(project: Project) -> dict | None:
    """The page title, now, unless a turn is running: that turn's end does it then."""
    from .naming import sync_page_title  # naming imports this module
    from .threads import turns

    async with turns.lock(project.id):
        if turns.running_turn(project.id):
            return None
        return await sync_page_title(project)


async def change_design(
    db: Db, project: Project, principal: Principal, request: Request, style: str | None, palette: str | None
) -> None:
    """Write the new design files into the Vibe (agentd commits them as the
    platform). A new style changes only DESIGN.md and design.css: the studio asks
    the AI to rebuild the UI with it, so that is a normal, budgeted turn."""
    from .threads import turns

    require_webapp(project)
    check_design(style, palette)
    async with turns.lock(project.id):
        if turns.running_turn(project.id):
            raise ApiError(409, "turn_running", "Vent til AI'en er færdig, før du skifter design")
        async with await agentd(project, timeout=60) as client:
            out = raise_for(await client.post("/design", json={"style": style, "palette": palette}), "Design")
    before = {"style": project.style, "palette": project.palette}
    project.style, project.palette = out["style"], out["palette"]
    audit(db, "project.design", actor_sub=principal.sub, project_id=project.id,
          details={"from": before, "to": {"style": project.style, "palette": project.palette}, "commit": out.get("sha")},
          request=request)
    hub.publish(f"project:{project.id}", "files.changed", {"paths": out.get("files", [])})


@router.post("/api/projects/{pid}/slug")
async def update_slug(pid: str, principal: CurrentPrincipal, db: Db, request: Request) -> dict[str, Any]:
    """Give the Vibe a host name made from its current title (owner only; the studio
    confirms first). The old `<slug>` and `preview-<slug>` hosts stop answering at once:
    no redirect, so a name the teacher wanted gone (a pupil's name, a wrong subject) is
    gone. Nothing else moves: containers are addressed by project id, host cookies are
    host-only (the new host signs people in again through /auth/app-login), the edge's
    on-demand certificate for the new host is vouched for by /edge/tls-ask, and Miira's
    own links open the app through app-session, which uses the new host."""
    project, role = await require_project(db, principal, pid, "owner")
    if slug_matches_title(project):
        raise ApiError(409, "slug_matches", "Adressen passer allerede til navnet")
    from .publishing import pending_fix  # publishing imports this module

    if await pending_fix(db, pid) is not None:
        raise ApiError(409, "publish_pending", "Vent til udgivelsen er færdig")
    old = project.slug
    project.slug = make_slug(project.title)
    audit(db, "project.slug", actor_sub=principal.sub, project_id=pid,
          details={"from": old, "to": project.slug, "published": project.published_sha is not None}, request=request)
    await db.commit()
    await db.refresh(project)
    out = project_json(project, role)
    hub.publish(f"project:{pid}", "project.updated",
                {k: out[k] for k in ("slug", "slugMatchesTitle", "previewUrl", "appUrl")})
    return out


# Publishing (export, the pre-publish check, release) lives in publishing.py.


@router.post("/api/projects/{pid}/unpublish")
async def unpublish(pid: str, principal: CurrentPrincipal, db: Db, request: Request) -> dict[str, Any]:
    project, _ = await require_project(db, principal, pid, "editor")
    await get_orchestrator().unpublish(pid)
    old = project.published_sha
    project.published_sha = None
    project.published_at = None
    audit(db, "project.unpublish", actor_sub=principal.sub, project_id=pid, details={"sha": old}, request=request)
    await db.commit()
    hub.publish(f"project:{pid}", "project.published", {"publishedSha": None, "url": None})
    return {"ok": True}


@router.get("/api/projects/{pid}/budget")
async def project_budget(pid: str, principal: CurrentPrincipal, db: Db) -> dict[str, Any]:
    await require_project(db, principal, pid)
    return await budgets.budget_status(db, pid, principal.sub)


async def mint_edge_code(db: Db, project: Project, sub: str, kind: str, view_as: str | None = None) -> str:
    code = random_token(24)
    db.add(
        EdgeCode(
            code_hash=hash_token(code),
            project_id=project.id,
            sub=sub,
            kind=kind,
            view_as=view_as,
            expires_at=datetime.now(UTC) + EDGE_CODE_TTL,
        )
    )
    await db.commit()
    return code


class PreviewSessionBody(BaseModel):
    viewAs: Literal["owner", "editor", "viewer"] | None = None


@router.post("/api/projects/{pid}/preview-session")
async def preview_session(
    pid: str, principal: CurrentPrincipal, db: Db, body: PreviewSessionBody | None = None
) -> dict[str, Any]:
    """One-time URL for the preview host (a "fra bunden" project's too). `viewAs` (dev
    only, webapps only) is bound to the code and set as a cookie."""
    project, _ = await require_project(db, principal, pid, "editor")
    view_as = body.viewAs if body and get_settings().dev_mode and is_webapp(project) else None
    code = await mint_edge_code(db, project, principal.sub, "preview", view_as)
    url = f"{host_url(project.slug, preview=True)}/_vibe/session?code={code}&next=/"
    return {"url": url + (f"&viewAs={view_as}" if view_as else "")}


@router.post("/api/projects/{pid}/app-session")
async def app_session(pid: str, principal: CurrentPrincipal, db: Db) -> dict[str, Any]:
    project, _ = await require_project(db, principal, pid)
    if not project.published_sha:
        raise ApiError(409, "not_published", "Vibe er ikke udgivet endnu")
    code = await mint_edge_code(db, project, principal.sub, "app")
    return {"url": f"{host_url(project.slug)}/_vibe/session?code={code}&next=/"}
