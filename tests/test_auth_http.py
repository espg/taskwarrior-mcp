"""End-to-end OAuth flow over real HTTP: register, authorize, login, token, call a tool."""

import base64
import hashlib
import os
import secrets
import socket
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn

from taskwarrior_mcp.auth import hash_password

pytestmark = pytest.mark.skipif(os.system("task --version >/dev/null 2>&1") != 0, reason="task binary missing")

PASSWORD = "correct horse"


@pytest.fixture(scope="module")
def base_url():
    port = _free_port()
    tmp = tempfile.mkdtemp()
    os.makedirs(f"{tmp}/syncdir")
    os.environ.update(
        TW_DATA_DIR=f"{tmp}/replica",
        TW_SYNC_LOCAL_DIR=f"{tmp}/syncdir",
        TW_SYNC_ENCRYPTION_SECRET="test-secret",
        TW_SYNC_MIN_INTERVAL="0",
        MCP_PUBLIC_URL=f"http://127.0.0.1:{port}",
        MCP_LOGIN_PASSWORD_HASH=hash_password(PASSWORD, iterations=1000),
    )
    os.environ.pop("MCP_TOKEN_TABLE", None)
    from taskwarrior_mcp.server import build_app

    server = uvicorn.Server(uvicorn.Config(build_app(), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if httpx.get(f"{url}/health").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield url
    server.should_exit = True


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_unauthenticated_is_rejected(base_url):
    r = httpx.post(f"{base_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")


def test_full_oauth_flow(base_url):
    meta = httpx.get(f"{base_url}/.well-known/oauth-authorization-server").json()
    redirect = "https://claude.ai/api/mcp/auth_callback"
    reg = httpx.post(meta["registration_endpoint"], json={
        "redirect_uris": [redirect], "client_name": "Claude", "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    })
    assert reg.status_code in (200, 201), reg.text
    client_id = reg.json()["client_id"]

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = httpx.get(meta["authorization_endpoint"], params={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "xyz",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "taskwarrior",
    })
    assert r.status_code == 302 and "/login?req=" in r.headers["location"]
    login_url = r.headers["location"]
    assert httpx.get(login_url).status_code == 200
    req = parse_qs(urlparse(login_url).query)["req"][0]

    bad = httpx.post(f"{base_url}/login", data={"req": req, "password": "nope"})
    assert bad.status_code == 401

    ok = httpx.post(f"{base_url}/login", data={"req": req, "password": PASSWORD})
    assert ok.status_code == 302, ok.text
    q = parse_qs(urlparse(ok.headers["location"]).query)
    assert q["state"] == ["xyz"] and ok.headers["location"].startswith(redirect)
    code = q["code"][0]

    tok = httpx.post(meta["token_endpoint"], data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
        "client_id": client_id, "code_verifier": verifier,
    })
    assert tok.status_code == 200, tok.text
    access, refresh = tok.json()["access_token"], tok.json()["refresh_token"]

    # the code is single-use
    assert httpx.post(meta["token_endpoint"], data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
        "client_id": client_id, "code_verifier": verifier}).status_code == 400

    h = {"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream"}
    r = httpx.post(f"{base_url}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200, r.text
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "tw_add" in names and "tw_report" in names

    r = httpx.post(f"{base_url}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "tw_add", "arguments": {"description": "Renew passport", "tags": ["admin"]}}})
    assert r.status_code == 200 and "Renew passport" in r.text

    # refresh rotates
    r2 = httpx.post(meta["token_endpoint"], data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
    assert r2.status_code == 200 and r2.json()["access_token"] != access
    assert httpx.post(meta["token_endpoint"], data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id}).status_code == 400


def test_lockout(base_url):
    meta = httpx.get(f"{base_url}/.well-known/oauth-authorization-server").json()
    reg = httpx.post(meta["registration_endpoint"], json={"redirect_uris": ["https://x.test/cb"], "token_endpoint_auth_method": "none"}).json()
    r = httpx.get(meta["authorization_endpoint"], params={"response_type": "code", "client_id": reg["client_id"],
        "redirect_uri": "https://x.test/cb", "code_challenge": "a" * 43, "code_challenge_method": "S256"})
    req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
    codes = [httpx.post(f"{base_url}/login", data={"req": req, "password": "wrong"}).status_code for _ in range(9)]
    assert codes[0] == 401 and codes[-1] == 429
