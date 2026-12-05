"""Edge forward_auth: login redirect, one-time code -> host cookie, identity headers, role gates."""

from urllib.parse import parse_qs, unquote, urlparse

from .a_support import bdb, db, dev_base, env, pytestmark  # noqa: F401

APPS = "apps.sloptown.localhost"


async def published(env, pid="e1"):
    owner = await env.user("s-t")
    p = await env.project(pid, "s-t", owner)
    env.mock.post(f"{dev_base(pid, 4097)}/export").respond(200, content=b"T", headers={"x-vibe-sha": "a" * 40})
    assert (await env.client.post(f"/api/projects/{pid}/publish", json={"sha": "a" * 7}, headers=owner)).status_code == 200
    return p, owner


def fwd(host, uri="/", cookie=None, **extra):
    h = {"X-Forwarded-Host": host, "X-Forwarded-Uri": uri, "X-Forwarded-Proto": "https", **extra}
    if cookie:
        h["Cookie"] = cookie
    return h


async def host_cookie(env, host, url):
    """Follow a /_vibe/session?code= URL the way Caddy routes it to /edge/session."""
    q = urlparse(url).query
    r = await env.client.get(f"/edge/session?{q}", headers={"X-Forwarded-Host": host})
    assert r.status_code == 302, r.text
    sc = r.headers["set-cookie"]
    assert "Partitioned" in sc
    env.client.cookies.clear()
    return sc.split(";")[0]


async def test_app_forward_auth_flow(env):
    p, owner = await published(env)
    host = f"{p['slug']}.{APPS}"
    student = await env.share("e1", "s-elev", "viewer", name="Ali Ø", classes=["7.A", "8 B"])
    stud_h = await env.user("s-elev", role="elev")

    r = await env.client.get("/edge/auth/app", headers=fwd(host, "/quiz?x=1"))
    assert r.status_code == 302
    loc = urlparse(r.headers["location"])
    assert loc.path == "/auth/app-login" and parse_qs(loc.query)["next"] == ["/quiz"]

    r = await env.client.get(f"/auth/app-login?{loc.query}", headers=stud_h)
    assert r.status_code == 302 and r.headers["location"].startswith(f"http://{host}")
    cookie = await host_cookie(env, host, r.headers["location"])

    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=cookie))
    assert r.status_code == 200, r.text
    assert r.headers["x-vibe-user"] == student["id"] and "s-elev" not in r.headers["x-vibe-user"]
    assert r.headers["x-vibe-role"] == "viewer"
    assert unquote(r.headers["x-vibe-name"]) == "Ali Ø"
    assert [unquote(c) for c in r.headers["x-vibe-classes"].split(",")] == ["7.A", "8 B"]
    assert r.headers["x-vibe-upstream"] == "fake-vibe-run-e1:8000"
    assert r.headers["x-vibe-edge-secret"]

    # The cookie is bound to its host: another app must not accept it.
    p2, _ = await published(env, "e2")
    r = await env.client.get("/edge/auth/app", headers=fwd(f"{p2['slug']}.{APPS}", cookie=cookie))
    assert r.status_code == 302


async def test_code_is_single_use_and_host_bound(env):
    p, owner = await published(env)
    url = (await env.client.post("/api/projects/e1/app-session", headers=owner)).json()["url"]
    q = urlparse(url).query
    wrong = await env.client.get(f"/edge/session?{q}", headers={"X-Forwarded-Host": f"preview-{p['slug']}.{APPS}"})
    assert wrong.status_code == 400
    url = (await env.client.post("/api/projects/e1/app-session", headers=owner)).json()["url"]
    await host_cookie(env, f"{p['slug']}.{APPS}", url)
    again = await env.client.get(f"/edge/session?{urlparse(url).query}", headers={"X-Forwarded-Host": f"{p['slug']}.{APPS}"})
    assert again.status_code == 400


async def test_access_revoked_after_cookie(env):
    p, owner = await published(env)
    host = f"{p['slug']}.{APPS}"
    await env.share("e1", "s-elev", "viewer")
    stud_h = await env.user("s-elev", role="elev")
    loc = (await env.client.get("/edge/auth/app", headers=fwd(host))).headers["location"]
    r = await env.client.get(f"/auth/app-login?{urlparse(loc).query}", headers=stud_h)
    cookie = await host_cookie(env, host, r.headers["location"])
    env.miira.members["e1"] = [m for m in env.miira.members["e1"] if m["sub"] != "s-elev"]
    from sloptown.members import invalidate
    await invalidate(env.db, "e1")
    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=cookie))
    assert r.status_code == 403


async def test_preview_requires_editor_and_supports_view_as(env):
    p, owner = await published(env)
    phost = f"preview-{p['slug']}.{APPS}"
    await env.share("e1", "s-elev", "viewer")
    stud_h = await env.user("s-elev", role="elev")
    assert (await env.client.post("/api/projects/e1/preview-session", headers=stud_h)).status_code == 403

    url = (await env.client.post("/api/projects/e1/preview-session", headers=owner)).json()["url"]
    cookie = await host_cookie(env, phost, url)
    r = await env.client.get("/edge/auth/preview", headers=fwd(phost, cookie=cookie))
    assert r.status_code == 200 and r.headers["x-vibe-role"] == "owner"
    assert r.headers["x-vibe-upstream"] == "fake-vibe-dev-e1:5173"
    r = await env.client.get("/edge/auth/preview", headers=fwd(phost, cookie=cookie + "; __Host-vibe_view_as=viewer"))
    assert r.headers["x-vibe-role"] == "viewer" and r.headers["x-vibe-user"] == "dev-viewer"


async def test_unpublished_and_unknown_hosts(env):
    owner = await env.user("s-t")
    p = await env.project("e3", "s-t", owner)
    r = await env.client.get("/edge/auth/app", headers=fwd(f"{p['slug']}.{APPS}"))
    assert r.status_code == 404
    r = await env.client.get("/edge/auth/app", headers=fwd("nope.example.com"))
    assert r.status_code == 404


async def test_edge_login_without_session_goes_to_oidc(env):
    r = await env.client.get("/auth/app-login", params={"project": "e9", "kind": "app", "next": "/"})
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/login?next=")


async def test_edge_login_in_iframe_offers_a_new_tab(env):
    # In a frame the OIDC flow cookie (SameSite=Lax) is never stored, so the callback
    # would answer login_expired; the user gets a link to the app in a top-level tab.
    p, _ = await published(env)
    params = {"project": "e1", "kind": "app", "next": "/quiz"}
    r = await env.client.get("/auth/app-login", params=params, headers={"Sec-Fetch-Dest": "iframe"})
    assert r.status_code == 401 and r.headers["content-type"].startswith("text/html")
    assert f'href="http://{p["slug"]}.{APPS}' in r.text and '/quiz" target="_blank"' in r.text

    r = await env.client.get("/auth/app-login", params={**params, "next": "//evil.example"}, headers={"Sec-Fetch-Dest": "iframe"})
    assert "evil.example" not in r.text

    # A top-level navigation still goes through OIDC.
    r = await env.client.get("/auth/app-login", params=params, headers={"Sec-Fetch-Dest": "document"})
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/login?next=")


async def test_tls_ask(env):
    owner = await env.user("s-t")
    p = await env.project("e4", "s-t", owner)
    assert (await env.client.get("/edge/tls-ask", params={"domain": f"{p['slug']}.{APPS}"})).status_code == 200
    assert (await env.client.get("/edge/tls-ask", params={"domain": f"preview-{p['slug']}.{APPS}"})).status_code == 200
    assert (await env.client.get("/edge/tls-ask", params={"domain": f"nope.{APPS}"})).status_code == 404
    assert (await env.client.get("/edge/tls-ask", params={"domain": "evil.com"})).status_code == 404
    # the platform's own hosts (studio, Miira) are allowed; other reserved labels are not
    from urllib.parse import urlparse

    from sloptown.config import get_settings

    studio_host = urlparse(get_settings().studio_origin).hostname
    assert (await env.client.get("/edge/tls-ask", params={"domain": studio_host})).status_code == 200
    assert (await env.client.get("/edge/tls-ask", params={"domain": f"www.{APPS}"})).status_code == 404


async def test_tls_ask_vouches_for_legacy_hosts_after_a_domain_move(env, monkeypatch):
    from sloptown.config import get_settings

    owner = await env.user("s-t")
    p = await env.project("e5", "s-t", owner)
    s = get_settings()
    ask = lambda d: env.client.get("/edge/tls-ask", params={"domain": d})  # noqa: E731
    assert (await ask(f"{p['slug']}.old-apps.example")).status_code == 404
    assert (await ask("studio.old-apps.example")).status_code == 404

    monkeypatch.setattr(s, "legacy_apps_domains", ["old-apps.example"])
    monkeypatch.setattr(s, "legacy_studio_hosts", ["studio.old-apps.example"])
    assert (await ask(f"{p['slug']}.old-apps.example")).status_code == 200
    assert (await ask(f"preview-{p['slug']}.old-apps.example")).status_code == 200
    assert (await ask("studio.old-apps.example")).status_code == 200
    assert (await ask("nope-123.old-apps.example")).status_code == 404
    # The current domain still works, and an old host never authenticates an app.
    assert (await ask(f"{p['slug']}.{APPS}")).status_code == 200
    r = await env.client.get("/edge/auth/app", headers=fwd(f"{p['slug']}.old-apps.example"))
    assert r.status_code == 404


async def test_preview_session_binds_view_as(env):
    owner = await env.user("s-t")
    p = await env.project("e5", "s-t", owner)
    phost = f"preview-{p['slug']}.{APPS}"
    url = (await env.client.post("/api/projects/e5/preview-session", json={"viewAs": "viewer"}, headers=owner)).json()["url"]
    r = await env.client.get(f"/edge/session?{urlparse(url).query}", headers={"X-Forwarded-Host": phost})
    cookies = r.headers.get_list("set-cookie")
    assert any(c.startswith("__Host-vibe_view_as=viewer;") and "Partitioned" in c for c in cookies)
    session = next(c for c in cookies if c.startswith("__Host-vibe_preview=")).split(";")[0]
    env.client.cookies.clear()
    r = await env.client.get("/edge/auth/preview", headers=fwd(phost, cookie=session + "; __Host-vibe_view_as=viewer"))
    assert r.headers["x-vibe-role"] == "viewer"

    url = (await env.client.post("/api/projects/e5/preview-session", headers=owner)).json()["url"]
    r = await env.client.get(f"/edge/session?{urlparse(url).query}", headers={"X-Forwarded-Host": phost})
    assert any(c.startswith("__Host-vibe_view_as=;") and "Max-Age=0" in c for c in r.headers.get_list("set-cookie"))
    env.client.cookies.clear()
    assert (await env.client.post("/api/projects/e5/preview-session", json={"viewAs": "admin"}, headers=owner)).status_code == 422


async def test_public_app_lets_anonymous_visitors_in_without_identity(env):
    p, owner = await published(env)
    host = f"{p['slug']}.{APPS}"
    r = await env.client.get("/edge/auth/app", headers=fwd(host))
    assert r.status_code == 302  # private by default: Miira login first

    r = await env.client.patch("/api/projects/e1", json={"public": True}, headers=owner)
    assert r.status_code == 200 and r.json()["public"] is True
    r = await env.client.get("/edge/auth/app", headers=fwd(host, "/quiz"))
    assert r.status_code == 200, r.text
    assert r.headers["x-vibe-edge-secret"] and r.headers["x-vibe-upstream"] == "fake-vibe-run-e1:8000"
    assert "x-vibe-user" not in r.headers and "x-vibe-role" not in r.headers

    # The preview stays for editors only, public or not.
    r = await env.client.get("/edge/auth/preview", headers=fwd(f"preview-{host}"))
    assert r.status_code == 302


async def test_only_the_owner_can_make_an_app_public(env):
    p, owner = await published(env)
    await env.share("e1", "s-coed", "editor", name="Medlærer")
    coed = await env.user("s-coed")
    r = await env.client.patch("/api/projects/e1", json={"public": True}, headers=coed)
    assert r.status_code == 403
    r = await env.client.patch("/api/projects/e1", json={"description": "  Gloser til 1. A  "}, headers=coed)
    assert r.status_code == 200 and r.json()["description"] == "Gloser til 1. A" and r.json()["public"] is False


async def test_updating_the_slug_moves_the_app_and_drops_the_old_host(env):
    """A new title never moves the host by itself; the owner's POST /slug does, and the
    old host stops answering (no redirect, no certificate)."""
    from sqlalchemy import select

    from sloptown.models import AuditLog

    p, owner = await published(env, "s1")
    old_app, old_preview = f"{p['slug']}.{APPS}", f"preview-{p['slug']}.{APPS}"
    assert p["slugMatchesTitle"] is True
    r = await env.client.post("/api/projects/s1/slug", headers=owner)
    assert r.status_code == 409 and r.json()["error"] == "slug_matches"

    r = await env.client.patch("/api/projects/s1", json={"title": "Brøkquiz for 5.a"}, headers=owner)
    assert r.json()["slug"] == p["slug"] and r.json()["slugMatchesTitle"] is False

    editor = await env.user("s-ed")
    await env.share("s1", "s-ed", "editor")
    r = await env.client.post("/api/projects/s1/slug", headers=editor)
    assert r.status_code == 403

    r = await env.client.post("/api/projects/s1/slug", headers=owner)
    assert r.status_code == 200, r.text
    moved = r.json()
    new_app = f"{moved['slug']}.{APPS}"
    assert moved["slug"].startswith("broekquiz-for-5-a-") and moved["slugMatchesTitle"] is True
    assert moved["appUrl"] == f"http://{new_app}:8080/" and moved["previewUrl"].startswith(f"http://preview-{moved['slug']}.")
    assert env.events("project.updated")[-1] == {k: moved[k] for k in ("slug", "slugMatchesTitle", "previewUrl", "appUrl")}
    row = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.slug"))).scalar_one()
    assert row.details == {"from": p["slug"], "to": moved["slug"], "published": True} and row.actor_sub == "s-t"

    # The runtime is addressed by project id: the new host reaches the same container.
    r = await env.client.get("/edge/auth/app", headers=fwd(new_app))
    assert r.status_code == 302
    r = await env.client.get(f"/auth/app-login?{urlparse(r.headers['location']).query}", headers=owner)
    assert r.headers["location"].startswith(f"http://{new_app}")
    cookie = await host_cookie(env, new_app, r.headers["location"])
    r = await env.client.get("/edge/auth/app", headers=fwd(new_app, cookie=cookie))
    assert r.status_code == 200 and r.headers["x-vibe-upstream"] == "fake-vibe-run-s1:8000"
    r = (await env.client.post("/api/projects/s1/app-session", headers=owner)).json()
    assert r["url"].startswith(f"http://{new_app}")

    for host in (old_app, old_preview):
        assert (await env.client.get("/edge/auth/app", headers=fwd(host))).status_code == 404
        assert (await env.client.get("/edge/tls-ask", params={"domain": host})).status_code == 404
    assert (await env.client.get("/edge/tls-ask", params={"domain": new_app})).status_code == 200


async def test_miira_login_tier_lets_anyone_signed_in_use_the_app(env):
    """"Alle med et Miira-login": between members only and public. Anyone with a SlopTown
    session from Miira (any school) uses the app as a viewer under a local id."""
    from sqlalchemy import select

    from sloptown.models import AuditLog

    p, owner = await published(env)
    host = f"{p['slug']}.{APPS}"
    q = "project=e1&kind=app&next=%2F"
    member = await env.share("e1", "s-elev", "viewer", name="Ali Ø", classes=["7.A"])
    member_h = await env.user("s-elev", role="elev")
    outsider = await env.user("s-ude", role="elev", name="Emil Juhl")
    assert (await env.client.get(f"/auth/app-login?{q}", headers=outsider)).status_code == 403  # default: members

    await env.share("e1", "s-coed", "editor", name="Medlærer")
    coed = await env.user("s-coed")
    assert (await env.client.patch("/api/projects/e1", json={"access": "miira"}, headers=coed)).status_code == 403
    assert (await env.client.patch("/api/projects/e1", json={"access": "alle"}, headers=owner)).status_code == 422
    r = await env.client.patch("/api/projects/e1", json={"access": "miira"}, headers=owner)
    assert r.status_code == 200 and r.json()["access"] == "miira" and r.json()["public"] is False
    row = (await env.db.execute(select(AuditLog).where(AuditLog.action == "project.visibility"))).scalar_one()
    assert row.details == {"from": "members", "access": "miira", "public": False} and row.actor_sub == "s-t"

    r = await env.client.get("/edge/auth/app", headers=fwd(host))
    assert r.status_code == 302 and urlparse(r.headers["location"]).path == "/auth/app-login"  # still a login
    r = await env.client.get(f"/auth/app-login?{q}", headers=outsider)
    assert r.status_code == 302, r.text
    guest = await host_cookie(env, host, r.headers["location"])
    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=guest))
    assert r.status_code == 200, r.text
    assert r.headers["x-vibe-role"] == "viewer" and unquote(r.headers["x-vibe-name"]) == "Emil Juhl"
    assert r.headers["x-vibe-user"].startswith("l") and "s-ude" not in r.headers["x-vibe-user"]
    assert r.headers["x-vibe-classes"] == ""

    # Members keep their Miira identity; the preview stays for editors.
    r = await env.client.get(f"/auth/app-login?{q}", headers=member_h)
    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=await host_cookie(env, host, r.headers["location"])))
    assert r.headers["x-vibe-user"] == member["id"] and unquote(r.headers["x-vibe-classes"]) == "7.A"
    r = await env.client.get("/auth/app-login?project=e1&kind=preview&next=%2F", headers=outsider)
    assert r.status_code == 403

    # Public: a guest is anonymous like any visitor. The old switch back closes it to members.
    r = await env.client.patch("/api/projects/e1", json={"access": "public"}, headers=owner)
    assert r.json()["access"] == "public" and r.json()["public"] is True
    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=guest))
    assert r.status_code == 200 and "x-vibe-user" not in r.headers
    r = await env.client.patch("/api/projects/e1", json={"public": False}, headers=owner)
    assert r.json()["access"] == "members" and r.json()["public"] is False
    assert (await env.client.get("/edge/auth/app", headers=fwd(host, cookie=guest))).status_code == 403


async def test_a_member_from_another_school_uses_the_vibe(env):
    """Once Miira lists someone from another school (a delingslink, §2a), nothing in
    SlopTown looks at org_id: the launch token and the member list are enough."""
    from sloptown.models import User

    from .a_support import sign

    p, owner = await published(env)
    host = f"{p['slug']}.{APPS}"
    karen = await env.share("e1", "s-karen", "viewer", name="Karen Berg")
    claims = {"sub": "s-karen", "name": "Karen Berg", "email": "k@andenskole.dk", "role": "laerer",
              "org_id": "org-anden-skole", "file_id": "e1", "file_role": "viewer"}
    r = await env.client.post("/api/auth/launch", json={"launchToken": sign(claims, "sloptown-launch")})
    assert r.status_code == 200, r.text
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    assert (await env.db.get(User, "s-karen")).org_id == "org-anden-skole"
    r = await env.client.get("/api/projects/e1", headers=h)
    assert r.status_code == 200 and r.json()["myRole"] == "viewer"
    r = await env.client.get("/auth/app-login?project=e1&kind=app&next=%2F", headers=h)
    assert r.status_code == 302, r.text
    r = await env.client.get("/edge/auth/app", headers=fwd(host, cookie=await host_cookie(env, host, r.headers["location"])))
    assert r.status_code == 200 and r.headers["x-vibe-user"] == karen["id"]
