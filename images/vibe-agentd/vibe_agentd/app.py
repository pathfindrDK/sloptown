"""vibe-agentd: file, git and event helper inside vibe-dev.

Only the control plane calls it (bearer VIBE_PROJECT_TOKEN). See the
"vibe-agentd" section in docs/internal-api.md.
"""

import asyncio
import fnmatch
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi import Path as FastAPIPath
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

WORKSPACE = Path(os.environ.get("VIBE_WORKSPACE", "/workspace"))
TOKEN = os.environ.get("VIBE_PROJECT_TOKEN", "")
POLL_SECONDS = float(os.environ.get("VIBE_AGENTD_POLL", "1.0"))
# Platform copies of the locked files, and sha256 hashes of older platform
# versions that may still be published (see images/AGENTS.md).
PLATFORM_DIR = Path(os.environ.get("VIBE_PLATFORM_DIR", "/opt/template"))
PLATFORM_ALLOWLIST = Path(os.environ.get("VIBE_PLATFORM_ALLOWLIST", "/opt/vibe/platform-allowlist.txt"))
PLATFORM_FILES = ["AGENTS.md", "web/package.json", "web/package-lock.json", "web/vite.config.ts",
                  "api/requirements.lock"]
# A "fra bunden" project: no web app, only AGENTS.md is the platform's. The kind
# lives in an untracked marker the entrypoint and the supervisor read too.
SCRATCH_DIR = Path(os.environ.get("VIBE_SCRATCH_DIR", "/opt/template-scratch"))
KIND_FILE = ".vibe-kind"
RESET_SETTLE_SECONDS = float(os.environ.get("VIBE_RESET_SETTLE", "2.0"))  # > two supervisor ticks
# The design system ("style") and colour palette of a webapp: catalog, per-style
# files and generated palettes from template-design/. The choice lives in an
# untracked marker "<style> <palette>" that the entrypoint reads too. No marker
# means an older Vibe with no design files (Miira look via theme.css).
DESIGN_DIR = Path(os.environ.get("VIBE_DESIGN_DIR", "/opt/template-design"))
DESIGN_FILE = ".vibe-design"
DESIGN_TARGETS = {"DESIGN.md": "DESIGN.md", "design.css": "web/src/design.css"}  # style dir -> workspace
PALETTE_TARGET = "web/src/palette.css"
STARTER_FILES = ["web/src/main.tsx", "web/src/App.tsx", "web/src/styles.css"]
EXCLUDE = ("# managed by vibe-dev\n.data/\n.opencode/\n.uploads/\n.vibe-kind\n.vibe-design\n"
           "node_modules\nweb/dist/\n__pycache__/\n")

HIDDEN = [".git", ".git/**", "node_modules", "node_modules/**", "*/node_modules", "*/node_modules/**",
          ".opencode", ".opencode/**", ".data", ".data/**", ".uploads", ".uploads/**", "web/dist", "web/dist/**", KIND_FILE,
          DESIGN_FILE, "**/__pycache__", "**/__pycache__/**"]
LOCKED = ["AGENTS.md", "web/package.json", "web/package-lock.json", "web/vite.config.ts",
          "api/requirements.lock", "DESIGN.md", "web/src/design.css", "web/src/palette.css",
          ".opencode/**", ".data/**"]

LANGUAGES = {
    ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "jsx", ".mjs": "javascript",
    ".py": "python", ".json": "json", ".css": "css", ".html": "html", ".md": "markdown",
    ".toml": "toml", ".yaml": "yaml", ".yml": "yaml", ".sql": "sql", ".svg": "xml", ".txt": "text",
}

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Vibe", "GIT_AUTHOR_EMAIL": "vibe@sloptown.invalid",
    "GIT_COMMITTER_NAME": "SlopTown", "GIT_COMMITTER_EMAIL": "vibe@sloptown.invalid",
    "GIT_TERMINAL_PROMPT": "0",
}

app = FastAPI(title="vibe-agentd")


def _match(path: str, patterns: list[str]) -> bool:
    # fnmatch's "*" also matches "/", so "x/**" covers the whole subtree.
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def is_hidden(path: str) -> bool:
    return _match(path, HIDDEN) or any(
        _match("/".join(path.split("/")[: i + 1]), HIDDEN) for i in range(path.count("/"))
    )


def is_locked(path: str) -> bool:
    return _match(path, LOCKED)


def auth(authorization: str = Header(default="")) -> None:
    if not TOKEN:
        return  # unconfigured (tests, local poking); the container always sets it
    if not hmac.compare_digest(authorization, f"Bearer {TOKEN}"):
        raise HTTPException(401, "unauthorized")


def git(*args: str, input: bytes | None = None, check: bool = True) -> bytes:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], cwd=WORKSPACE, input=input,
        capture_output=True, env={**os.environ, **GIT_ENV},
    )
    if check and proc.returncode != 0:
        raise HTTPException(500, f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def safe_path(path: str) -> str:
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise HTTPException(400, "bad path")
    norm = str(p)
    if is_hidden(norm):
        raise HTTPException(404, "not found")
    return norm


def resolve_sha(sha: str) -> str:
    out = git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False).decode().strip()
    if not out:
        raise HTTPException(404, "unknown sha")
    return out


def has_head() -> bool:
    return bool(git("rev-parse", "--verify", "--quiet", "HEAD", check=False).strip())


def changed_paths() -> set[str]:
    """Uncommitted changes plus whatever the last commit touched, if it was an AI turn.

    The template seed commit and platform updates carry no Vibe-Thread trailer;
    they would otherwise mark every file in a fresh project as changed.
    """
    out = set()
    for line in git("status", "--porcelain=v1", "-z", "--untracked-files=all").decode().split("\0"):
        if len(line) > 3:
            out.add(line[3:])
    if has_head() and "Vibe-Thread:" in git("log", "-1", "--format=%(trailers:only)", "HEAD").decode():
        out |= set(filter(None, git("show", "--name-only", "--format=", "-z", "HEAD").decode().split("\0")))
    return out


def walk() -> list[tuple[str, int, float]]:
    files = []
    for root, dirs, names in os.walk(WORKSPACE):
        rel_root = os.path.relpath(root, WORKSPACE)
        rel_root = "" if rel_root == "." else rel_root + "/"
        dirs[:] = [d for d in dirs if not is_hidden(rel_root + d)]
        for n in names:
            rel = rel_root + n
            if is_hidden(rel):
                continue
            try:
                st = os.lstat(os.path.join(root, n))
            except FileNotFoundError:
                continue
            files.append((rel, st.st_size, st.st_mtime))
    return sorted(files)


def parse_trailers(body: str) -> dict[str, str]:
    out = {}
    for line in body.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            if k.startswith("Vibe-"):
                out[k.strip()] = v.strip()
    return out


@app.get("/health")
def health() -> dict:
    return {"ok": True, "head": git("rev-parse", "HEAD", check=False).decode().strip() or None}


@app.get("/files", dependencies=[Depends(auth)])
def list_files() -> dict:
    changed = changed_paths()
    return {"files": [
        {"path": p, "size": s, "locked": is_locked(p), "changed": p in changed} for p, s, _ in walk()
    ]}


@app.get("/files/{path:path}", dependencies=[Depends(auth)])
def read_file(path: str, sha: str | None = None) -> dict:
    path = safe_path(path)
    if sha:
        proc = subprocess.run(["git", "show", f"{resolve_sha(sha)}:{path}"], cwd=WORKSPACE, capture_output=True)
        if proc.returncode != 0:
            raise HTTPException(404, "not found")
        data = proc.stdout
    else:
        f = WORKSPACE / path
        if not f.is_file():
            raise HTTPException(404, "not found")
        data = f.read_bytes()
    if b"\0" in data[:8000]:
        content, language = None, "binary"
    else:
        content, language = data.decode("utf-8", errors="replace"), LANGUAGES.get(Path(path).suffix, "text")
    return {"path": path, "content": content, "locked": is_locked(path), "language": language}


# Media the studio previews (images, audio, video, PDF). Anything else is text, read
# through /files, or has no preview.
RAW_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".svg": "image/svg+xml", ".ico": "image/x-icon",
    ".bmp": "image/bmp", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".m4a": "audio/mp4", ".flac": "audio/flac", ".mp4": "video/mp4",
    ".webm": "video/webm", ".ogv": "video/ogg", ".mov": "video/quicktime", ".pdf": "application/pdf",
}
RAW_MAX = 50 * 1024 * 1024


@app.get("/raw/{path:path}", dependencies=[Depends(auth)])
def read_raw(path: str, sha: str | None = None) -> Response:
    """A media file's bytes (RAW_TYPES) for the studio's file preview; 415 for other types."""
    path = safe_path(path)
    media = RAW_TYPES.get(Path(path).suffix.lower())
    if media is None:
        raise HTTPException(415, "no preview for this type")
    if sha:
        proc = subprocess.run(["git", "show", f"{resolve_sha(sha)}:{path}"], cwd=WORKSPACE, capture_output=True)
        if proc.returncode != 0:
            raise HTTPException(404, "not found")
        data = proc.stdout
    else:
        f = WORKSPACE / path
        # A symlink the agent made must not reach outside the workspace.
        if not f.is_file() or not f.resolve().is_relative_to(WORKSPACE.resolve()):
            raise HTTPException(404, "not found")
        if f.stat().st_size > RAW_MAX:
            raise HTTPException(413, "too large to preview")
        data = f.read_bytes()
    if len(data) > RAW_MAX:
        raise HTTPException(413, "too large to preview")
    return Response(data, media_type=media)


SEP = "\x1e"


def commit_info(sha: str) -> dict:
    raw = git("show", "-s", f"--format=%H{SEP}%s{SEP}%an{SEP}%aI{SEP}%B", sha).decode()
    full, subject, author, date, body = raw.split(SEP, 4)
    trailers = parse_trailers(body)
    files = list(filter(None, git("show", "--name-only", "--format=", "-z", full).decode().split("\0")))
    return {
        "sha": full, "message": subject, "authorName": trailers.get("Vibe-Author", author),
        "threadId": trailers.get("Vibe-Thread"), "threadTitle": None, "createdAt": date,
        "files": [f for f in files if not is_hidden(f)],
    }


@app.get("/history", dependencies=[Depends(auth)])
def history(limit: int = 200) -> dict:
    if not has_head():
        return {"commits": []}
    shas = git("rev-list", f"--max-count={limit}", "HEAD").decode().split()
    return {"commits": [commit_info(s) for s in shas]}


STATUS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied", "T": "modified"}


@app.get("/diff/{sha}", dependencies=[Depends(auth)])
def diff(sha: str) -> dict:
    sha = resolve_sha(sha)
    parent = git("rev-parse", "--verify", "--quiet", f"{sha}^", check=False).decode().strip()
    base = parent or git("hash-object", "-t", "tree", "/dev/null").decode().strip()
    files = []
    parts = git("diff", "--name-status", "-z", base, sha).decode().split("\0")
    i = 0
    while i < len(parts) and parts[i]:
        code = parts[i][0]
        if code in "RC":
            path = parts[i + 2]
            i += 3
        else:
            path = parts[i + 1]
            i += 2
        if is_hidden(path):
            continue
        patch = git("diff", base, sha, "--", path).decode(errors="replace")
        files.append({"path": path, "status": STATUS.get(code, "modified"), "patch": patch})
    return {"sha": sha, "files": files}


class CommitIn(BaseModel):
    message: str
    trailers: dict[str, str] = {}


def _commit(message: str, trailers: dict[str, str]) -> dict | None:
    git("add", "-A")
    if has_head() and not git("diff", "--cached", "--name-only").strip():
        return None
    msg = message.strip() or "Ændringer"
    if trailers:
        msg += "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
    git("commit", "-q", "--allow-empty-message", "-F", "-", input=msg.encode())
    return commit_info("HEAD")


@app.post("/commit", dependencies=[Depends(auth)])
def commit(body: CommitIn) -> dict:
    c = _commit(body.message, body.trailers)
    return c if c else {"sha": None, "files": []}


class RestoreIn(BaseModel):
    sha: str
    message: str = ""
    trailers: dict[str, str] = {}


@app.post("/restore", dependencies=[Depends(auth)])
def restore(body: RestoreIn) -> dict:
    sha = resolve_sha(body.sha)
    # Commit stray edits first so restore never destroys work silently.
    _commit("Ugemte ændringer før gendannelse", body.trailers)
    git("read-tree", "-u", "--reset", sha)
    msg = body.message or f"Gendan version {sha[:7]}"
    c = _commit(msg, {**body.trailers, "Vibe-Restored-From": sha})
    return c or commit_info("HEAD")


class ExportIn(BaseModel):
    sha: str
    # False: the tree as committed, platform files unchecked (a copy replaces them anyway).
    check: bool = True


def _allowlist() -> set[str]:
    """Lines "<sha256>  <path>" of accepted older platform-file versions."""
    try:
        lines = PLATFORM_ALLOWLIST.read_text().splitlines()
    except FileNotFoundError:
        return set()
    return {" ".join(line.split()[:2]) for line in lines if line.strip() and not line.startswith("#")}


def kind() -> str:
    try:
        return "scratch" if (WORKSPACE / KIND_FILE).read_text().strip() == "scratch" else "webapp"
    except OSError:
        return "webapp"


def platform_sources() -> dict[str, Path]:
    """Workspace path -> the platform's copy, for every platform-owned file of this project."""
    if kind() == "scratch":
        return {"AGENTS.md": SCRATCH_DIR / "AGENTS.md"}
    out = {path: PLATFORM_DIR / path for path in PLATFORM_FILES}
    if d := design():
        style, palette = d
        out |= {target: DESIGN_DIR / "styles" / style / name for name, target in DESIGN_TARGETS.items()}
        out[PALETTE_TARGET] = DESIGN_DIR / "palettes" / f"{palette}.css"
    return out


def locked_violations(sha: str) -> list[str]:
    """Platform-owned files whose content at `sha` is neither the platform copy nor allowlisted."""
    allowed = _allowlist()
    bad = []
    for path, platform in platform_sources().items():
        expected = platform.read_bytes() if platform.is_file() else None
        proc = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=WORKSPACE, capture_output=True)
        actual = proc.stdout if proc.returncode == 0 else None
        if actual == expected:
            continue
        if actual is not None and f"{hashlib.sha256(actual).hexdigest()} {path}" in allowed:
            continue
        bad.append(path)
    return bad


@app.post("/export", dependencies=[Depends(auth)], response_model=None)
def export(body: ExportIn) -> StreamingResponse | JSONResponse:
    sha = resolve_sha(body.sha)
    if body.check and (bad := locked_violations(sha)):
        return JSONResponse({"paths": bad}, status_code=422)
    proc = subprocess.Popen(["git", "archive", "--format=tar", sha], cwd=WORKSPACE, stdout=subprocess.PIPE)

    def gen():
        assert proc.stdout
        while chunk := proc.stdout.read(65536):
            yield chunk
        proc.wait()

    return StreamingResponse(gen(), media_type="application/x-tar", headers={"X-Vibe-Sha": sha})


def catalog() -> dict:
    return json.loads((DESIGN_DIR / "catalog.json").read_text())


def design() -> tuple[str, str] | None:
    """(style, palette) from the marker, if it names ones the catalog knows."""
    try:
        style, palette = (WORKSPACE / DESIGN_FILE).read_text().split()[:2]
    except (OSError, ValueError):
        return None
    c = catalog()
    if style in {s["id"] for s in c["styles"]} and palette in {p["id"] for p in c["palettes"]}:
        return style, palette
    return None


def only_platform_commits() -> bool:
    """True while nobody but the platform has changed the workspace (every commit
    carries `Vibe-Author: SlopTown` and nothing is uncommitted). A copy's first
    commit ("Kopi af …", `Vibe-Copy-Of`) is the platform's, but holds the work."""
    if has_head():
        for sha in git("rev-list", "HEAD").decode().split():
            trailers = git("log", "-1", "--format=%(trailers:only)", sha).decode()
            if "Vibe-Author: SlopTown" not in trailers or "Vibe-Copy-Of:" in trailers:
                return False
    return not git("status", "--porcelain").strip()


def write_platform_file(path: str, data: bytes) -> None:
    target = WORKSPACE / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)  # read-only copies: replace, don't open for writing
    target.write_bytes(data)
    os.chmod(target, 0o444)


def ensure_design_imports(main: Path) -> None:
    """An older Miira-look Vibe getting its first palette: its main.tsx predates
    palette.css and design.css, so import them before the app's own styles."""
    if not main.is_file():
        return
    text = main.read_text()
    missing = [f'import "./{n}";\n' for n in ("palette.css", "design.css") if f'"./{n}"' not in text]
    if not missing:
        return
    anchor = 'import "./styles.css";'
    i = text.find(anchor)
    i = i if i >= 0 else 0
    main.write_text(text[:i] + "".join(missing) + text[i:])


class DesignIn(BaseModel):
    style: str | None = None
    palette: str | None = None
    # Also lay the style's starter files over the template: only for a project
    # nobody has worked on yet (right after it is created).
    starter: bool = False


@app.get("/design", dependencies=[Depends(auth)])
def get_design() -> dict:
    d = design()
    return {"style": d[0], "palette": d[1]} if d else {"style": None, "palette": None}


@app.post("/design", dependencies=[Depends(auth)])
def set_design(body: DesignIn) -> dict:
    """Set the design system and/or palette: write the platform's design files and
    the marker, and commit as the platform. Never touches the agent's code, except
    the starter files (`starter`, fresh projects only) and adding the palette
    imports to an older Vibe's main.tsx."""
    if kind() == "scratch":
        raise HTTPException(409, "a scratch project has no design")
    c = catalog()
    styles = {s["id"]: s for s in c["styles"]}
    palettes = {p["id"]: p for p in c["palettes"]}
    current = design()
    style = body.style or (current[0] if current else "miira")
    palette = body.palette or (current[1] if current else "miira")
    if style not in styles or palette not in palettes:
        raise HTTPException(400, "unknown style or palette")
    if body.starter and not only_platform_commits():
        raise HTTPException(409, "project already has work")
    if body.starter:
        for path in STARTER_FILES:
            src = DESIGN_DIR / "styles" / style / path
            if src.is_file():
                (WORKSPACE / path).parent.mkdir(parents=True, exist_ok=True)
                (WORKSPACE / path).write_bytes(src.read_bytes())
    elif current is None:
        ensure_design_imports(WORKSPACE / "web" / "src" / "main.tsx")
    (WORKSPACE / DESIGN_FILE).write_text(f"{style} {palette}\n")
    for path, src in platform_sources().items():
        if path in (PALETTE_TARGET, *DESIGN_TARGETS.values()):
            write_platform_file(path, src.read_bytes())
    s_name, p_name = styles[style]["name"]["da"], palettes[palette]["name"]["da"]
    themed = styles[style].get("palette", True)  # "none": the teacher describes the look
    if body.starter:
        msg = f"Start med {s_name} og farverne {p_name}" if themed else "Start uden tema"
    elif current and current[0] == style:
        msg = f"Farver: {p_name}"
    else:
        msg = f"Design: {s_name} med farverne {p_name}" if themed else "Design: intet tema"
    commit = _commit(msg, {"Vibe-Author": "SlopTown"})
    return {"style": style, "palette": palette, **(commit or commit_info("HEAD"))}


# The page title (the browser tab) follows the Vibe's title. The templates ship "Min
# Vibe" (template/web/index.html) and "Mit projekt" (template-scratch/index.html); every
# title the platform writes is recorded as a `Vibe-Title` trailer, so the next one may
# replace it. Any other <title> was chosen by the agent or the teacher.
TEMPLATE_TITLES = {"Min Vibe", "Mit projekt"}
TITLE_TAG = re.compile(r"(<title[^>]*>)(.*?)(</title\s*>)", re.I | re.S)


def page_path() -> str:
    return "index.html" if kind() == "scratch" else "web/index.html"


def platform_titles() -> set[str]:
    if not has_head():
        return set()
    out = git("log", "--grep=^Vibe-Title: ", "--format=%(trailers:key=Vibe-Title,valueonly)", check=False)
    return {line.strip() for line in out.decode("utf-8", "replace").splitlines() if line.strip()}


def retitle_page(title: str, platform: set[str]) -> str | None:
    """Write `title` into the page's <title> (no commit) if the page has the template's
    title or one in `platform`. None when written, else why not."""
    target = WORKSPACE / page_path()
    if not title or not target.is_file() or target.is_symlink():
        return "no_page"
    text = target.read_text(encoding="utf-8", errors="replace")
    m = TITLE_TAG.search(text)
    if m is None:
        return "no_title"
    current = " ".join(html.unescape(m.group(2)).split())
    if current == title:
        return "same"
    if current not in TEMPLATE_TITLES | platform:
        return "custom"
    target.write_text(text[: m.start(2)] + html.escape(title, quote=False) + text[m.end(2) :], encoding="utf-8")
    return None


class TitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)


@app.post("/title", dependencies=[Depends(auth)])
def set_title(body: TitleIn) -> dict:
    """Put the Vibe's title in its page's <title> and commit that one file as the
    platform, but only while the page still has the template's title or one the
    platform wrote. Never commits anything else."""
    title = " ".join(body.title.split())
    path = page_path()
    if reason := retitle_page(title, platform_titles()):
        return {"changed": False, "reason": reason, "sha": None}
    msg = f"Titel: {title}\n\nVibe-Author: SlopTown\nVibe-Title: {title}"
    git("add", "--", path)
    git("commit", "-q", "-F", "-", "--", path, input=msg.encode())
    parent = git("rev-parse", "HEAD^").decode().strip()
    return {"changed": True, "path": path, "parent": parent, **commit_info("HEAD")}


@app.get("/kind", dependencies=[Depends(auth)])
def get_kind() -> dict:
    return {"kind": kind()}


@app.post("/reset-scratch", dependencies=[Depends(auth)])
def reset_scratch() -> dict:
    """Turn a freshly claimed webapp workspace into an empty "fra bunden" project.

    Only while nobody but the platform has committed (every commit carries
    `Vibe-Author: SlopTown`), so it can never throw a teacher's work away. The
    history starts over, because a scratch project has nothing to do with the
    template it was pre-warmed with. Idempotent.
    """
    if kind() == "scratch":
        return {"kind": "scratch", **commit_info("HEAD")}
    if not only_platform_commits():
        raise HTTPException(409, "project already has work")
    # Marker first: the supervisor polls it and stops Vite and the API, which must
    # not be running in web/ and api/ while those are deleted under them.
    (WORKSPACE / KIND_FILE).write_text("scratch\n")
    time.sleep(RESET_SETTLE_SECONDS)
    (WORKSPACE / DESIGN_FILE).unlink(missing_ok=True)
    for entry in WORKSPACE.iterdir():
        if entry.name in (".opencode", KIND_FILE):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    shutil.copytree(SCRATCH_DIR, WORKSPACE, dirs_exist_ok=True)
    (WORKSPACE / ".data").mkdir(exist_ok=True)
    git("init", "-q", "-b", "main")
    git("config", "core.fileMode", "false")
    (WORKSPACE / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (WORKSPACE / ".git" / "info" / "exclude").write_text(EXCLUDE)
    os.chmod(WORKSPACE / "AGENTS.md", 0o444)
    git("add", "-A")
    git("commit", "-q", "-F", "-", input=b"Start fra bunden\n\nVibe-Author: SlopTown")
    return {"kind": "scratch", **commit_info("HEAD")}


# ---------------------------------------------------------------- copies ("Lav en kopi")
# The control plane copies a Vibe into a freshly claimed one (docs/miira-integration.md
# §9): the source answers GET /clone/source (its HEAD, the structure of its databases,
# the page titles the platform wrote), the copy gets POST /clone/databases (empty
# databases with that structure) and then POST /clone/files (the tree of that HEAD, from
# /export, as its one first version). Rows, chat history, uploads and history never move.

CLONE_MAX = int(os.environ.get("VIBE_CLONE_MAX_BYTES", str(2 * 1024**3)))
SQLITE_MAGIC = b"SQLite format 3\x00"
DB_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}$")
SCHEMA_ORDER = {"table": 0, "index": 1, "view": 2, "trigger": 3}
# Secrets and environment values stay behind: a committed .env is the teacher's key.
SECRET_FILE = re.compile(r"(^|/)\.env(\.[^/]*)?$")
SECRET_KEEP = (".env.example", ".env.sample", ".env.template")
SHA = r"^[0-9a-f]{40,64}$"


def data_dir() -> Path:
    return WORKSPACE / ".data"


def sqlite_files() -> list[Path]:
    """The SQLite databases in the app's /data (top level; -wal/-shm are SQLite's own)."""
    d = data_dir()
    if not d.is_dir() or d.is_symlink():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.is_symlink() or not p.is_file() or p.name.endswith(("-wal", "-shm", "-journal")):
            continue
        with open(p, "rb") as f:
            if f.read(16) == SQLITE_MAGIC:
                out.append(p)
    return out


def db_schema(path: Path) -> dict:
    """Tables, indexes, views and triggers (SQL only, never a row) and the version pragmas."""
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("BEGIN")  # one snapshot of the schema
        rows = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY rowid"
        ).fetchall()
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        application_id = conn.execute("PRAGMA application_id").fetchone()[0]
        conn.rollback()
    finally:
        conn.close()
    return {
        "name": path.name, "userVersion": user_version, "applicationId": application_id,
        "schema": [{"type": t, "name": n, "table": tb, "sql": s} for t, n, tb, s in rows],
    }


@app.get("/clone/source", dependencies=[Depends(auth)])
def clone_source() -> dict:
    """What a copy needs besides the files: which commit, the databases' structure and the
    page titles the platform wrote (so the copy's <title> can follow its new name)."""
    if not has_head():
        raise HTTPException(409, "nothing committed")
    return {
        "sha": git("rev-parse", "HEAD").decode().strip(),
        "kind": kind(),
        "platformTitles": sorted(platform_titles()),
        "databases": [db_schema(p) for p in sqlite_files()],
    }


class SchemaObject(BaseModel):
    type: str
    name: str
    table: str = ""
    sql: str


class DatabaseIn(BaseModel):
    name: str = Field(pattern=DB_NAME.pattern)
    userVersion: int = 0
    applicationId: int = 0
    schema_: list[SchemaObject] = Field(default=[], alias="schema")


class DatabasesIn(BaseModel):
    databases: list[DatabaseIn] = Field(default=[], max_length=50)


def _clear_dir(d: Path) -> None:
    for entry in d.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


@app.post("/clone/databases", dependencies=[Depends(auth)])
def clone_databases(body: DatabasesIn) -> dict:
    """Empty databases with a source's structure, in place of whatever /data holds.
    Only in a workspace nobody but the platform has touched (a freshly claimed one)."""
    if not only_platform_commits():
        raise HTTPException(409, "project already has work")
    d = data_dir()
    d.mkdir(exist_ok=True)
    _clear_dir(d)  # the pool slot's template app may have made its own tables
    out = []
    for db in body.databases:
        tmp = d / f".{db.name}.clone"
        tmp.unlink(missing_ok=True)
        conn = sqlite3.connect(tmp)
        try:
            known: set[str] = set()
            for obj in sorted(db.schema_, key=lambda o: SCHEMA_ORDER.get(o.type, 9)):
                # A virtual table makes its own shadow tables, which the source lists too.
                if obj.name in known:
                    continue
                conn.execute(obj.sql)
                known = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            conn.execute(f"PRAGMA user_version = {int(db.userVersion)}")
            conn.execute(f"PRAGMA application_id = {int(db.applicationId)}")
            conn.commit()
        except sqlite3.Error as e:
            conn.close()
            tmp.unlink(missing_ok=True)
            raise HTTPException(422, f"schema of {db.name}: {e}") from e
        conn.close()
        os.replace(tmp, d / db.name)
        out.append({"name": db.name, "objects": len(known)})
    return {"databases": out}


def _copy_of() -> str | None:
    if not has_head():
        return None
    return parse_trailers(git("log", "-1", "--format=%B", "HEAD").decode()).get("Vibe-Copy-Of")


def _prune_empty_dirs() -> None:
    keep = {".git", ".data", ".opencode", UPLOADS}
    for root, dirs, _ in os.walk(WORKSPACE, topdown=False):
        rel = os.path.relpath(root, WORKSPACE)
        if rel == "." or rel.split(os.sep)[0] in keep or "node_modules" in rel.split(os.sep):
            continue
        try:
            os.rmdir(root)
        except OSError:
            pass  # not empty


def _copy_member(m: tarfile.TarInfo) -> bool:
    name = m.name.removeprefix("./")
    if not name or not (m.isfile() or m.isdir() or m.issym()):
        return False
    if is_hidden(name) or (SECRET_FILE.search(name) and not name.endswith(SECRET_KEEP)):
        return False
    return True


def apply_copy(tar_path: Path, source_sha: str, message: str, titles: list[str], page_title: str) -> dict:
    with tarfile.open(tar_path) as tar:  # a broken upload fails here, before anything changes
        members = [m for m in tar.getmembers() if _copy_member(m)]
        for rel in filter(None, git("ls-files", "-z").decode().split("\0")):
            if is_hidden(rel):  # the agent's state and the app's data are never the tree's
                continue
            p = WORKSPACE / rel
            if p.is_symlink() or p.is_file():
                p.unlink()
        _prune_empty_dirs()
        # "data" refuses absolute paths, "..", links out of the workspace and device files.
        tar.extractall(WORKSPACE, members=members, filter="data")
    for path, src in platform_sources().items():  # this image's platform files, never the source's
        if src.is_file():
            write_platform_file(path, src.read_bytes())
    titles = [" ".join(x.split()) for x in titles if x.strip()]
    page_title = " ".join(page_title.split())
    # The copy's name in its page's <title>, in the same one commit (as POST /title would).
    if page_title and retitle_page(page_title, set(titles)) is None:
        titles.append(page_title)
    shutil.rmtree(WORKSPACE / ".git")
    git("init", "-q", "-b", "main")
    git("config", "core.fileMode", "false")
    (WORKSPACE / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (WORKSPACE / ".git" / "info" / "exclude").write_text(EXCLUDE)
    git("add", "-A")
    trailers = ["Vibe-Author: SlopTown", f"Vibe-Copy-Of: {source_sha}"]
    trailers += [f"Vibe-Title: {x}" for x in dict.fromkeys(titles)]
    git("commit", "-q", "--allow-empty", "-F", "-", input=f"{message}\n\n{chr(10).join(trailers)}".encode())
    return commit_info("HEAD")


@app.post("/clone/files", dependencies=[Depends(auth)])
async def clone_files(
    request: Request,
    sourceSha: str = Query(pattern=SHA),
    message: str = Query(min_length=1, max_length=200),
    title: list[str] = Query(default=[]),
    pageTitle: str = Query(default="", max_length=120),
) -> dict:
    """Replace a freshly claimed workspace's files with a source's tree (raw tar body, as
    /export gives it) and start its history over with one commit. Platform files come
    from this image; hidden paths and .env files are skipped. `title` lists the source's
    platform-written page titles; `pageTitle` (the copy's name) replaces such a title, or
    the template's, in the page. Idempotent per source sha."""
    if _copy_of() == sourceSha:
        return commit_info("HEAD")
    if not only_platform_commits():
        raise HTTPException(409, "project already has work")
    (WORKSPACE / UPLOADS).mkdir(exist_ok=True)
    _ensure_upload_exclude()
    tmp = WORKSPACE / UPLOADS / f".clone-{secrets.token_hex(6)}.tar"
    try:
        size = 0
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > CLONE_MAX:
                    raise HTTPException(413, "too_large")
                f.write(chunk)
        try:
            return await asyncio.to_thread(apply_copy, tmp, sourceSha, message, title, pageTitle)
        except (tarfile.TarError, OSError) as e:
            raise HTTPException(422, f"bad tree: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- uploads
# Files the teacher attaches in the chat (a .zip is unpacked). They live in the
# hidden, git-excluded .uploads/<id>/ so they are never committed, exported or
# published; the agent reads them there and copies what the project needs.

UPLOADS = ".uploads"
UPLOAD_MAX = 25 * 1024 * 1024  # bytes sent (a PDF may be PDF_MAX)
PDF_MAX = 50 * 1024 * 1024
PDF_PAGE_IMAGES = 20  # pages rendered as images for the agent (the text covers every page)
PDF_IMAGE_PX = 1200  # longest side of a page image
PDF_TOOL_TIMEOUT = 90  # s per poppler call
PDF_TOOL_MEMORY = 1024 * 1024 * 1024  # address space of a poppler process
UNPACKED_MAX = 200 * 1024 * 1024  # bytes after unpacking a zip
ENTRIES_MAX = 2000
UPLOAD_SKIP = ("__MACOSX", ".DS_Store", "Thumbs.db", "desktop.ini")
UPLOAD_ID = r"^[0-9a-f]{12}$"


def _ensure_upload_exclude() -> None:
    # Older workspaces got their exclude file before .uploads/ existed; the commit after
    # the turn must never pick an upload up.
    exclude = WORKSPACE / ".git" / "info" / "exclude"
    if not (WORKSPACE / ".git").is_dir():
        return
    text = exclude.read_text() if exclude.exists() else ""
    if ".uploads/" not in text.split():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".uploads/\n")


def _upload_name(name: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip().strip(".")
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*')[:120]
    return name or "fil"


def _zip_member(info: zipfile.ZipInfo) -> str | None:
    """The safe relative path of a zip entry, or None to skip it (dirs, symlinks, OS junk)."""
    if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16):
        return None
    p = PurePosixPath(info.filename.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts or any(part in UPLOAD_SKIP for part in p.parts):
        return None
    return str(p)


def _unzip(data: bytes, dest: Path) -> list[str]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(400, "bad_zip")
    members = [(i, m) for i in zf.infolist() if (m := _zip_member(i))]
    if len(members) > ENTRIES_MAX:
        raise HTTPException(413, "too_many_files")
    if any(i.flag_bits & 0x1 for i, _ in members):
        raise HTTPException(400, "encrypted_zip")
    total, files = 0, []
    for info, rel in members:
        target = dest / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Count the bytes actually written: a zip can lie about its sizes.
            with zf.open(info) as src, open(target, "wb") as out:
                while chunk := src.read(1 << 16):
                    total += len(chunk)
                    if total > UNPACKED_MAX:
                        raise HTTPException(413, "unpacked_too_large")
                    out.write(chunk)
        except (OSError, zipfile.BadZipFile, NotImplementedError):
            # A file and a folder with the same name, a damaged entry, an unknown compression.
            raise HTTPException(400, "bad_zip")
        files.append(rel)
    return sorted(files)


def _manifest(uid: str) -> dict:
    f = WORKSPACE / UPLOADS / f"{uid}.json"
    if not f.is_file():
        raise HTTPException(404, "unknown upload")
    return json.loads(f.read_text())


# PDFs: the agent gets the text of every page and the first PDF_PAGE_IMAGES pages as
# images (figures, tables, layout, scans). Both are made once, at upload, with poppler
# (pdfinfo, pdftotext, pdftoppm) in a child process with a time and memory limit, so a
# broken or hostile PDF fails the upload with a clear error instead of a turn.

def _limit_child() -> None:  # pragma: no cover - runs in the child
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (PDF_TOOL_MEMORY, PDF_TOOL_MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (PDF_TOOL_TIMEOUT, PDF_TOOL_TIMEOUT))


def _poppler(args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, timeout=PDF_TOOL_TIMEOUT, preexec_fn=_limit_child,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"})
    except subprocess.TimeoutExpired:
        raise HTTPException(400, "pdf_timeout")
    except FileNotFoundError:
        raise HTTPException(500, "pdf_tools_missing")


def _pdf(dest: Path, name: str) -> dict:
    """Text and page images of `dest/name` → the manifest's `pdf` entry."""
    src = dest / name
    info = _poppler(["pdfinfo", str(src)])
    out = info.stdout.decode("utf-8", "replace") + info.stderr.decode("utf-8", "replace")
    if info.returncode != 0:
        if "Incorrect password" in out or "encrypted" in out.lower():
            raise HTTPException(400, "encrypted_pdf")
        raise HTTPException(400, "bad_pdf")
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    pages = int(m.group(1)) if m else 0
    if pages < 1:
        raise HTTPException(400, "bad_pdf")
    stem = PurePosixPath(name).stem or "dokument"
    text_name = f"{stem}.txt"
    txt = _poppler(["pdftotext", "-enc", "UTF-8", str(src), str(dest / text_name)])
    if txt.returncode != 0:
        if b"Incorrect password" in txt.stderr or b"Copying of text from this document is not allowed" in txt.stderr:
            raise HTTPException(400, "encrypted_pdf")
        raise HTTPException(400, "bad_pdf")
    text = (dest / text_name).read_text("utf-8", "replace").replace("\f", "\n\n")
    (dest / text_name).write_text(text)
    chars = len("".join(text.split()))
    image_pages = min(pages, PDF_PAGE_IMAGES)
    (dest / "sider").mkdir()
    img = _poppler(["pdftoppm", "-jpeg", "-jpegopt", "quality=80", "-scale-to", str(PDF_IMAGE_PX),
                    "-f", "1", "-l", str(image_pages), str(src), str(dest / "sider" / "side")])
    if img.returncode != 0:
        raise HTTPException(400, "bad_pdf")
    # pdftoppm pads the page number to the width of the last page's: side-01.jpg, side-001.jpg ...
    images = sorted(p.name for p in (dest / "sider").glob("side-*.jpg"))
    renamed = []
    for f in images:
        n = int(f.removeprefix("side-").removesuffix(".jpg"))
        new = f"side-{n:02d}.jpg"
        (dest / "sider" / f).rename(dest / "sider" / new)
        renamed.append(f"sider/{new}")
    renamed.sort()
    return {"pages": pages, "imagePages": len(renamed), "text": text_name, "textChars": chars,
            "images": renamed, "scanned": chars < 3 * pages}


@app.post("/uploads", dependencies=[Depends(auth)])
async def upload(request: Request, name: str = Query(min_length=1, max_length=255)) -> dict:
    """Store one attached file under .uploads/<id>/, unpacking a .zip and reading a PDF. → manifest."""
    is_pdf = name.lower().rstrip(". ").endswith(".pdf")
    limit = PDF_MAX if is_pdf else UPLOAD_MAX
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, "pdf_too_large" if is_pdf else "too_large")
    if not data:
        raise HTTPException(400, "empty")
    if is_pdf and not bytes(data[:1024]).lstrip().startswith(b"%PDF-"):
        raise HTTPException(400, "bad_pdf")
    name = _upload_name(name)
    uid = secrets.token_hex(6)
    dest = WORKSPACE / UPLOADS / uid
    _ensure_upload_exclude()
    dest.mkdir(parents=True)
    is_zip = name.lower().endswith(".zip")
    try:
        if is_zip:
            files = await asyncio.to_thread(_unzip, bytes(data), dest)
        else:
            (dest / name).write_bytes(data)
            files = [name]
        pdf = await asyncio.to_thread(_pdf, dest, name) if is_pdf and not is_zip else None
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    manifest = {"id": uid, "name": name, "kind": "zip" if is_zip else "file", "dir": f"{UPLOADS}/{uid}",
                "bytes": len(data), "fileCount": len(files), "files": files}
    if pdf is not None:
        manifest["pdf"] = pdf
    (WORKSPACE / UPLOADS / f"{uid}.json").write_text(json.dumps(manifest))
    return manifest


@app.get("/uploads/{uid}", dependencies=[Depends(auth)])
def get_upload(uid: str = FastAPIPath(pattern=UPLOAD_ID)) -> dict:
    return _manifest(uid)


@app.get("/uploads/{uid}/pdf/text", dependencies=[Depends(auth)])
def pdf_text(uid: str = FastAPIPath(pattern=UPLOAD_ID)) -> Response:
    m = _manifest(uid)
    if "pdf" not in m:
        raise HTTPException(404, "not a pdf")
    return Response((WORKSPACE / UPLOADS / uid / m["pdf"]["text"]).read_bytes(), media_type="text/plain; charset=utf-8")


@app.get("/uploads/{uid}/pdf/pages/{n}", dependencies=[Depends(auth)])
def pdf_page(uid: str = FastAPIPath(pattern=UPLOAD_ID), n: int = FastAPIPath(ge=1, le=PDF_PAGE_IMAGES)) -> Response:
    m = _manifest(uid)
    if "pdf" not in m or n > m["pdf"]["imagePages"]:
        raise HTTPException(404, "no such page")
    return Response((WORKSPACE / UPLOADS / uid / m["pdf"]["images"][n - 1]).read_bytes(), media_type="image/jpeg")


# The public library: a sent attachment the app can show as it is (image, sound,
# video, PDF) is also copied into the project's public folder, which is served and
# published with the app: web/public/ in a webapp (Vite serves it at /<name> and
# copies it into dist), public/ in a "fra bunden" project (served as public/<name>).
# Zips and text/code files stay reference material in .uploads/ only.
PUBLIC_DIRS = {"webapp": "web/public", "scratch": "public"}
PUBLIC_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp",
              ".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".flac", ".opus",
              ".mp4", ".webm", ".ogv", ".mov", ".m4v", ".pdf"}


def _public_name(name: str) -> str:
    """A name that works in a URL as it is: no spaces or URL syntax, lower-case extension."""
    p = PurePosixPath(name)
    stem = "".join(c if c.isalnum() or c in "-_." else "-" for c in p.stem)
    stem = "-".join(s for s in stem.split("-") if s).strip(".") or "fil"
    return f"{stem[:80]}{p.suffix.lower()}"


def _copy_public(src: Path, name: str) -> str:
    folder = PUBLIC_DIRS[kind()]
    root = WORKSPACE.resolve()
    dest_dir = (WORKSPACE / folder).resolve()
    if not dest_dir.is_relative_to(root):
        raise OSError("public folder outside the workspace")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem, suffix = PurePosixPath(name).stem, PurePosixPath(name).suffix
    data = src.read_bytes()
    for n in range(1, 1000):
        candidate = name if n == 1 else f"{stem}-{n}{suffix}"
        target = dest_dir / candidate
        try:
            with open(target, "xb") as out:
                out.write(data)
            return f"{folder}/{candidate}"
        except FileExistsError:
            if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
                return f"{folder}/{candidate}"  # the same file sent again
    raise OSError("no free name")


@app.post("/uploads/{uid}/public", dependencies=[Depends(auth)])
def publish_upload(uid: str = FastAPIPath(pattern=UPLOAD_ID)) -> dict:
    """Copy a sent attachment into the public library (once) → its manifest with `public`.

    `public` is the workspace path, or null for a zip, a type the app can't show as it
    is, or a public folder that can't be written (the agent then copies it itself)."""
    m = _manifest(uid)
    if "public" in m and (m["public"] is None or (WORKSPACE / m["public"]).is_file()):
        return m
    public = None
    if m["kind"] == "file" and PurePosixPath(m["name"]).suffix.lower() in PUBLIC_EXT:
        src = WORKSPACE / UPLOADS / uid / m["name"]
        try:
            public = _copy_public(src, _public_name(m["name"]))
        except OSError:
            public = None
    m["public"] = public
    (WORKSPACE / UPLOADS / f"{uid}.json").write_text(json.dumps(m))
    return m


@app.get("/events", dependencies=[Depends(auth)])
async def events() -> StreamingResponse:
    async def gen():
        prev = {p: (s, m) for p, s, m in await asyncio.to_thread(walk)}
        yield "event: ping\ndata: {}\n\n"
        ticks = 0
        while True:
            await asyncio.sleep(POLL_SECONDS)
            cur = {p: (s, m) for p, s, m in await asyncio.to_thread(walk)}
            paths = sorted({p for p in cur.keys() | prev.keys() if cur.get(p) != prev.get(p)})
            prev = cur
            if paths:
                yield f"event: files.changed\ndata: {json.dumps({'paths': paths})}\n\n"
            ticks += 1
            if ticks * POLL_SECONDS >= 15:
                ticks = 0
                yield "event: ping\ndata: {}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
