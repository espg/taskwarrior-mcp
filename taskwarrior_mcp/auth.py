"""Single-user OAuth 2.1 authorization server for the MCP endpoint.

Claude's custom connectors speak OAuth with dynamic client registration and
PKCE. This provider implements just enough of that for one resource owner:
a login page that checks one password, short-lived access tokens and
rotating refresh tokens. State lives in a Store so it survives Lambda cold
starts (DynamoDB) or stays in memory for local runs.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "taskwarrior"
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
LOCKOUT_WINDOW = 900
LOCKOUT_MAX = 8


# ----- password hashing ----------------------------------------------------------
def hash_password(password: str, iterations: int = 600_000) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt, digest = encoded.split("$")
        assert algo == "pbkdf2_sha256"
    except (ValueError, AssertionError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
    return hmac.compare_digest(dk.hex(), digest)


# ----- stores ----------------------------------------------------------------------
class Store:
    """kind/key -> dict, with expiry. Expired entries read as missing."""

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def put(self, kind: str, key: str, value: dict[str, Any], ttl: int | None) -> None:
        raise NotImplementedError

    def delete(self, kind: str, key: str) -> None:
        raise NotImplementedError


class MemoryStore(Store):
    def __init__(self) -> None:
        self._d: dict[tuple[str, str], tuple[float | None, dict[str, Any]]] = {}

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        item = self._d.get((kind, key))
        if not item:
            return None
        exp, value = item
        if exp is not None and exp < time.time():
            del self._d[(kind, key)]
            return None
        return value

    def put(self, kind: str, key: str, value: dict[str, Any], ttl: int | None) -> None:
        self._d[(kind, key)] = (time.time() + ttl if ttl else None, value)

    def delete(self, kind: str, key: str) -> None:
        self._d.pop((kind, key), None)


class DynamoStore(Store):
    """One table, string partition key `pk`, TTL attribute `ttl`."""

    def __init__(self, table: str, region: str | None = None) -> None:
        import boto3  # imported lazily so local runs don't need it configured

        self._t = boto3.resource("dynamodb", region_name=region).Table(table)

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        item = self._t.get_item(Key={"pk": f"{kind}#{key}"}, ConsistentRead=True).get("Item")
        if not item:
            return None
        ttl = item.get("ttl")
        if ttl is not None and int(ttl) < time.time():  # DynamoDB expiry is lazy
            return None
        return json.loads(item["data"])

    def put(self, kind: str, key: str, value: dict[str, Any], ttl: int | None) -> None:
        item: dict[str, Any] = {"pk": f"{kind}#{key}", "data": json.dumps(value)}
        if ttl:
            item["ttl"] = int(time.time()) + ttl
        self._t.put_item(Item=item)

    def delete(self, kind: str, key: str) -> None:
        self._t.delete_item(Key={"pk": f"{kind}#{key}"})


def store_from_env() -> Store:
    table = os.environ.get("MCP_TOKEN_TABLE")
    if table:
        return DynamoStore(table, os.environ.get("AWS_REGION"))
    return MemoryStore()


# ----- provider --------------------------------------------------------------------
class SingleUserProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, issuer_url: str, password_hash: str, store: Store) -> None:
        self.issuer_url = issuer_url.rstrip("/")
        self.password_hash = password_hash
        self.store = store

    # clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.store.get("client", client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.put("client", client_info.client_id, client_info.model_dump(mode="json"), None)

    # authorization: park the request and send the browser to /login
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req = secrets.token_urlsafe(24)
        self.store.put(
            "login",
            req,
            {"client_id": client.client_id, "params": params.model_dump(mode="json")},
            LOGIN_TTL,
        )
        return f"{self.issuer_url}/login?{urlencode({'req': req})}"

    def _client_ip(self, request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def _locked(self, ip: str) -> bool:
        rec = self.store.get("fail", ip) or {"n": 0}
        return rec["n"] >= LOCKOUT_MAX

    def _record_failure(self, ip: str) -> None:
        rec = self.store.get("fail", ip) or {"n": 0}
        self.store.put("fail", ip, {"n": rec["n"] + 1}, LOCKOUT_WINDOW)

    async def login_page(self, request: Request) -> Response:
        req = request.query_params.get("req", "")
        if not self.store.get("login", req):
            return HTMLResponse(_page("This sign-in link has expired. Start again from the connector."), 400)
        return HTMLResponse(_page(_form(req)))

    async def login_submit(self, request: Request) -> Response:
        form = await request.form()
        req = str(form.get("req", ""))
        password = str(form.get("password", ""))
        ip = self._client_ip(request)
        pending = self.store.get("login", req)
        if not pending:
            return HTMLResponse(_page("This sign-in link has expired. Start again from the connector."), 400)
        if self._locked(ip):
            return HTMLResponse(_page("Too many attempts. Try again in 15 minutes."), 429)
        if not verify_password(password, self.password_hash):
            self._record_failure(ip)
            return HTMLResponse(_page(_form(req, error="Wrong password.")), 401)

        self.store.delete("login", req)
        params = AuthorizationParams.model_validate(pending["params"])
        code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=time.time() + CODE_TTL,
            client_id=pending["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="owner",
        )
        self.store.put("code", code, auth_code.model_dump(mode="json"), CODE_TTL)
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

    # codes and tokens
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        data = self.store.get("code", authorization_code)
        if not data or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode.model_validate(data)

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = int(time.time())
        self.store.put(
            "access",
            access,
            AccessToken(token=access, client_id=client_id, scopes=scopes, expires_at=now + ACCESS_TTL, resource=resource, subject="owner").model_dump(mode="json"),
            ACCESS_TTL,
        )
        self.store.put(
            "refresh",
            refresh,
            RefreshToken(token=refresh, client_id=client_id, scopes=scopes, expires_at=now + REFRESH_TTL, resource=resource, subject="owner").model_dump(mode="json"),
            REFRESH_TTL,
        )
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        self.store.delete("code", authorization_code.code)
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        data = self.store.get("refresh", refresh_token)
        if not data or data["client_id"] != client.client_id:
            return None
        return RefreshToken.model_validate(data)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        self.store.delete("refresh", refresh_token.token)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self.store.get("access", token)
        return AccessToken.model_validate(data) if data else None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        self.store.delete(kind, token.token)

    async def exchange_identity_assertion(self, client: OAuthClientInformationFull, params: IdentityAssertionParams) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "identity assertions are not supported")


# ----- html ------------------------------------------------------------------------
def _form(req: str, error: str | None = None) -> str:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return f"""
      <h1>Taskwarrior</h1>
      <p>Sign in to let the connector read and change your tasks.</p>
      {err}
      <form method="post" action="/login">
        <input type="hidden" name="req" value="{html.escape(req)}">
        <input type="password" name="password" placeholder="Password" autofocus required>
        <button type="submit">Sign in</button>
      </form>"""


def _page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Taskwarrior sign-in</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{{font:16px/1.5 system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem;color:#222}}
 input,button{{font:inherit;padding:.6rem .8rem;width:100%;box-sizing:border-box;margin:.3rem 0}}
 button{{background:#2a5db0;color:#fff;border:0;border-radius:6px;cursor:pointer}}
 .err{{color:#b00020}}
</style></head><body>{body}</body></html>"""
