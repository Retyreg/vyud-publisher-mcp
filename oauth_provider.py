"""OAuth 2.1 authorization server for the VYUD Publisher remote MCP connector.

Single-tenant by design: the only "user" this server will ever authenticate is
the Publisher account owner (``VYUD_EMAIL``). The ``/authorize`` step shows a
login form; the credentials are checked against the Publisher API's own
``POST /api/auth/login`` and MUST match ``VYUD_EMAIL`` exactly. This does not
grant the caller their own Publisher session — the MCP tools still call the
Publisher API using the server's own cached session (see ``server.py``). The
login gate exists only to keep this HTTPS endpoint from handing out MCP access
tokens to anyone who happens to find the URL.

Clients (Claude, or any other MCP client) register themselves dynamically
(RFC 7591) and get a public-client id — no client secret, PKCE required, per
the MCP spec. State is persisted in a small SQLite file so a service restart
or redeploy doesn't silently invalidate everyone's session.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import AnyUrl

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

ACCESS_TOKEN_TTL_SECONDS = 3600
AUTH_CODE_TTL_SECONDS = 300
DEFAULT_SCOPES = ["publisher"]


class VyudOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, db_path: str, publisher_base_url: str, owner_email: str):
        self._db_path = db_path
        self._publisher_base_url = publisher_base_url.rstrip("/")
        self._owner_email = owner_email.strip().lower()
        self._pending: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams]] = {}
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY,
                    info_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    code_challenge TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    redirect_uri_explicit INTEGER NOT NULL,
                    resource TEXT,
                    subject TEXT
                );
                CREATE TABLE IF NOT EXISTS access_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    expires_at REAL,
                    resource TEXT,
                    subject TEXT
                );
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    expires_at REAL,
                    subject TEXT
                );
                """
            )

    # -- credential check used by the /login route in server.py --------------

    async def verify_owner_login(self, email: str, password: str) -> bool:
        if email.strip().lower() != self._owner_email:
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{self._publisher_base_url}/api/auth/login",
                    json={"email": email, "password": password},
                )
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    # -- pending authorize sessions (in-memory, short-lived) ------------------

    def stash_pending(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        session_id = secrets.token_urlsafe(32)
        self._pending[session_id] = (client, params)
        return session_id

    def peek_pending(self, session_id: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        return self._pending.get(session_id)

    def complete_login(self, session_id: str, subject: str) -> str | None:
        """Mint an authorization code for a pending session and return the
        redirect URL, or None if the session is unknown/expired."""
        pending = self._pending.pop(session_id, None)
        if pending is None:
            return None
        client, params = pending
        code = secrets.token_urlsafe(32)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO auth_codes (code, client_id, scopes, expires_at, code_challenge, "
                "redirect_uri, redirect_uri_explicit, resource, subject) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    code,
                    client.client_id,
                    json.dumps(params.scopes or DEFAULT_SCOPES),
                    time.time() + AUTH_CODE_TTL_SECONDS,
                    params.code_challenge,
                    str(params.redirect_uri),
                    int(params.redirect_uri_provided_explicitly),
                    params.resource,
                    subject,
                ),
            )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # -- OAuthAuthorizationServerProvider protocol -----------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._conn() as conn:
            row = conn.execute("SELECT info_json FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate_json(row["info_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO clients (client_id, info_json) VALUES (?, ?)",
                (client_info.client_id, client_info.model_dump_json()),
            )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        session_id = self.stash_pending(client, params)
        return f"/login?session={session_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM auth_codes WHERE code = ?", (authorization_code,)).fetchone()
        if row is None:
            return None
        return AuthorizationCode(
            code=row["code"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_explicit"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        expires_at = time.time() + ACCESS_TOKEN_TTL_SECONDS
        with self._conn() as conn:
            conn.execute("DELETE FROM auth_codes WHERE code = ?", (authorization_code.code,))
            conn.execute(
                "INSERT INTO access_tokens (token, client_id, scopes, expires_at, resource, subject) "
                "VALUES (?,?,?,?,?,?)",
                (
                    access_token,
                    client.client_id,
                    json.dumps(authorization_code.scopes),
                    expires_at,
                    authorization_code.resource,
                    authorization_code.subject,
                ),
            )
            conn.execute(
                "INSERT INTO refresh_tokens (token, client_id, scopes, expires_at, subject) VALUES (?,?,?,?,?)",
                (refresh_token, client.client_id, json.dumps(authorization_code.scopes), None, authorization_code.subject),
            )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(authorization_code.scopes),
            refresh_token=refresh_token,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM refresh_tokens WHERE token = ?", (refresh_token,)).fetchone()
        if row is None:
            return None
        return RefreshToken(
            token=row["token"],
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if refresh_token.client_id != client.client_id:
            raise TokenError(error="invalid_grant", error_description="refresh token does not belong to this client")

        new_access_token = secrets.token_urlsafe(32)
        new_refresh_token = secrets.token_urlsafe(32)
        expires_at = time.time() + ACCESS_TOKEN_TTL_SECONDS
        with self._conn() as conn:
            # rotate: drop the old refresh token, any access tokens tied to it become
            # unreachable and simply expire naturally
            conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (refresh_token.token,))
            conn.execute(
                "INSERT INTO access_tokens (token, client_id, scopes, expires_at, resource, subject) "
                "VALUES (?,?,?,?,?,?)",
                (new_access_token, client.client_id, json.dumps(scopes), expires_at, None, refresh_token.subject),
            )
            conn.execute(
                "INSERT INTO refresh_tokens (token, client_id, scopes, expires_at, subject) VALUES (?,?,?,?,?)",
                (new_refresh_token, client.client_id, json.dumps(scopes), None, refresh_token.subject),
            )
        return OAuthToken(
            access_token=new_access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scopes),
            refresh_token=new_refresh_token,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM access_tokens WHERE token = ?", (token,)).fetchone()
        if row is None:
            return None
        if row["expires_at"] is not None and row["expires_at"] < time.time():
            with self._conn() as conn:
                conn.execute("DELETE FROM access_tokens WHERE token = ?", (token,))
            return None
        return AccessToken(
            token=row["token"],
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=int(row["expires_at"]) if row["expires_at"] else None,
            resource=row["resource"],
            subject=row["subject"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM access_tokens WHERE token = ?", (token.token,))
            conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (token.token,))
