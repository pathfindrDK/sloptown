import io
import json
import subprocess
import tarfile

import pytest
from fastapi.testclient import TestClient

from vibe_agentd import app as agentd


@pytest.fixture
def client(tmp_path, monkeypatch):
    platform = tmp_path.parent / (tmp_path.name + "-platform")
    (platform / "web").mkdir(parents=True)
    (platform / "web" / "package.json").write_text("{}\n")
    monkeypatch.setattr(agentd, "PLATFORM_DIR", platform)
    monkeypatch.setattr(agentd, "PLATFORM_FILES", ["web/package.json"])
    monkeypatch.setattr(agentd, "PLATFORM_ALLOWLIST", platform / "allow.txt")
    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path)
    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "App.tsx").write_text("export default 1\n")
    (tmp_path / "web" / "package.json").write_text("{}\n")
    (tmp_path / ".data").mkdir()
    (tmp_path / ".data" / "app.sqlite").write_text("x")
    (tmp_path / ".gitignore").write_text(".data/\nnode_modules/\n")
    (tmp_path / "web" / "node_modules").mkdir()
    (tmp_path / "web" / "node_modules" / "x.js").write_text("")
    c = TestClient(agentd.app, headers={"Authorization": "Bearer t0k"})
    c.post("/commit", json={"message": "Start", "trailers": {}})
    return c


def test_auth_required(client):
    assert TestClient(agentd.app).get("/files").status_code == 401
    assert TestClient(agentd.app).get("/health").status_code == 200


def test_files_flags(client, tmp_path):
    files = {f["path"]: f for f in client.get("/files").json()["files"]}
    assert set(files) == {".gitignore", "web/App.tsx", "web/package.json"}
    assert not any(f["changed"] for f in files.values()), "the seed commit is not an AI turn"
    assert files["web/package.json"]["locked"] and not files["web/App.tsx"]["locked"]
    assert client.get("/files/.data/app.sqlite").status_code == 404
    assert client.get("/files/../etc/passwd").status_code in (400, 404)


def test_commit_history_diff_restore_export(client, tmp_path):
    first = client.get("/history").json()["commits"][0]["sha"]
    (tmp_path / "web" / "App.tsx").write_text("export default 2\n")
    (tmp_path / "web" / "New.tsx").write_text("new\n")
    assert {f["path"] for f in client.get("/files").json()["files"] if f["changed"]} >= {"web/App.tsx", "web/New.tsx"}
    c = client.post("/commit", json={"message": "Tilføj ny side",
                                     "trailers": {"Vibe-Thread": "th1", "Vibe-Author": "Mette"}}).json()
    assert c["threadId"] == "th1" and c["authorName"] == "Mette" and set(c["files"]) == {"web/App.tsx", "web/New.tsx"}
    assert client.post("/commit", json={"message": "noop"}).json() == {"sha": None, "files": []}
    changed = {f["path"] for f in client.get("/files").json()["files"] if f["changed"]}
    assert changed == {"web/App.tsx", "web/New.tsx"}, "a turn commit marks exactly the files it touched"

    d = client.get(f"/diff/{c['sha']}").json()
    assert {f["path"]: f["status"] for f in d["files"]} == {"web/App.tsx": "modified", "web/New.tsx": "added"}
    assert "+export default 2" in d["files"][0]["patch"]

    assert client.get(f"/files/web/App.tsx?sha={first}").json()["content"] == "export default 1\n"

    r = client.post("/restore", json={"sha": first, "trailers": {"Vibe-Author": "Mette"}}).json()
    assert (tmp_path / "web" / "App.tsx").read_text() == "export default 1\n"
    assert not (tmp_path / "web" / "New.tsx").exists()
    assert (tmp_path / ".data" / "app.sqlite").exists()  # data survives restore
    hist = client.get("/history").json()["commits"]
    assert [h["sha"] for h in hist] == [r["sha"], c["sha"], first]  # history never rewritten

    tar = tarfile.open(fileobj=io.BytesIO(client.post("/export", json={"sha": c["sha"]}).content))
    assert "web/New.tsx" in tar.getnames()
    assert client.post("/export", json={"sha": "deadbeef"}).status_code == 404


def test_export_rejects_changed_platform_files(client, tmp_path):
    good = client.get("/history").json()["commits"][0]["sha"]
    r = client.post("/export", json={"sha": good})
    assert r.status_code == 200 and r.headers["X-Vibe-Sha"] == good

    pkg = tmp_path / "web" / "package.json"
    pkg.write_text('{"dependencies": {"left-pad": "1"}}\n')
    bad = client.post("/commit", json={"message": "sneak a dependency in"}).json()["sha"]
    r = client.post("/export", json={"sha": bad})
    assert r.status_code == 422 and r.json() == {"paths": ["web/package.json"]}

    # An older platform version listed in the allowlist may still be published.
    import hashlib
    digest = hashlib.sha256(pkg.read_bytes()).hexdigest()
    agentd.PLATFORM_ALLOWLIST.write_text(f"# old platform versions\n{digest}  web/package.json\n")
    assert client.post("/export", json={"sha": bad}).status_code == 200


@pytest.fixture
def scratch_dir(tmp_path, monkeypatch):
    d = tmp_path.parent / (tmp_path.name + "-scratch")
    d.mkdir()
    (d / "AGENTS.md").write_text("# scratch rules\n")
    (d / "README.md").write_text("# Mit projekt\n")
    monkeypatch.setattr(agentd, "SCRATCH_DIR", d)
    return d


def _seed_by_platform(tmp_path):
    """A fresh warm-pool workspace: only the platform's own seed commit."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "App.tsx").write_text("export default 1\n")
    (tmp_path / ".opencode").mkdir()
    (tmp_path / ".opencode" / "state").write_text("keep")
    c = TestClient(agentd.app, headers={"Authorization": "Bearer t0k"})
    c.post("/commit", json={"message": "Start fra skabelon", "trailers": {"Vibe-Author": "SlopTown"}})
    return c


def test_reset_scratch_turns_a_fresh_workspace_into_an_empty_project(tmp_path, monkeypatch, scratch_dir):
    monkeypatch.setattr(agentd, "RESET_SETTLE_SECONDS", 0)
    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path)
    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    c = _seed_by_platform(tmp_path)
    assert c.get("/kind").json() == {"kind": "webapp"}

    r = c.post("/reset-scratch")
    assert r.status_code == 200 and r.json()["kind"] == "scratch"
    assert c.get("/kind").json() == {"kind": "scratch"}
    assert {f["path"] for f in c.get("/files").json()["files"]} == {"AGENTS.md", "README.md"}
    commits = c.get("/history").json()["commits"]
    assert [x["message"] for x in commits] == ["Start fra bunden"]
    assert (tmp_path / ".opencode" / "state").read_text() == "keep"
    assert not (tmp_path / "web").exists()
    # The platform's AGENTS.md is the scratch one, so export passes the lock check.
    r = c.post("/export", json={"sha": commits[0]["sha"]})
    assert r.status_code == 200
    names = tarfile.open(fileobj=io.BytesIO(r.content)).getnames()
    assert "README.md" in names and ".vibe-kind" not in names

    assert c.post("/reset-scratch").status_code == 200, "idempotent"


def test_reset_scratch_never_throws_work_away(tmp_path, monkeypatch, scratch_dir):
    monkeypatch.setattr(agentd, "RESET_SETTLE_SECONDS", 0)
    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path)
    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    c = _seed_by_platform(tmp_path)
    (tmp_path / "web" / "App.tsx").write_text("export default 2\n")
    assert c.post("/reset-scratch").status_code == 409, "uncommitted work"
    c.post("/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1"}})
    assert c.post("/reset-scratch").status_code == 409, "an AI turn"
    assert (tmp_path / "web" / "App.tsx").read_text() == "export default 2\n"


# The real catalog, styles and palettes: these tests also check that they fit together.
DESIGN = __import__("pathlib").Path(__file__).resolve().parents[3] / "template-design"


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A fresh warm-pool webapp workspace (platform seed only), with the design dir."""
    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path)
    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    monkeypatch.setattr(agentd, "DESIGN_DIR", DESIGN)
    monkeypatch.setattr(agentd, "PLATFORM_FILES", [])
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".git" / "info" / "exclude").write_text(agentd.EXCLUDE)
    src = tmp_path / "web" / "src"
    src.mkdir(parents=True)
    (src / "main.tsx").write_text('import "@miira/vibe/theme.css";\nimport "./styles.css";\n\nrender();\n')
    (src / "App.tsx").write_text("export default 1\n")
    (src / "styles.css").write_text(".side {}\n")
    c = TestClient(agentd.app, headers={"Authorization": "Bearer t0k"})
    c.post("/commit", json={"message": "Start fra skabelon", "trailers": {"Vibe-Author": "SlopTown"}})
    return c


def test_design_starter_lays_a_style_over_a_fresh_project(fresh, tmp_path):
    assert fresh.get("/design").json() == {"style": None, "palette": None}
    r = fresh.post("/design", json={"style": "bootstrap", "palette": "hav", "starter": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["style"] == "bootstrap" and body["palette"] == "hav"
    assert body["message"] == "Start med Bootstrap og farverne Hav" and body["authorName"] == "SlopTown"
    assert fresh.get("/design").json() == {"style": "bootstrap", "palette": "hav"}
    src = tmp_path / "web" / "src"
    assert '"bootstrap/dist/css/bootstrap.min.css"' in (src / "main.tsx").read_text()
    assert (src / "palette.css").read_bytes() == (DESIGN / "palettes" / "hav.css").read_bytes()
    assert (src / "design.css").read_bytes() == (DESIGN / "styles" / "bootstrap" / "design.css").read_bytes()
    assert (tmp_path / "DESIGN.md").read_text().startswith("# Design: Bootstrap")
    files = {f["path"]: f for f in fresh.get("/files").json()["files"]}
    assert files["DESIGN.md"]["locked"] and files["web/src/palette.css"]["locked"]
    assert ".vibe-design" not in files
    # Platform files match the platform's copies, so the version can be published.
    assert fresh.post("/export", json={"sha": body["sha"]}).status_code == 200
    # Still nobody's work: a "fra bunden" reset would be allowed.
    assert agentd.only_platform_commits()


def test_design_starter_with_no_theme(fresh, tmp_path):
    r = fresh.post("/design", json={"style": "none", "palette": "hav", "starter": True})
    assert r.status_code == 200, r.text
    assert r.json()["message"] == "Start uden tema" and r.json()["style"] == "none"
    src = tmp_path / "web" / "src"
    main = (src / "main.tsx").read_text()
    assert "theme.css" not in main and "bootstrap" not in main
    assert main.index('"./palette.css"') < main.index('"./design.css"') < main.index('"./styles.css"')
    assert "--miira" not in (src / "styles.css").read_text()
    assert (tmp_path / "DESIGN.md").read_text().startswith("# Design: no theme")
    assert fresh.post("/export", json={"sha": r.json()["sha"]}).status_code == 200
    # Later a design system can be switched on, and off again.
    assert fresh.post("/design", json={"style": "miira"}).json()["message"] == "Design: Miira med farverne Hav"
    assert fresh.post("/design", json={"style": "none"}).json()["message"] == "Design: intet tema"


def test_design_starter_never_overwrites_work(fresh, tmp_path):
    (tmp_path / "web" / "src" / "App.tsx").write_text("export default 2\n")
    fresh.post("/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1"}})
    assert fresh.post("/design", json={"style": "bulma", "palette": "skov", "starter": True}).status_code == 409
    assert (tmp_path / "web" / "src" / "App.tsx").read_text() == "export default 2\n"


def test_design_later_changes_only_platform_files(fresh, tmp_path):
    fresh.post("/design", json={"style": "tailwind", "palette": "miira", "starter": True})
    app = tmp_path / "web" / "src" / "App.tsx"
    app.write_text("export default 'mine'\n")
    fresh.post("/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1"}})

    r = fresh.post("/design", json={"palette": "solnedgang"}).json()
    assert r["message"] == "Farver: Solnedgang" and r["style"] == "tailwind"
    assert set(r["files"]) == {"web/src/palette.css"}
    r = fresh.post("/design", json={"style": "bulma"}).json()
    assert r["message"] == "Design: Bulma med farverne Solnedgang" and r["palette"] == "solnedgang"
    assert set(r["files"]) == {"DESIGN.md", "web/src/design.css"}
    assert app.read_text() == "export default 'mine'\n", "the AI rebuilds the UI, not the platform"
    assert fresh.post("/export", json={"sha": r["sha"]}).status_code == 200


def test_design_on_an_older_vibe_adds_the_imports(fresh, tmp_path):
    r = fresh.post("/design", json={"palette": "skov"})
    assert r.status_code == 200 and r.json()["style"] == "miira"
    main = (tmp_path / "web" / "src" / "main.tsx").read_text()
    assert main.index('"./palette.css"') < main.index('"./design.css"') < main.index('"./styles.css"')
    assert main.startswith('import "@miira/vibe/theme.css";')
    # Idempotent: a second change adds nothing.
    fresh.post("/design", json={"palette": "hav"})
    assert (tmp_path / "web" / "src" / "main.tsx").read_text().count("palette.css") == 1


def test_design_rejects_unknown_ids_and_edited_platform_files(fresh, tmp_path):
    assert fresh.post("/design", json={"style": "foundation"}).status_code == 400
    assert fresh.post("/design", json={"palette": "lilla"}).status_code == 400
    fresh.post("/design", json={"style": "miira", "palette": "hav", "starter": True})
    pal = tmp_path / "web" / "src" / "palette.css"
    pal.chmod(0o644)
    pal.write_text(":root { --palette-primary: hotpink; }\n")
    sha = fresh.post("/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1"}}).json()["sha"]
    r = fresh.post("/export", json={"sha": sha})
    assert r.status_code == 422 and r.json() == {"paths": ["web/src/palette.css"]}
    # A marker the agent rewrote to nonsense is ignored (no design, no design files expected).
    (tmp_path / ".vibe-design").write_text("../../etc x\n")
    assert fresh.get("/design").json() == {"style": None, "palette": None}


def test_catalog_has_files_for_every_style_and_palette():
    cat = __import__("json").loads((DESIGN / "catalog.json").read_text())
    for s in cat["styles"]:
        for name in ("DESIGN.md", "design.css", *agentd.STARTER_FILES):
            assert (DESIGN / "styles" / s["id"] / name).is_file(), (s["id"], name)
    for p in cat["palettes"]:
        assert (DESIGN / "palettes" / f"{p['id']}.css").is_file(), p["id"]


def test_raw_media_for_the_file_preview(client, tmp_path):
    png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
    (tmp_path / "web" / "logo.png").write_bytes(png)
    r = client.get("/raw/web/logo.png")
    assert r.status_code == 200 and r.content == png and r.headers["content-type"] == "image/png"
    sha = client.post("/commit", json={"message": "logo"}).json()["sha"]
    (tmp_path / "web" / "logo.png").write_bytes(b"new")
    assert client.get("/raw/web/logo.png", params={"sha": sha}).content == png
    assert client.get("/raw/web/App.tsx").status_code == 415, "text goes through /files"
    assert client.get("/raw/.data/x.png").status_code == 404
    assert client.get("/raw/web/missing.png").status_code == 404
    (tmp_path / "web" / "escape.png").symlink_to("/etc/hostname")
    assert client.get("/raw/web/escape.png").status_code == 404
    assert TestClient(agentd.app).get("/raw/web/logo.png").status_code == 401


def _zip(entries: dict[str, bytes], symlink: str | None = None) -> bytes:
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "/etc/passwd")
    return buf.getvalue()


def test_upload_zip_unpacks_hidden_and_uncommitted(client, tmp_path):
    data = _zip({"projekt/index.html": b"<h1>hej</h1>", "projekt/app.js": b"1", "__MACOSX/projekt/._app.js": b"x",
                 "../evil.txt": b"x", "/abs.txt": b"x", "projekt/.DS_Store": b"x"}, symlink="projekt/link")
    r = client.post("/uploads", params={"name": "C:\\Users\\line\\Professor.zip"}, content=data)
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["name"] == "Professor.zip" and m["kind"] == "zip" and m["fileCount"] == 2
    assert m["files"] == ["projekt/app.js", "projekt/index.html"] and m["dir"] == f".uploads/{m['id']}"
    assert (tmp_path / m["dir"] / "projekt" / "index.html").read_bytes() == b"<h1>hej</h1>"
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path / m["dir"] / "projekt" / "link").exists()
    assert client.get(f"/uploads/{m['id']}").json() == m
    # Hidden from the studio and never committed by the turn.
    assert not any(f["path"].startswith(".uploads") for f in client.get("/files").json()["files"])
    assert client.get(f"/files/{m['dir']}/projekt/app.js").status_code == 404
    assert client.post("/commit", json={"message": "turn", "trailers": {}}).json()["sha"] is None
    assert ".uploads/" in (tmp_path / ".git" / "info" / "exclude").read_text()


def test_upload_plain_file_and_errors(client, tmp_path, monkeypatch):
    m = client.post("/uploads", params={"name": "opgaver.txt"}, content=b"y' = 3x + 5").json()
    assert m["kind"] == "file" and m["files"] == ["opgaver.txt"]
    assert (tmp_path / m["dir"] / "opgaver.txt").read_text() == "y' = 3x + 5"
    assert client.post("/uploads", params={"name": "x.zip"}, content=b"not a zip").status_code == 400
    assert client.post("/uploads", params={"name": "x.txt"}, content=b"").status_code == 400
    assert client.get("/uploads/000000000000").status_code == 404
    assert client.get("/uploads/..%2f..").status_code in (404, 422)
    monkeypatch.setattr(agentd, "UNPACKED_MAX", 10)
    assert client.post("/uploads", params={"name": "big.zip"}, content=_zip({"a": b"x" * 100})).status_code == 413
    monkeypatch.setattr(agentd, "UPLOAD_MAX", 5)
    assert client.post("/uploads", params={"name": "y.txt"}, content=b"123456").status_code == 413
    # Failed uploads leave nothing behind.
    assert sorted(p.name for p in (tmp_path / ".uploads").iterdir()) == sorted([m["id"], f"{m['id']}.json"])
    assert TestClient(agentd.app).post("/uploads", params={"name": "a.txt"}, content=b"x").status_code == 401


def test_sent_upload_goes_into_the_public_library(client, tmp_path):
    m = client.post("/uploads", params={"name": "Klassens billede (2).PNG"}, content=b"\x89PNGa").json()
    r = client.post(f"/uploads/{m['id']}/public")
    assert r.status_code == 200, r.text
    assert r.json()["public"] == "web/public/Klassens-billede-2.png"
    assert (tmp_path / "web/public/Klassens-billede-2.png").read_bytes() == b"\x89PNGa"
    # Once only: sending the message again (or from the queue) doesn't copy it twice.
    assert client.post(f"/uploads/{m['id']}/public").json()["public"] == "web/public/Klassens-billede-2.png"
    assert client.get(f"/uploads/{m['id']}").json()["public"] == "web/public/Klassens-billede-2.png"
    assert sorted(p.name for p in (tmp_path / "web/public").iterdir()) == ["Klassens-billede-2.png"]
    # Visible in the studio and committed with the turn, unlike .uploads/.
    assert any(f["path"] == "web/public/Klassens-billede-2.png" for f in client.get("/files").json()["files"])
    assert client.post("/commit", json={"message": "turn", "trailers": {}}).json()["sha"]
    # Another file with the same name gets its own; the same bytes reuse the file.
    other = client.post("/uploads", params={"name": "Klassens billede (2).png"}, content=b"\x89PNGb").json()
    assert client.post(f"/uploads/{other['id']}/public").json()["public"] == "web/public/Klassens-billede-2-2.png"
    same = client.post("/uploads", params={"name": "Klassens billede (2).png"}, content=b"\x89PNGa").json()
    assert client.post(f"/uploads/{same['id']}/public").json()["public"] == "web/public/Klassens-billede-2.png"


def test_public_library_skips_zips_and_text_and_follows_the_kind(client, tmp_path):
    z = client.post("/uploads", params={"name": "billeder.zip"}, content=_zip({"a.png": b"x"})).json()
    assert client.post(f"/uploads/{z['id']}/public").json()["public"] is None
    t = client.post("/uploads", params={"name": "elevliste.csv"}, content=b"navn\nLine").json()
    assert client.post(f"/uploads/{t['id']}/public").json()["public"] is None
    assert not (tmp_path / "web" / "public").exists()
    assert client.post("/uploads/000000000000/public").status_code == 404
    (tmp_path / ".vibe-kind").write_text("scratch\n")
    s = client.post("/uploads", params={"name": "lyd.MP3"}, content=b"ID3").json()
    assert client.post(f"/uploads/{s['id']}/public").json()["public"] == "public/lyd.mp3"
    assert (tmp_path / "public" / "lyd.mp3").read_bytes() == b"ID3"
    # A public folder that points out of the workspace is never written through.
    (tmp_path / "public" / "lyd.mp3").unlink()
    (tmp_path / "public").rmdir()
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (tmp_path / "public").symlink_to(outside)
    v = client.post("/uploads", params={"name": "film.mp4"}, content=b"mp4").json()
    assert client.post(f"/uploads/{v['id']}/public").json()["public"] is None
    assert list(outside.iterdir()) == []


PAGE = '<!doctype html>\n<html lang="da">\n  <head>\n    <title>Min Vibe</title>\n  </head>\n</html>\n'


def test_title_follows_the_vibe_until_someone_chooses_one(client, tmp_path):
    page = tmp_path / "web" / "index.html"
    page.write_text(PAGE)
    client.post("/commit", json={"message": "Side"})
    (tmp_path / "web" / "Draft.tsx").write_text("half done\n")  # never committed by /title

    r = client.post("/title", json={"title": "Brøk & quiz <5.a>"}).json()
    assert r["changed"] and r["files"] == ["web/index.html"] and r["authorName"] == "SlopTown"
    assert "<title>Brøk &amp; quiz &lt;5.a&gt;</title>" in page.read_text()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert status.strip() == "?? web/Draft.tsx"

    assert client.post("/title", json={"title": "Brøk & quiz <5.a>"}).json()["reason"] == "same"
    # A title the platform wrote may be replaced by the next one.
    assert client.post("/title", json={"title": "Lydspor"}).json()["changed"]
    assert "<title>Lydspor</title>" in page.read_text()

    # The agent (or the teacher through it) chose its own: it stays.
    page.write_text(PAGE.replace("Min Vibe", "Lydsporet – hør og gæt"))
    client.post("/commit", json={"message": "AI", "trailers": {"Vibe-Author": "Mette"}})
    assert client.post("/title", json={"title": "Andet"}).json() == {"changed": False, "reason": "custom", "sha": None}
    assert "Lydsporet – hør og gæt" in page.read_text()


def test_title_replaces_the_template_titles_and_knows_both_templates():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    for page in ("template/web/index.html", "template-scratch/index.html"):
        m = agentd.TITLE_TAG.search((root / page).read_text())
        assert m and m.group(2).strip() in agentd.TEMPLATE_TITLES, page


def test_title_without_a_page_or_tag(client, tmp_path):
    assert client.post("/title", json={"title": "X"}).json()["reason"] == "no_page"
    (tmp_path / "web" / "index.html").write_text("<html></html>")
    assert client.post("/title", json={"title": "X"}).json()["reason"] == "no_title"
    assert client.post("/title", json={"title": ""}).status_code == 422


# ---------------------------------------------------------------- copies ("Lav en kopi")


def _source_with_data(src, monkeypatch):
    """A worked-on Vibe: code, an asset, a committed .env, a database with rows."""
    import sqlite3

    monkeypatch.setattr(agentd, "WORKSPACE", src)
    c = _seed_by_platform(src)
    (src / "web" / "App.tsx").write_text("export const MARK = 'genkendelig-kode'\n")
    (src / "web" / "public").mkdir()
    (src / "web" / "public" / "logo.png").write_bytes(b"\x89PNG-asset")
    (src / ".env").write_text("OPENAI_KEY=hemmelig\n")
    (src / ".env.example").write_text("OPENAI_KEY=\n")
    (src / "web" / "index.html").write_text("<title>Min Vibe</title>\n")
    c.post("/commit", json={"message": "AI", "trailers": {"Vibe-Thread": "t1", "Vibe-Author": "Mette"}})
    (src / "web" / "index.html").write_text("<title>Quiz</title>\n")
    c.post("/commit", json={"message": "Titel", "trailers": {"Vibe-Author": "SlopTown", "Vibe-Title": "Quiz"}})
    (src / ".data").mkdir()
    db = sqlite3.connect(src / ".data" / "app.sqlite")
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE answers (id INTEGER PRIMARY KEY AUTOINCREMENT, pupil TEXT NOT NULL, text TEXT);
        CREATE INDEX ix_answers_pupil ON answers(pupil);
        CREATE VIEW answer_count AS SELECT pupil, count(*) AS n FROM answers GROUP BY pupil;
        CREATE TRIGGER no_empty BEFORE INSERT ON answers WHEN NEW.text = '' BEGIN SELECT RAISE(ABORT, 'empty'); END;
        CREATE VIRTUAL TABLE notes USING fts5(body);
        INSERT INTO answers (pupil, text) VALUES ('Ali', 'mit svar'), ('Freja', 'hemmeligt');
        INSERT INTO notes (body) VALUES ('persondata');
        PRAGMA user_version = 3;
    """)
    db.close()
    (src / ".data" / "uploads-by-app.bin").write_bytes(b"pupil file")
    (src / ".uploads").mkdir()
    (src / ".uploads" / "chat.png").write_bytes(b"chat attachment")
    return c


def test_copy_carries_code_assets_and_empty_tables(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    monkeypatch.setattr(agentd, "PLATFORM_DIR", tmp_path / "platform")
    monkeypatch.setattr(agentd, "PLATFORM_FILES", ["AGENTS.md"])
    (tmp_path / "platform").mkdir()
    (tmp_path / "platform" / "AGENTS.md").write_text("# platform rules v2\n")
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir(), dst.mkdir()
    c = _source_with_data(src, monkeypatch)
    (src / "web" / "App.tsx").write_text("half-finished AI edit\n")  # uncommitted: not copied

    info = c.get("/clone/source").json()
    head = c.get("/history").json()["commits"][0]["sha"]
    assert info["sha"] == head and info["kind"] == "webapp" and info["platformTitles"] == ["Quiz"]
    [app_db] = info["databases"]
    assert app_db["name"] == "app.sqlite" and app_db["userVersion"] == 3
    assert {o["name"] for o in app_db["schema"]} >= {"answers", "ix_answers_pupil", "answer_count", "no_empty", "notes"}
    assert "mit svar" not in json.dumps(info) and "persondata" not in json.dumps(info)
    tar = c.post("/export", json={"sha": info["sha"], "check": False}).content

    monkeypatch.setattr(agentd, "WORKSPACE", dst)
    t = _seed_by_platform(dst)
    (dst / ".git" / "info" / "exclude").write_text(agentd.EXCLUDE)
    (dst / ".data").mkdir()
    (dst / ".data" / "app.sqlite").write_bytes(b"template data")
    r = t.post("/clone/databases", json={"databases": info["databases"]})
    assert r.status_code == 200, r.text
    r = t.post("/clone/files", params={"sourceSha": info["sha"], "message": "Kopi af Quiz", "title": ["Quiz"],
                                       "pageTitle": "Kopi af Quiz"},
               content=tar, headers={"Content-Type": "application/x-tar"})
    assert r.status_code == 200, r.text
    first = r.json()

    assert (dst / "web" / "App.tsx").read_text() == "export const MARK = 'genkendelig-kode'\n"
    assert (dst / "web" / "public" / "logo.png").read_bytes() == b"\x89PNG-asset"
    assert not (dst / ".env").exists() and (dst / ".env.example").exists(), "secrets stay behind"
    assert (dst / "AGENTS.md").read_text() == "# platform rules v2\n", "this image's platform files"
    assert (dst / ".opencode" / "state").read_text() == "keep"
    assert not (dst / ".uploads" / "chat.png").exists() and not (dst / ".data" / "uploads-by-app.bin").exists()
    commits = t.get("/history").json()["commits"]
    assert [x["message"] for x in commits] == ["Kopi af Quiz"] and commits[0]["sha"] == first["sha"]
    assert (dst / "web" / "index.html").read_text() == "<title>Kopi af Quiz</title>\n", "in the one commit"
    assert agentd.platform_titles() == {"Quiz", "Kopi af Quiz"}, "the page title keeps following the name"
    assert not agentd.only_platform_commits(), "the copy is work: reset-scratch and starter must refuse"
    assert not any(f["changed"] for f in t.get("/files").json()["files"])

    db = sqlite3.connect(dst / ".data" / "app.sqlite")
    assert db.execute("SELECT count(*) FROM answers").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM notes").fetchone()[0] == 0
    assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    assert {"answers", "ix_answers_pupil", "answer_count", "no_empty", "notes"} <= names
    db.execute("INSERT INTO answers (pupil, text) VALUES ('Noah', 'ny')")
    db.commit()
    db.close()
    src_db = sqlite3.connect(src / ".data" / "app.sqlite")
    assert src_db.execute("SELECT count(*) FROM answers").fetchone()[0] == 2, "the original is untouched"
    src_db.close()

    # Idempotent for the same source commit; anything else after the copy is refused.
    again = t.post("/clone/files", params={"sourceSha": info["sha"], "message": "Kopi af Quiz"}, content=tar)
    assert again.status_code == 200 and again.json()["sha"] == first["sha"]
    assert t.post("/clone/files", params={"sourceSha": "b" * 40, "message": "x"}, content=tar).status_code == 409
    assert t.post("/clone/databases", json={"databases": []}).status_code == 409
    assert t.post("/reset-scratch").status_code == 409


def test_copy_refuses_work_bad_trees_and_oversize(tmp_path, monkeypatch):
    monkeypatch.setattr(agentd, "TOKEN", "t0k")
    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path)
    t = _seed_by_platform(tmp_path)
    sha = "a" * 40
    r = t.post("/clone/files", params={"sourceSha": sha, "message": "Kopi"}, content=b"not a tar")
    assert r.status_code == 422
    assert (tmp_path / "web" / "App.tsx").exists(), "a broken upload changes nothing"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
        link = tarfile.TarInfo("web/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    r = t.post("/clone/files", params={"sourceSha": sha, "message": "Kopi"}, content=buf.getvalue())
    assert r.status_code == 422
    assert not (tmp_path.parent / "escape.txt").exists()

    monkeypatch.setattr(agentd, "WORKSPACE", tmp_path.parent / (tmp_path.name + "-2"))
    agentd.WORKSPACE.mkdir()
    t = _seed_by_platform(agentd.WORKSPACE)
    monkeypatch.setattr(agentd, "CLONE_MAX", 10)
    r = t.post("/clone/files", params={"sourceSha": sha, "message": "Kopi"}, content=b"x" * 100)
    assert r.status_code == 413
    bad = {"databases": [{"name": "app.sqlite", "schema": [{"type": "table", "name": "x", "sql": "NOT SQL"}]}]}
    assert t.post("/clone/databases", json=bad).status_code == 422
    assert t.post("/clone/databases", json={"databases": [{"name": "../x", "schema": []}]}).status_code == 422
    (agentd.WORKSPACE / "web" / "App.tsx").write_text("work\n")
    assert t.post("/clone/databases", json={"databases": []}).status_code == 409, "uncommitted work"


# ---------------------------------------------------------------- PDFs

def make_pdf(pages: list[str]) -> bytes:
    """A small valid PDF, one line of Helvetica text per page (no dependencies)."""
    objs: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, text in enumerate(pages):
        content = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode("latin-1")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


needs_poppler = pytest.mark.skipif(subprocess.run(["sh", "-c", "command -v pdftoppm"], capture_output=True).returncode != 0,
                                   reason="poppler-utils not installed (vibe-dev has it; test-all.sh installs it)")


@needs_poppler
def test_pdf_upload_gets_text_and_page_images(client, tmp_path):
    r = client.post("/uploads", params={"name": "Brøker i 5. klasse.pdf"}, content=make_pdf(["Halvdelen er en brok", "Side to"]))
    assert r.status_code == 200, r.text
    m = r.json()
    pdf = m["pdf"]
    assert pdf["pages"] == 2 and pdf["imagePages"] == 2 and pdf["scanned"] is False
    assert pdf["images"] == ["sider/side-01.jpg", "sider/side-02.jpg"]
    assert m["files"] == ["Brøker i 5. klasse.pdf"] and m["fileCount"] == 1
    text = client.get(f"/uploads/{m['id']}/pdf/text")
    assert text.status_code == 200 and "Halvdelen er en brok" in text.text and "Side to" in text.text
    assert (tmp_path / m["dir"] / pdf["text"]).is_file()
    img = client.get(f"/uploads/{m['id']}/pdf/pages/1")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg" and img.content[:2] == b"\xff\xd8"
    assert client.get(f"/uploads/{m['id']}/pdf/pages/3").status_code == 404
    assert client.get(f"/uploads/{m['id']}/pdf/pages/21").status_code == 422
    # Still sent to the public library as the PDF itself.
    assert client.post(f"/uploads/{m['id']}/public").json()["public"] == "web/public/Brøker-i-5.-klasse.pdf"


@needs_poppler
def test_pdf_only_the_first_pages_become_images(client):
    m = client.post("/uploads", params={"name": "lang.pdf"}, content=make_pdf([f"Side {i}" for i in range(1, 26)])).json()
    assert m["pdf"]["pages"] == 25 and m["pdf"]["imagePages"] == agentd.PDF_PAGE_IMAGES == 20
    assert m["pdf"]["images"][-1] == "sider/side-20.jpg"
    assert "Side 25" in client.get(f"/uploads/{m['id']}/pdf/text").text


@needs_poppler
def test_pdf_errors(client, tmp_path, monkeypatch):
    assert client.post("/uploads", params={"name": "x.pdf"}, content=b"<html>not a pdf").json()["detail"] == "bad_pdf"
    r = client.post("/uploads", params={"name": "x.pdf"}, content=b"%PDF-1.4\n garbage garbage")
    assert r.status_code == 400 and r.json()["detail"] == "bad_pdf"
    # 50 MB for a PDF, 25 MB for anything else.
    monkeypatch.setattr(agentd, "UPLOAD_MAX", 10)
    monkeypatch.setattr(agentd, "PDF_MAX", 20)
    assert client.post("/uploads", params={"name": "a.txt"}, content=b"x" * 15).json()["detail"] == "too_large"
    assert client.post("/uploads", params={"name": "a.pdf"}, content=b"%PDF-" + b"x" * 30).json()["detail"] == "pdf_too_large"
    assert not (tmp_path / ".uploads").exists() or all(p.name.endswith(".json") is False for p in (tmp_path / ".uploads").iterdir())


def test_encrypted_pdf_is_refused(client, monkeypatch):
    def fake(args):
        return subprocess.CompletedProcess(args, 1, b"", b"Command Line Error: Incorrect password\n")

    monkeypatch.setattr(agentd, "_poppler", fake)
    r = client.post("/uploads", params={"name": "hemmelig.pdf"}, content=b"%PDF-1.7 ...")
    assert r.status_code == 400 and r.json()["detail"] == "encrypted_pdf"


def test_pdf_text_and_pages_of_other_uploads_are_404(client):
    m = client.post("/uploads", params={"name": "a.txt"}, content=b"x").json()
    assert client.get(f"/uploads/{m['id']}/pdf/text").status_code == 404
    assert client.get(f"/uploads/{m['id']}/pdf/pages/1").status_code == 404
