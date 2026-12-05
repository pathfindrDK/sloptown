"""The automatic risk assessment shown in Miira's Vibe overview (ops.py, contract §8a.2).

At every publish, `facts_from_tar` reads the exported tree (the same tar `appcheck`
scanned) for what matters to a school: does the app keep its own data, use AI, call
other services, take files, know who the user is. `assess` turns those facts plus who
can open the app (`Project.app_access`, which can change after publishing) into a level
and a short Danish explanation for a school administrator. It is a rule-based reading
of the code, not a review: the summary says so, and lists what it found.

Levels:
- "høj": anyone on the internet can open an app that keeps data, or the code sends the
  visitor's browser to other services (their address goes there; GDPR).
- "mellem": the app keeps data, uses AI, calls other services, takes files, or is open
  beyond the Vibe's members.
- "lav": none of that.
"""

import io
import re
import tarfile
from datetime import datetime
from typing import Any

from .appcheck import JS_EXT, MAX_FILE_BYTES, SKIP_DIRS, SKIP_FILES, strip_js, strip_py

FACTS_VERSION = 1

# Server code writes its own rows (the template only reads members and AI).
PY_WRITES = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE\s+\w+\s+SET|REPLACE\s+INTO)\b", re.I)
PY_AI = re.compile(r"\bai\.(?:chat|stream)\s*\(|\bOpenAI\s*\(|\bchat\.completions\b|\bresponses\.create\b")
JS_AI = re.compile(r"\b(?:ai|vibe)\.(?:chat|stream)\s*\(|\buseAi\w*\s*\(")
PY_SEARCH = re.compile(r"\bsearch\.web\s*\(")
JS_SEARCH = re.compile(r"\buseSearch\s*\(")
PY_HTTP = re.compile(r"\b(?:httpx|requests|aiohttp|urlopen)\b")
UPLOADS = re.compile(r"\bUploadFile\b|type\s*=\s*[\"']file[\"']|\bFormData\s*\(")
IDENTITY = re.compile(r"\b(?:current_user|optional_user|require_role|members\.(?:list|get|sync))\b|\buse(?:Me|Members|CurrentUser)\s*\(")
URL = re.compile(r"""["'`](?:https?:)?//([a-z0-9][a-z0-9.-]*\.[a-z]{2,})(?::\d+)?[/"'`?]""", re.I)

# Names in code that are not services the app talks to.
NOT_SERVICES = re.compile(
    r"(^|\.)(?:w3\.org|schema\.org|example\.(?:com|org|net)|localhost|xmlns\.com|reactjs\.org|react\.dev|"
    r"developer\.mozilla\.org|github\.com|npmjs\.com|python\.org|ogp\.me|purl\.org)$",
    re.I,
)
MAX_HOSTS = 10


def _text(tar: tarfile.TarFile, m: tarfile.TarInfo) -> str | None:
    if not m.isfile() or m.size > MAX_FILE_BYTES:
        return None
    fh = tar.extractfile(m)
    if fh is None:
        return None
    try:
        return fh.read().decode("utf-8")
    except UnicodeDecodeError:
        return None


def facts_from_tar(data: bytes, kind: str = "webapp") -> dict[str, Any]:
    """What the published code does, read from the exported tree (before a "fra bunden"
    site is rearranged for the runtime)."""
    stores = ai = search = server_http = uploads = identity = server = False
    browser_hosts: set[str] = set()
    server_hosts: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for m in tar:
            path = m.name.removeprefix("./")
            if any(f"/{d}" in f"/{path}" for d in SKIP_DIRS) or path.rsplit("/", 1)[-1] in SKIP_FILES:
                continue
            raw = _text(tar, m)
            if raw is None:
                continue
            if path.endswith(".py"):
                if not path.startswith("api/"):
                    continue  # only api/ runs on the server
                server = True
                code = strip_py(raw)
                stores = stores or bool(PY_WRITES.search(raw))
                ai = ai or bool(PY_AI.search(code))
                search = search or bool(PY_SEARCH.search(code))
                server_http = server_http or bool(PY_HTTP.search(code))
                uploads = uploads or bool(UPLOADS.search(code))
                identity = identity or bool(IDENTITY.search(code))
                server_hosts |= {h.lower() for h in URL.findall(raw)}
            elif path.endswith(JS_EXT) or path.endswith((".html", ".htm")):
                code = strip_js(raw) if path.endswith(JS_EXT) else raw
                ai = ai or bool(JS_AI.search(code))
                search = search or bool(JS_SEARCH.search(code))
                uploads = uploads or bool(UPLOADS.search(code))
                identity = identity or bool(IDENTITY.search(code))
                browser_hosts |= {h.lower() for h in URL.findall(raw)}
    keep = lambda hosts: sorted(h for h in hosts if not NOT_SERVICES.search(h))[:MAX_HOSTS]  # noqa: E731
    return {
        "v": FACTS_VERSION,
        "kind": kind,
        "server": server,
        "storesData": stores,
        "ai": ai,
        "webSearch": search,
        "serverCalls": server_http or bool(keep(server_hosts)),
        "serverHosts": keep(server_hosts),
        "browserHosts": keep(browser_hosts),
        "uploads": uploads,
        "identity": identity,
    }


ACCESS_TEXT = {
    "members": "Kun de personer, Vibe'en er delt med i Miira, kan åbne appen.",
    "miira": "Alle med et Miira-login, også fra andre skoler, kan åbne appen.",
    "public": "Alle på internettet kan åbne appen, uden at logge ind.",
}


def assess(facts: dict[str, Any] | None, app_access: str, assessed_at: datetime | None) -> dict[str, Any] | None:
    """`risk` for the ops answer, or None if the app was never assessed."""
    if not facts or assessed_at is None:
        return None
    access = app_access if app_access in ACCESS_TEXT else "members"
    found: list[str] = []
    if facts.get("storesData"):
        found.append("Appen gemmer sine egne data (fx elevernes svar) i sin database på SlopTown.")
    if facts.get("identity"):
        found.append("Appen ved, hvem brugeren er (navn, rolle og klasse fra Miira).")
    if facts.get("ai"):
        found.append("Appen sender tekst til en AI-model gennem SlopTown (tæller på appens AI-budget).")
    if facts.get("webSearch"):
        found.append("Appen søger på nettet gennem SlopTown.")
    if facts.get("uploads"):
        found.append("Brugerne kan sende filer til appen.")
    if facts.get("serverCalls"):
        hosts = ", ".join(f"`{h}`" for h in facts.get("serverHosts") or [])
        found.append(
            "Appens server kalder andre tjenester" + (f" ({hosts})" if hosts else "")
            + ". Kun adresser, SlopTown har godkendt, kan nås."
        )
    browser = facts.get("browserHosts") or []
    if browser:
        found.append(
            "Siden henter fra andre tjenester (" + ", ".join(f"`{h}`" for h in browser)
            + "), så brugerens browser sender sin IP-adresse dertil."
        )

    stores = bool(facts.get("storesData"))
    if (access == "public" and stores) or browser:
        level = "høj"
    elif stores or facts.get("ai") or facts.get("webSearch") or facts.get("uploads") or facts.get("serverCalls") or access != "members":
        level = "mellem"
    else:
        level = "lav"

    lines = [ACCESS_TEXT[access], ""]
    if found:
        lines += [f"- {f}" for f in found]
    else:
        lines.append("- Appen gemmer ingen egne data, bruger ikke AI og kalder ingen andre tjenester.")
    lines += [
        "",
        "*Automatisk vurdering ud fra appens kode ved udgivelse, ikke en manuel gennemgang. "
        "Koden er også tjekket for kendte sikkerhedsfejl (nøgler i koden, eval, SQL bygget af tekst, "
        "shell-kommandoer, skrifttyper fra andre tjenester); en app med fund bliver ikke udgivet.*",
    ]
    return {"level": level, "summary_md": "\n".join(lines), "assessed_at": iso(assessed_at)}


def iso(ts: datetime) -> str:
    """ISO 8601 in UTC with a Z, whole seconds."""
    from datetime import UTC

    return ts.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
