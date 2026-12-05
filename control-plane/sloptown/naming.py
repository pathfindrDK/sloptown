"""The AI names a new Vibe after its first turn.

A Vibe started without a name is "Ny Vibe" (`Project.title_state == "default"`). When
its first turn has finished, the small model gives it a short name from what the
teacher asked for. Once only: the name is written only while the state is still
"default" (checked again under a row lock, so a title the teacher typed meanwhile
wins), and it becomes "ai". The studio then mirrors it to Miira's file name
(`drive:title`) and marks it "set" with a PATCH. The host name (slug) does not follow;
the owner updates it on purpose (projects.update_slug).

The call goes through the egress like the agent's own, with the project's dev token,
so it is metered on the build budget (the turn's author, or the owner) and refused
when that is used up. Any failure leaves the title alone and the state "default": the
next finished turn tries again.
"""

import logging
import re

import httpx
from sqlalchemy import select

from .audit import audit
from .config import get_settings
from .containers import agentd
from .db import sessionmaker
from .events import hub
from .models import Project
from .projects import slug_matches_title
from .tokens import dev_token

log = logging.getLogger(__name__)

TITLE_MAX = 60
PROMPT_MAX = 2000
TIMEOUT = 30.0

SYSTEM_PROMPT = (
    "Du giver en lærers app et navn ud fra det, læreren har bedt en AI om at bygge. "
    "Svar kun med navnet: 1-4 ord, højst 40 tegn, på samme sprog som beskrivelsen, "
    "med stort begyndelsesbogstav, uden anførselstegn og uden punktum. "
    "Navnet siger, hvad appen er (fx \"Brøkquiz\" eller \"Ugeplan for 4.b\"), ikke at den er en app."
)


def clean_title(raw: str) -> str | None:
    """The model's answer as a title: its first line, no quotes, markup or end
    punctuation, at most TITLE_MAX characters (cut at a word). None if nothing is left."""
    line = next((ln for ln in raw.strip().splitlines() if ln.strip()), "")
    line = re.sub(r"^(navn|name|titel|title)\s*:\s*", "", line.strip(), flags=re.I)
    line = line.strip(" \t*#_`\"'“”„«»‘’").rstrip(" .!:;,")
    line = re.sub(r"\s+", " ", line)
    if len(line) > TITLE_MAX:
        line = line[:TITLE_MAX].rsplit(" ", 1)[0] if " " in line[:TITLE_MAX] else line[:TITLE_MAX]
    return line or None


async def suggest_title(token_seed: str, prompt: str) -> str | None:
    s = get_settings()
    url = s.egress_url_for_containers.rstrip("/") + "/v1/chat/completions"
    body = {
        "model": s.agent_small_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt[:PROMPT_MAX]},
        ],
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(url, json=body, headers={"Authorization": f"Bearer {dev_token(token_seed)}"})
    if r.status_code >= 400:
        log.info("naming: egress answered %s", r.status_code)
        return None
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return clean_title(content) if isinstance(content, str) else None


async def sync_page_title(project: Project) -> dict | None:
    """Make the app's <title> (the browser tab) follow the Vibe's title: agentd
    `POST /title` rewrites it and commits that one file as the platform, but only while
    it is still the template's "Min Vibe" or a title the platform wrote before. Call it
    only when no turn is running (or from the turn itself, at its end). Never raises:
    an older agentd without the route (404), or any failure, just leaves the page."""
    if project.title_state == "default" or not project.token_seed:
        return None  # "Ny Vibe" waits for the AI's name; the template's title stays meanwhile
    try:
        async with await agentd(project, timeout=30) as client:
            r = await client.post("/title", json={"title": project.title})
        if r.status_code >= 400:
            if r.status_code != 404:
                log.info("page title for %s: agentd answered %s", project.id, r.status_code)
            return None
        out = r.json()
    except Exception as e:  # noqa: BLE001 - the title is cosmetic; never fail the caller
        log.info("page title for %s: %s", project.id, e)
        return None
    if out.get("changed"):
        hub.publish(f"project:{project.id}", "files.changed", {"paths": out.get("files") or [out.get("path")]})
    return out


async def name_after_turn(pid: str, prompt: str) -> str | None:
    """Name the Vibe from the first prompt if nobody has named it yet. Returns the new title."""
    if not prompt.strip():
        return None
    async with sessionmaker()() as db:
        project = await db.get(Project, pid)
        if project is None or project.title_state != "default" or not project.token_seed:
            return None
        seed = project.token_seed
    try:
        title = await suggest_title(seed, prompt)
    except httpx.HTTPError as e:
        log.info("naming: %s", e)
        return None
    if not title:
        return None
    async with sessionmaker()() as db:
        q = select(Project).where(Project.id == pid).with_for_update()
        project = (await db.execute(q)).scalar_one_or_none()
        if project is None or project.title_state != "default":
            return None  # someone named it while the model thought
        old = project.title
        project.title, project.title_state = title, "ai"
        audit(db, "project.rename", actor_sub=None, actor_kind="system", project_id=pid,
              details={"from": old, "to": title, "by": "ai"})
        await db.commit()
        await db.refresh(project)
        matches = slug_matches_title(project)
    hub.publish(f"project:{pid}", "project.updated", {"title": title, "titleState": "ai", "slugMatchesTitle": matches})
    return title
