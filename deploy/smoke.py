"""Smoke test a deployed instance: full OAuth sign-in, then add, list, report, delete.

    MCP_URL=https://....lambda-url.us-west-1.on.aws uv run python deploy/smoke.py
Reads the login password from ~/.config/task/mcp-login-password.
"""

import base64
import hashlib
import os
import secrets
import time
from urllib.parse import parse_qs, urlparse

import httpx

base = os.environ["MCP_URL"].rstrip("/")
password = open(os.path.expanduser("~/.config/task/mcp-login-password")).read().strip()
meta = httpx.get(f"{base}/.well-known/oauth-authorization-server", timeout=30).json()
redirect = "https://claude.ai/api/mcp/auth_callback"
cid = httpx.post(meta["registration_endpoint"], json={"redirect_uris": [redirect], "client_name": "smoke", "token_endpoint_auth_method": "none"}).json()["client_id"]
verifier = secrets.token_urlsafe(48)
challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
r = httpx.get(meta["authorization_endpoint"], params={"response_type": "code", "client_id": cid, "redirect_uri": redirect, "state": "s", "code_challenge": challenge, "code_challenge_method": "S256", "scope": "taskwarrior"})
req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
ok = httpx.post(f"{base}/login", data={"req": req, "password": password})
assert ok.status_code == 302, f"login failed: {ok.status_code} {ok.text[:200]}"
code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
tok = httpx.post(meta["token_endpoint"], data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "client_id": cid, "code_verifier": verifier}).json()
headers = {"Authorization": f"Bearer {tok['access_token']}", "Accept": "application/json, text/event-stream"}


def call(name, args, i):
    t = time.time()
    r = httpx.post(f"{base}/mcp", headers=headers, json={"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}, timeout=90)
    res = r.json()["result"]
    text = res["content"][0]["text"]
    status = "ERROR" if res.get("isError") else "ok"
    print(f"{name:10s} {time.time() - t:5.1f}s {status}  {text.splitlines()[0][:70]}")
    return res, text


res, text = call("tw_add", {"description": "smoke test task", "tags": ["admin"]}, 1)
uuid = None
if not res.get("isError"):
    import json
    uuid = json.loads(text)["uuid"]
call("tw_list", {"filter": "+admin"}, 2)
call("tw_report", {"report": "burndown.weekly"}, 3)
call("tw_time_summary", {"range": ":month"}, 5)
if uuid:
    call("tw_delete", {"tasks": f"uuid:{uuid}"}, 4)
if meta.get("revocation_endpoint"):
    httpx.post(meta["revocation_endpoint"], data={"token": tok["access_token"], "client_id": cid})
