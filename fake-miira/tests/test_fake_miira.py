import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
import respx
from fastapi.testclient import TestClient

from fake_miira import app as app_module
from fake_miira.config import get_settings
from fake_miira.store import reset_store
from fake_miira.tokens import pairwise, service_sub, vibe_member_id

STUDIO = get_settings().studio_origin
ISS = get_settings().issuer


@pytest.fixture(autouse=True)
def fresh():
    reset_store()
    yield


@pytest.fixture
def client():
    return TestClient(app_module.app)


def login(client: TestClient, user_id: str) -> None:
    r = client.post("/login", data={"user_id": user_id}, follow_redirects=False)
    assert r.status_code == 303


def verify(token: str, aud: str, client: TestClient) -> dict:
    jwk = client.get("/oidc/jwks").json()["keys"][0]
    key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
    return jwt.decode(token, key, algorithms=["RS256"], audience=aud, issuer=ISS)


def service_token(client: TestClient) -> str:
    r = client.post(
        "/oidc/token",
        data={"grant_type": "client_credentials", "scope": "vibe:members"},
        auth=("sloptown", "dev-client-secret"),
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def test_pairwise_matches_contract_formula():
    mac = hmac.new(b"dev-pairwise-secret", b"sloptown:u-mette", hashlib.sha256).digest()
    assert service_sub("u-mette") == base64.b32encode(mac).decode()[:26].lower()
    assert vibe_member_id("f1", "u-ali") != vibe_member_id("f2", "u-ali")
    assert pairwise("sloptown", "u-ali") != vibe_member_id("f1", "u-ali")


def test_oidc_code_flow_with_pkce(client):
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    redirect = f"{STUDIO}/auth/callback"
    params = {
        "client_id": "sloptown",
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": "openid profile email miira",
        "state": "st",
        "nonce": "nn",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    assert client.get("/oidc/authorize", params=params).status_code == 200
    r = client.post(
        "/oidc/authorize/select",
        data={"user_id": "u-mette", **{k: params[k] for k in ("redirect_uri", "state", "nonce", "code_challenge", "client_id")}},
        follow_redirects=False,
    )
    loc = urlparse(r.headers["location"])
    q = parse_qs(loc.query)
    assert q["state"] == ["st"]
    bad = client.post(
        "/oidc/token",
        data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": redirect, "code_verifier": "wrong"},
        auth=("sloptown", "dev-client-secret"),
    )
    assert bad.status_code == 400  # code is consumed even on failure

    r = client.post(
        "/oidc/authorize/select",
        data={"user_id": "u-mette", **{k: params[k] for k in ("redirect_uri", "state", "nonce", "code_challenge", "client_id")}},
        follow_redirects=False,
    )
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    tok = client.post(
        "/oidc/token",
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "code_verifier": verifier},
        auth=("sloptown", "dev-client-secret"),
    ).json()
    claims = verify(tok["id_token"], "sloptown", client)
    assert claims["sub"] == service_sub("u-mette")
    assert claims["role"] == "laerer" and claims["nonce"] == "nn" and claims["name"] == "Mette Hansen"
    info = client.get("/oidc/userinfo", headers={"authorization": f"Bearer {tok['access_token']}"}).json()
    assert info["sub"] == claims["sub"]


def test_authorize_rejects_foreign_redirect(client):
    r = client.get(
        "/oidc/authorize",
        params={"client_id": "sloptown", "redirect_uri": "https://evil.example/cb", "response_type": "code",
                "code_challenge": "x", "code_challenge_method": "S256"},
    )
    assert r.status_code == 400


def test_bad_client_secret(client):
    r = client.post("/oidc/token", data={"grant_type": "client_credentials", "scope": "vibe:members"}, auth=("sloptown", "nope"))
    assert r.status_code == 401


def test_create_share_members_and_launch(client):
    login(client, "u-ali")
    assert client.post("/api/files", json={"title": "x"}).status_code == 403  # students can't create

    login(client, "u-mette")
    f = client.post("/api/files", json={"title": "Quiz"}).json()
    assert f["content"] == {"projectId": f["id"]}

    with respx.mock(assert_all_called=True) as mock:
        hook = mock.post(f"{STUDIO}/hooks/miira/access-changed").mock(return_value=httpx.Response(204))
        r = client.put(
            f"/api/files/{f['id']}/shares",
            json={"shares": [{"kind": "class", "id": "c-7a", "role": "viewer"}, {"kind": "user", "id": "u-jonas", "role": "editor"}]},
        )
        assert r.status_code == 200
        req = hook.calls.last.request
        ts = req.headers["x-miira-timestamp"]
        expect = "sha256=" + hmac.new(b"dev-webhook-secret", ts.encode() + b"." + req.content, hashlib.sha256).hexdigest()
        assert req.headers["x-miira-signature"] == expect
        assert json.loads(req.content) == {"fileId": f["id"], "event": "access-changed"}

    tok = service_token(client)
    body = client.get(f"/api/vibe/{f['id']}/members", headers={"authorization": f"Bearer {tok}"}).json()
    by_name = {m["name"]: m for m in body["members"]}
    assert len(by_name) == 6  # owner + editor + 4 students
    assert by_name["Mette Hansen"]["role"] == "owner"
    assert by_name["Jonas Holm"]["role"] == "editor"
    assert by_name["Ali Yilmaz"] == {
        "id": vibe_member_id(f["id"], "u-ali"),
        "sub": service_sub("u-ali"),
        "name": "Ali Yilmaz",
        "role": "viewer",
        "classes": ["7.A"],
        "avatarHue": by_name["Ali Yilmaz"]["avatarHue"],
    }
    assert "email" not in by_name["Ali Yilmaz"]

    # version changes with shares
    v1 = body["version"]
    with respx.mock:
        respx.post(f"{STUDIO}/hooks/miira/access-changed").mock(return_value=httpx.Response(204))
        client.put(f"/api/files/{f['id']}/shares", json={"shares": []})
    v2 = client.get(f"/api/vibe/{f['id']}/members", headers={"authorization": f"Bearer {tok}"}).json()["version"]
    assert v1 != v2

    launch = client.post(f"/api/files/{f['id']}/launch").json()["launchToken"]
    claims = verify(launch, "sloptown-launch", client)
    assert claims["file_id"] == f["id"] and claims["file_role"] == "owner"
    assert claims["exp"] - claims["iat"] <= 120 and claims["jti"]


def test_members_requires_service_scope(client):
    login(client, "u-mette")
    f = client.post("/api/files", json={}).json()
    assert client.get(f"/api/vibe/{f['id']}/members").status_code == 401
    assert client.get("/api/vibe/nope/members", headers={"authorization": f"Bearer {service_token(client)}"}).status_code == 404


def test_launch_denied_without_access(client):
    login(client, "u-mette")
    f = client.post("/api/files", json={}).json()
    login(client, "u-ali")
    assert client.post(f"/api/files/{f['id']}/launch").status_code == 403
    assert client.get(f"/files/{f['id']}").status_code == 403


def test_admin_call_signs_jwt(client):
    login(client, "u-mette")
    assert client.get("/admin/vibe").status_code == 403
    login(client, "u-admin")
    assert client.get("/admin/vibe").status_code == 200
    with respx.mock:
        route = respx.get(f"{STUDIO}/admin/v1/budget-settings").mock(return_value=httpx.Response(200, json={"enabled": False}))
        r = client.post("/admin/vibe/call", json={"method": "GET", "path": "/admin/v1/budget-settings"}).json()
        assert r == {"status": 200, "body": {"enabled": False}}
        token = route.calls.last.request.headers["authorization"][7:]
    claims = verify(token, "sloptown-admin", client)
    assert claims["sub"] == service_sub("u-admin") and claims["role"] == "system-admin"
    assert claims["exp"] - claims["iat"] <= 60
    assert client.post("/admin/vibe/call", json={"method": "GET", "path": "/api/projects"}).status_code == 400
    with respx.mock:
        route = respx.get(f"{STUDIO}/admin/v1/projects/f1/ops").respond(200, json={"state": "running"})
        body = {"method": "GET", "path": "/admin/v1/projects/f1/ops", "orgAdmin": {"org": "o1", "projects": ["f1"]}}
        assert client.post("/admin/vibe/call", json=body).json() == {"status": 200, "body": {"state": "running"}}
        token = route.calls.last.request.headers["authorization"][7:]
    claims = verify(token, "sloptown-admin", client)
    assert (claims["role"], claims["org"], claims["projects"]) == ("org-admin", "o1", ["f1"])


async def test_webhook_retries():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(500 if calls < 3 else 204)

    with respx.mock:
        respx.post(f"{STUDIO}/hooks/miira/access-changed").mock(side_effect=handler)
        assert await app_module.deliver_access_changed("f", delays=(0, 0, 0)) is True
    assert calls == 3


def test_deep_links(client):
    r = client.get("/drive/new", params={"type": "vibe"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"  # not logged in
    login(client, "u-ali")
    assert client.get("/drive/new", params={"type": "vibe"}, follow_redirects=False).status_code == 403
    login(client, "u-mette")
    r = client.get("/drive/new", params={"type": "vibe"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/files/")
    fid = r.headers["location"].rsplit("/", 1)[1]
    r = client.get(f"/drive/file/{fid}", params={"share": 1}, follow_redirects=False)
    assert r.headers["location"] == f"/files/{fid}?share=1"
    assert "openShare()" in client.get(f"/files/{fid}?share=1").text


def test_share_link_grants_the_original_vibe_to_another_school(client):
    """§2a: a delingslink is a live grant on the original file, whatever school the person is from."""
    login(client, "u-mette")
    f = client.post("/api/files", json={"title": "Quiz"}).json()
    shares = client.get(f"/api/files/{f['id']}/shares").json()
    assert "u-karen" not in {u["id"] for u in shares["candidates"]["users"]}  # the picker is one school
    r = client.put(f"/api/files/{f['id']}/shares", json={"shares": [{"kind": "user", "id": "u-emil", "role": "viewer"}]})
    assert r.status_code == 400
    link = client.post(f"/api/files/{f['id']}/links", json={"role": "viewer"}).json()
    assert link["url"].endswith("/share/" + link["token"])

    login(client, "u-ali")
    assert client.post(f"/api/files/{f['id']}/links", json={}).status_code == 403  # owner only

    login(client, "u-emil")
    assert client.post(f"/api/files/{f['id']}/launch").status_code == 403
    with respx.mock(assert_all_called=True) as mock:
        hook = mock.post(f"{STUDIO}/hooks/miira/access-changed").mock(return_value=httpx.Response(204))
        r = client.get(f"/share/{link['token']}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/files/{f['id']}"  # the original, no copy
        assert json.loads(hook.calls.last.request.content)["fileId"] == f["id"]
    assert len(client.get("/").text.split(f"/files/{f['id']}")) == 2  # in Emil's drive

    claims = verify(client.post(f"/api/files/{f['id']}/launch").json()["launchToken"], "sloptown-launch", client)
    assert claims["file_id"] == f["id"] and claims["file_role"] == "viewer" and claims["org_id"] == "org-anden-skole"
    tok = service_token(client)
    members = client.get(f"/api/vibe/{f['id']}/members", headers={"authorization": f"Bearer {tok}"}).json()["members"]
    assert {m["name"]: m["role"] for m in members} == {"Mette Hansen": "owner", "Emil Juhl": "viewer"}

    # Opening it again changes nothing (no second webhook); the owner sees Emil by name and may keep him.
    with respx.mock(assert_all_called=False) as mock:
        hook = mock.post(f"{STUDIO}/hooks/miira/access-changed").mock(return_value=httpx.Response(204))
        assert client.get(f"/share/{link['token']}", follow_redirects=False).status_code == 303
        assert not hook.called
    login(client, "u-mette")
    shares = client.get(f"/api/files/{f['id']}/shares").json()
    assert shares["names"] == {"u-emil": "Emil Juhl"}
    with respx.mock:
        respx.post(f"{STUDIO}/hooks/miira/access-changed").mock(return_value=httpx.Response(204))
        assert client.put(f"/api/files/{f['id']}/shares", json={"shares": shares["shares"]}).status_code == 200
    assert client.get("/share/nope", follow_redirects=False).status_code == 404


def test_copy_follows_the_clone_contract(client, monkeypatch):
    """Lav en kopi (§9): a clone token per call, poll until ready, then the file; DELETE if
    the file can't be made; no file at all when the copy fails."""
    monkeypatch.setattr(app_module, "COPY_POLL_SECONDS", 0)
    login(client, "u-mette")
    src = client.post("/api/files", json={"title": "Quiz"}).json()
    client.put(f"/api/files/{src['id']}/shares", json={"shares": [{"kind": "class", "id": "c-7a", "role": "viewer"}]})
    tokens: list[dict] = []
    answers = iter(["pending", "ready"])

    def record(request):
        tokens.append(verify(request.headers["authorization"][7:], "sloptown-clone", client))
        return request

    with respx.mock:
        start = respx.post(url__regex=rf"^{STUDIO}/miira/v1/projects/{src['id']}/clone$").mock(
            side_effect=lambda r: (record(r), httpx.Response(202, json={
                "targetFileId": json.loads(r.content)["targetFileId"], "status": "pending"}))[1])
        respx.get(url__regex=rf"^{STUDIO}/miira/v1/projects/[^/]+/clone$").mock(
            side_effect=lambda r: (record(r), httpx.Response(200, json={
                "targetFileId": r.url.path.split("/")[-2], "status": next(answers)}))[1])
        r = client.post(f"/api/files/{src['id']}/copy")
    assert r.status_code == 201, r.text
    copy = r.json()
    body = json.loads(start.calls.last.request.content)
    assert body == {"targetFileId": copy["id"], "name": "Kopi af Quiz"} and copy["title"] == "Kopi af Quiz"
    assert len(tokens) == 3 and len({t["jti"] for t in tokens}) == 3, "one fresh token per call"
    for t in tokens:
        assert t["source_file_id"] == src["id"] and t["target_file_id"] == copy["id"] and t["name"] == "Kopi af Quiz"
        assert t["sub"] == service_sub("u-mette") and t["org_id"] and t["exp"] - t["iat"] <= 60
    assert client.get(f"/api/files/{copy['id']}/shares").json()["shares"] == [], "shares stay with the original"

    with respx.mock:
        respx.post(url__regex=r"/clone$").mock(side_effect=lambda r: httpx.Response(202, json={
            "targetFileId": json.loads(r.content)["targetFileId"], "status": "ready"}))
        gone = respx.delete(url__regex=rf"^{STUDIO}/miira/v1/projects/[^/]+$").respond(204)
        r = client.post(f"/api/files/{src['id']}/copy", params={"fail_after_ready": True})
        assert r.status_code == 500 and gone.called
        assert gone.calls.last.request.url.path.endswith(r.json()["targetFileId"])
        respx.post(url__regex=r"/clone$").mock(side_effect=lambda r: httpx.Response(202, json={
            "targetFileId": json.loads(r.content)["targetFileId"], "status": "failed", "error": "too_large"}))
        r = client.post(f"/api/files/{src['id']}/copy")
        assert r.status_code == 502 and r.json()["error"] == "too_large"
    assert len([f for f in app_module.store().files.values() if f.title == "Kopi af Quiz"]) == 1

    login(client, "u-ali")
    assert client.post(f"/api/files/{src['id']}/copy").status_code == 403, "pupils never copy"
