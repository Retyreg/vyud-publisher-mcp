"""Vyud MCP server.

A thin, read-mostly MCP wrapper around the **Vyud** REST API
(`vyud.app`). It lets an agent generate a weekly content plan with
the Publisher's own LLMs and schedule a whole week of posts for autoposting via
the Publisher's existing APScheduler — without touching the backend.

Transport: stdio. Server name: ``vyud_publisher_mcp``.

The contract below was verified against the live API and the backend source
(``Retyreg/VYUD-AI-Scheduler``, v2.1.0):

  * ``GET  /health``                     -> {"status","version"}        (no auth)
  * ``GET  /api/ai/models``              -> [{id,name,provider,...}]     (no auth)
  * ``GET  /api/accounts/``              -> [{id,name,platform,...}]     (auth)
  * ``POST /api/ai/content-plan``        -> {plan,week_summary,is_json}  (auth, costs credits)
  * ``POST /api/ai/expand-plan-item``    -> {content,...}                (auth, costs credits)
  * ``POST /api/ai/generate-image``      -> {url,prompt,persistent}      (auth, costs credits)
  * ``GET  /api/posts/``                 -> [post,...]                   (auth)
  * ``POST /api/posts/``                 -> post                         (auth)
  * ``GET  /api/posts/{id}``             -> post                         (auth)
  * ``PATCH /api/posts/{id}``            -> post                         (auth)
  * ``DELETE /api/posts/{id}``           -> 204                          (auth)
  * ``POST /api/posts/{id}/draft``       -> post                         (auth)
  * ``POST /api/posts/{id}/publish``     -> result                       (auth)

Auth is a Supabase JWT passed as ``Authorization: Bearer <token>`` — supply it
via ``VYUD_API_TOKEN``. ``/health`` and ``/api/ai/models`` work without it.

Two facts from the backend that drive the scheduling tools:
  * The scheduler publishes posts where ``status == "scheduled"`` AND
    ``scheduled_at <= now`` — so a scheduled post needs a *future*, tz-aware
    ``scheduled_at`` (otherwise it fires on the very next tick).
  * Publishing resolves the channel/credentials from ``account_id``; with no
    account the provider gets ``{}`` and the post can never publish. So
    ``account_id`` is effectively REQUIRED for any post meant to autopost.

A post can only be edited / rescheduled / reverted-to-draft / deleted while it
is still ``draft`` or ``scheduled``. Once the scheduler claims it
(``publishing``) or it is ``published``/``retrying``/``failed``, these
mutations are rejected with 409 — the backend closes the TOCTOU window against
an in-flight publish rather than yanking a post out from under it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import time
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Optional, Union
from zoneinfo import ZoneInfo

import pathlib

import httpx

try:  # Optional: load the .env next to this file, regardless of the cwd the
    # host (e.g. Claude Desktop) launches us from. Never required.
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:  # pragma: no cover - dotenv is optional
    pass

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

# ─── Configuration (secrets only via env, never hardcoded) ───────────────────

BASE_URL = os.getenv("VYUD_PUBLISHER_BASE_URL", "https://vyud.app").rstrip("/")
API_PREFIX = "/" + os.getenv("VYUD_API_PREFIX", "/api").strip("/")
API_TOKEN = os.getenv("VYUD_API_TOKEN")  # explicit Supabase JWT; optional override / quick test
DEFAULT_TZ = os.getenv("VYUD_DEFAULT_TZ", "Europe/Moscow")
HTTP_TIMEOUT = float(os.getenv("VYUD_HTTP_TIMEOUT", "60"))

# Auto-login: the Publisher access token lives ~1h, and POST /api/auth/login
# returns ONLY an access token (no refresh token), so we keep credentials and
# re-login through the Publisher's own endpoint when the cached token nears
# expiry. All optional — if unset, the server falls back to VYUD_API_TOKEN (or
# runs open endpoints only).
VYUD_EMAIL = os.getenv("VYUD_EMAIL")
VYUD_PASSWORD = os.getenv("VYUD_PASSWORD")
SESSION_FILE = os.getenv("VYUD_SESSION_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".supabase_session.json"
)

# ─── Transport ─────────────────────────────────────────────────────────────
# Default is stdio (Code/Desktop-chat, unchanged). Set
# VYUD_MCP_TRANSPORT=streamable-http to run this as the public remote MCP
# connector instead, behind a reverse proxy that terminates TLS.
# VYUD_MCP_PUBLIC_URL is the externally-visible https:// origin (used as the
# OAuth issuer/resource identifiers) — NOT the same thing as
# VYUD_PUBLISHER_BASE_URL, which is the Publisher API this server wraps.
TRANSPORT = os.getenv("VYUD_MCP_TRANSPORT", "stdio")
MCP_HOST = os.getenv("VYUD_MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("VYUD_MCP_PORT", "8000"))
MCP_PUBLIC_URL = os.getenv("VYUD_MCP_PUBLIC_URL", "").rstrip("/")

LOGIN_FORM = """<!doctype html>
<html><head><meta charset="utf-8"><title>Vyud — Sign in</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0b0d12;color:#e6e6e6;display:flex;
     align-items:center;justify-content:center;height:100vh;margin:0}}
form{{background:#151822;padding:2rem 2.5rem;border-radius:12px;width:320px;
     box-shadow:0 8px 24px rgba(0,0,0,.4)}}
h1{{font-size:1.05rem;margin:0 0 1.2rem;font-weight:600}}
label{{display:block;font-size:.85rem;margin:.8rem 0 .3rem;color:#9aa4b2}}
input{{width:100%;padding:.6rem .7rem;border-radius:8px;border:1px solid #2a2f3a;
      background:#0e1117;color:#e6e6e6;box-sizing:border-box;font-size:.95rem}}
button{{width:100%;margin-top:1.4rem;padding:.7rem;border:0;border-radius:8px;
       background:#5b8def;color:#fff;font-size:.95rem;cursor:pointer}}
.err{{color:#f97066;font-size:.85rem;margin-top:.8rem}}
</style></head><body>
<form method="post" action="/login?session={session}">
<h1>Vyud — sign in to authorize this connector</h1>
<label>Email</label><input type="email" name="email" required autofocus>
<label>Password</label><input type="password" name="password" required>
{error}
<button type="submit">Sign in</button>
</form></body></html>"""

EXPIRED_HTML = "<h1>Link expired</h1><p>Start adding the connector again in Claude.</p>"

if TRANSPORT == "streamable-http":
    if not MCP_PUBLIC_URL:
        raise RuntimeError("VYUD_MCP_PUBLIC_URL is required when VYUD_MCP_TRANSPORT=streamable-http")
    if not VYUD_EMAIL:
        raise RuntimeError("VYUD_EMAIL is required when VYUD_MCP_TRANSPORT=streamable-http (it gates the OAuth login)")

    from urllib.parse import urlparse

    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
    from mcp.server.transport_security import TransportSecuritySettings

    from oauth_provider import VyudOAuthProvider

    _public_host = urlparse(MCP_PUBLIC_URL).netloc  # e.g. "vyud.app/mcp" (no port -> https default)

    oauth_provider = VyudOAuthProvider(
        db_path=os.getenv(
            "VYUD_MCP_OAUTH_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "oauth.sqlite3")
        ),
        publisher_base_url=BASE_URL,
        owner_email=VYUD_EMAIL,
    )

    mcp = FastMCP(
        "vyud_publisher_mcp",
        host=MCP_HOST,
        port=MCP_PORT,
        auth_server_provider=oauth_provider,
        auth=AuthSettings(
            issuer_url=MCP_PUBLIC_URL,
            resource_server_url=MCP_PUBLIC_URL,
            client_registration_options=ClientRegistrationOptions(enabled=True, default_scopes=["publisher"]),
            revocation_options=RevocationOptions(enabled=True),
        ),
        # The default DNS-rebinding guard only allows Host: 127.0.0.1 — but
        # requests arrive through the reverse proxy with the public Host
        # header, so it must be explicitly allow-listed here.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[_public_host, MCP_HOST + ":*"],
            allowed_origins=[MCP_PUBLIC_URL],
        ),
    )

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request):
        session_id = request.query_params.get("session", "")
        pending = oauth_provider.peek_pending(session_id)
        if pending is None:
            return HTMLResponse(EXPIRED_HTML, status_code=400)

        if request.method == "GET":
            return HTMLResponse(LOGIN_FORM.format(session=session_id, error=""))

        form = await request.form()
        email = (form.get("email") or "").strip()
        password = form.get("password") or ""
        if not await oauth_provider.verify_owner_login(email, password):
            return HTMLResponse(
                LOGIN_FORM.format(session=session_id, error='<p class="err">Invalid email or password.</p>'),
                status_code=401,
            )
        redirect_url = oauth_provider.complete_login(session_id, subject=email)
        if redirect_url is None:
            return HTMLResponse(EXPIRED_HTML, status_code=400)
        return RedirectResponse(redirect_url, status_code=302)

else:
    mcp = FastMCP("vyud_publisher_mcp")

# Shared async client, created lazily so import never does network/IO.
_client: Optional[httpx.AsyncClient] = None


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
    return _client


class ApiError(Exception):
    """Normalized API failure carrying an HTTP-ish status and a short detail."""

    def __init__(self, status: int | None, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(f"{status}: {detail}")


# ─── Token manager (access-token auto-login) ─────────────────────────────────
#
# A Publisher access token lives ~1h and there is no refresh endpoint, so we
# cache the token (with its expiry) and re-login via POST /api/auth/login when
# it nears expiry. Precedence:
#   1. A still-valid explicit VYUD_API_TOKEN (manual override / quick test).
#   2. A cached access token from the session file, if not near expiry.
#   3. A fresh login with VYUD_EMAIL / VYUD_PASSWORD.
# If none are configured, auth headers are simply omitted (open endpoints work).

_token_lock = asyncio.Lock()
_session_cache: Optional[dict[str, Any]] = None


def _jwt_exp(token: str | None) -> Optional[int]:
    """Read the ``exp`` claim from a JWT without verifying the signature."""
    if not token:
        return None
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return int(json.loads(base64.urlsafe_b64decode(seg)).get("exp"))
    except Exception:
        return None


def _load_session() -> Optional[dict[str, Any]]:
    global _session_cache
    if _session_cache is not None:
        return _session_cache
    try:
        with open(SESSION_FILE) as f:
            _session_cache = json.load(f)
            return _session_cache
    except Exception:
        return None


def _save_session(sess: dict[str, Any]) -> None:
    global _session_cache
    _session_cache = sess
    try:
        with open(SESSION_FILE, "w") as f:
            json.dump(sess, f)
        os.chmod(SESSION_FILE, 0o600)  # cached access token — keep it private
    except Exception:
        pass


async def _login() -> dict[str, Any]:
    if not (VYUD_EMAIL and VYUD_PASSWORD):
        raise ApiError(None, "Auto-login not configured: set VYUD_EMAIL and VYUD_PASSWORD")
    client = await _get_client()
    resp = await client.post(
        f"{BASE_URL}{API_PREFIX}/auth/login",
        json={"email": VYUD_EMAIL, "password": VYUD_PASSWORD},
        headers={"Accept": "application/json"},
    )
    if resp.status_code != 200:
        raise ApiError(resp.status_code, f"Publisher login failed: {resp.text[:200]}")
    data = resp.json()
    access = data.get("access_token")
    if not access:
        raise ApiError(None, "Login succeeded but returned no access_token")
    exp = _jwt_exp(access) or (int(time.time()) + int(data.get("expires_in") or 3600))
    sess = {"access_token": access, "expires_at": exp}
    _save_session(sess)
    return sess


async def _get_access_token() -> Optional[str]:
    """Return a valid access token, logging in if needed, or None if no auth set."""
    # 1) Explicit token wins while it is still comfortably valid.
    if API_TOKEN:
        exp = _jwt_exp(API_TOKEN)
        if exp is None or exp - time.time() > 60:
            return API_TOKEN
    # 2/3) Cached token, re-login when near expiry. Serialized so concurrent
    #      tool calls trigger only one login.
    if not (VYUD_EMAIL and VYUD_PASSWORD):
        return API_TOKEN  # no auto-login configured; may be an expired manual token or None
    async with _token_lock:
        sess = _load_session()
        access = sess.get("access_token") if sess else None
        exp = _jwt_exp(access)
        if access and exp and exp - time.time() > 60:
            return access
        sess = await _login()
        return sess["access_token"]


async def _auth_headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    try:
        token = await _get_access_token()
    except ApiError:
        token = API_TOKEN  # refresh misconfigured — fall back to any explicit token
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _handle_api_error(exc: Exception) -> ApiError:
    """Map any request/HTTP failure to a single ApiError shape."""
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        detail = resp.text or resp.reason_phrase
        try:
            body = resp.json()
            detail = body.get("detail", body) if isinstance(body, dict) else body
        except Exception:
            pass
        if resp.status_code == 401:
            detail = (
                "Unauthorized (401). Set VYUD_API_TOKEN to a valid Supabase JWT "
                f"for this endpoint. Server said: {detail}"
            )
        return ApiError(resp.status_code, str(detail)[:800])
    if isinstance(exc, httpx.RequestError):
        return ApiError(None, f"Network error contacting {BASE_URL}: {exc}")
    return ApiError(None, str(exc))


async def _request(
    method: str,
    path: str,
    *,
    prefixed: bool = True,
    json_body: Any | None = None,
    params: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> Any:
    """Issue one request and return parsed JSON, or raise ApiError.

    ``prefixed`` controls whether ``API_PREFIX`` is inserted: ``/health`` and
    ``/openapi.json`` live at the site root, everything else under ``/api``.
    ``timeout`` overrides ``VYUD_HTTP_TIMEOUT`` for this call only — needed
    for endpoints whose backend budget exceeds the shared client's default
    (e.g. image generation, which opens its own 90s upstream call plus a
    Supabase Storage upload).
    """
    url = f"{BASE_URL}{API_PREFIX if prefixed else ''}{path}"
    client = await _get_client()
    try:
        resp = await client.request(
            method, url, json=json_body, params=params, headers=await _auth_headers(),
            timeout=timeout if timeout is not None else HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        if not resp.content:
            return None
        return resp.json()
    except Exception as exc:  # noqa: BLE001 - normalized below
        raise _handle_api_error(exc)


def _err(exc: ApiError) -> dict[str, Any]:
    return {"ok": False, "error": exc.detail, "status": exc.status}


# ─── Read-only tools ─────────────────────────────────────────────────────────


@mcp.tool(
    annotations=ToolAnnotations(title="Publisher health", readOnlyHint=True, openWorldHint=True)
)
async def vyud_health() -> dict[str, Any]:
    """Check the Publisher API is up, plus the caller's queue counters.

    GET /health (no auth) and, best-effort, GET /api/posts/stats (auth):
    ``queue.counts`` per status and ``queue.failed_by_account`` so one broken
    account (a closed VK wall, an expired token) is visible as a single loud
    number rather than smeared across the failed total. Archived posts are
    counted under their own key, never inside ``failed``. If the stats call
    fails (e.g. auth), health is still reported and ``queue`` carries the
    error instead.

    Also best-effort: ``tg_stats`` — the Telegram stats collector's liveness
    (GET /api/analytics/tg/status). ``tg_stats.last_capture_at`` is the last
    successful MTProto collection; ``tg_stats.stale=true`` plus a ``warning``
    means no collection for over 24h (timer vyud-tg-stats on the VPS is dead,
    or the Telethon session needs a re-login — see docs/tg-stats-collector.md
    in the backend repo).
    """
    try:
        data = await _request("GET", "/health", prefixed=False)
    except ApiError as exc:
        return _err(exc)
    result: dict[str, Any] = {"ok": True, **(data if isinstance(data, dict) else {"data": data})}
    try:
        result["queue"] = await _request("GET", "/posts/stats")
    except ApiError as exc:
        result["queue"] = {"error": exc.detail, "status": exc.status}
    try:
        result["tg_stats"] = await _request("GET", "/analytics/tg/status")
    except ApiError as exc:
        result["tg_stats"] = {"error": exc.detail, "status": exc.status}
    return result


@mcp.tool(
    annotations=ToolAnnotations(title="List AI models", readOnlyHint=True, openWorldHint=True)
)
async def vyud_list_models() -> dict[str, Any]:
    """List LLMs available for generation. GET /api/ai/models (no auth required).

    Returns each model's ``id`` (use it as the ``model`` argument elsewhere),
    plus ``name``, ``provider`` and a short ``description``.
    """
    try:
        data = await _request("GET", "/ai/models")
        return {"ok": True, "count": len(data) if isinstance(data, list) else 0, "models": data}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(title="List accounts", readOnlyHint=True, openWorldHint=True)
)
async def vyud_list_accounts() -> dict[str, Any]:
    """List connected publishing accounts. GET /api/accounts/ (auth required).

    Returns ``id`` + ``platform`` (telegram/linkedin/vk/instagram/x/ok/blog/dzen) + ``name``
    and the last health-check status. Use an account ``id`` as ``account_id``
    when scheduling — it determines which channel a post publishes to.
    """
    try:
        data = await _request("GET", "/accounts/")
        accounts = [
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "platform": a.get("platform"),
                "last_check_ok": a.get("last_check_ok"),
                "last_check_error": a.get("last_check_error"),
            }
            for a in (data or [])
        ]
        return {"ok": True, "count": len(accounts), "accounts": accounts}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(title="List posts", readOnlyHint=True, openWorldHint=True)
)
async def vyud_list_posts(
    limit: int = 50,
    offset: int = 0,
    status: Optional[str] = None,
    platform: Optional[str] = None,
) -> dict[str, Any]:
    """List the caller's posts, newest first. GET /api/posts/ (auth required).

    The backend filters by ``status``/``platform`` only (no server-side
    pagination), so ``limit``/``offset`` are applied client-side here.
    ``status`` is one of draft / scheduled / publishing / published / retrying /
    failed / archived. Archived posts are hidden unless you ask for
    ``status="archived"`` explicitly — they are written off, not queued.
    """
    params: dict[str, Any] = {}
    if status:
        params["status"] = status
    if platform:
        params["platform"] = platform
    try:
        data = await _request("GET", "/posts/", params=params or None)
        rows = data or []
        total = len(rows)
        page = rows[offset : offset + limit] if limit else rows[offset:]
        return {"ok": True, "total": total, "limit": limit, "offset": offset, "posts": page}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(title="Inspect OpenAPI", readOnlyHint=True, openWorldHint=True)
)
async def vyud_inspect_api() -> dict[str, Any]:
    """Fetch the live OpenAPI schema to verify the contract at runtime.

    Note: the production deployment serves a SPA at the root and disables the
    docs, so this commonly returns ``available: false``. It still works against
    a local/dev backend where ``/openapi.json`` is exposed.
    """
    for path, prefixed in (("/openapi.json", False), ("/openapi.json", True)):
        try:
            client = await _get_client()
            url = f"{BASE_URL}{API_PREFIX if prefixed else ''}{path}"
            resp = await client.get(url, headers=await _auth_headers())
            if resp.status_code == 200 and "json" in resp.headers.get("content-type", ""):
                schema = resp.json()
                return {
                    "ok": True,
                    "available": True,
                    "source": url,
                    "paths": sorted((schema.get("paths") or {}).keys()),
                    "info": schema.get("info"),
                }
        except Exception:
            continue
    return {
        "ok": True,
        "available": False,
        "note": "OpenAPI not exposed by this deployment (SPA serves root). "
        "Contract is documented in server.py.",
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Telegram channel stats", readOnlyHint=True, openWorldHint=True
    )
)
async def vyud_channel_stats(
    channels: Optional[list[str]] = None,
    since: Optional[str] = None,
) -> dict[str, Any]:
    """Own Telegram channel analytics: subscribers and views over a period.

    GET /api/analytics/tg/channels (auth). Data comes from Publisher's own
    MTProto collector (timer vyud-tg-stats, every 6h) — not from t.me previews
    or TGStat, so it is fresh and covers posts published outside Publisher too.

    Per channel: ``subscribers_start`` / ``subscribers_end`` (first/last
    snapshot inside the period), ``subscribers_delta``, ``posts_in_period``,
    ``views_sum`` / ``forwards_sum`` / ``reactions_sum`` over the freshest
    measurement of each post published in the period.

    ``since``: YYYY-MM-DD or ISO-8601, default 7 days ago. ``channels``:
    usernames without '@' (e.g. ["vyud_ai"]), default all collected channels.
    Read-only — safe for scheduled/unattended runs.
    """
    params: dict[str, Any] = {}
    if since:
        params["since"] = since
    if channels:
        params["channels"] = ",".join(channels)
    try:
        data = await _request("GET", "/analytics/tg/channels", params=params or None)
        return {"ok": True, **(data if isinstance(data, dict) else {"data": data})}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Telegram post stats", readOnlyHint=True, openWorldHint=True
    )
)
async def vyud_post_stats(
    since: Optional[str] = None,
    channel: Optional[str] = None,
    post_ids: Optional[list[str]] = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Per-post Telegram metrics: views, forwards, replies, reactions.

    GET /api/analytics/tg/posts (auth). Each post carries its latest
    measurement from the MTProto collector, a ``link`` (t.me/...), and —
    when it was published through Publisher — its ``post_id`` (matched via
    the account's channel and ``platform_post_id``; null for posts made
    outside Publisher).

    ``since``: YYYY-MM-DD or ISO-8601, default 7 days ago (filters by publish
    date). ``channel``: one username without '@'. ``post_ids``: Publisher post
    ids — return only those posts; without an explicit ``since`` the whole
    history is searched, not just the last week. Read-only — safe for
    scheduled runs.
    """
    params: dict[str, Any] = {"limit": limit}
    if since:
        params["since"] = since
    if channel:
        params["channel"] = channel
    if post_ids:
        params["post_ids"] = ",".join(post_ids)
    try:
        data = await _request("GET", "/analytics/tg/posts", params=params)
        return {"ok": True, **(data if isinstance(data, dict) else {"data": data})}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Dzen channel stats", readOnlyHint=True, openWorldHint=True
    )
)
async def vyud_dzen_stats(
    since: Optional[str] = None,
    include_points: bool = False,
) -> dict[str, Any]:
    """Dzen channel analytics: subscribers and views over a period.

    GET /api/analytics/dzen/channels (auth). One entry per connected Dzen
    account of the caller. Data comes from Publisher's collector (timer
    vyud-dzen-stats, every 3h), which reads the PUBLIC channel page — no login
    to Dzen. Hence ``views`` is the sum over the publication cards visible on
    that page, not the whole channel archive: read it as a trend, and expect
    it to dip when old cards scroll off the page.

    Per channel: ``subscribers_start`` / ``subscribers_end`` (first/last
    measurement in the period), ``subscribers_delta``, the same three for
    ``views``, ``publications_seen``, ``last_capture_at``, ``source``
    ("json" = page data, "text" = fallback parse of the page text) and
    ``stale`` (+ ``warning``) when there is no measurement for over 24h.
    There are no per-publication Dzen stats — Dzen exposes none publicly.

    ``since``: YYYY-MM-DD or ISO-8601, default 7 days ago. ``include_points``:
    also return every measurement (``points``) — off by default, since a
    90-day period is ~700 rows per channel. Read-only — safe for scheduled runs.
    """
    params: dict[str, Any] = {}
    if since:
        params["since"] = since
    try:
        data = await _request("GET", "/analytics/dzen/channels", params=params or None)
    except ApiError as exc:
        return _err(exc)
    if not isinstance(data, dict):
        return {"ok": True, "data": data}
    channels = data.get("channels") or []
    if not include_points:
        channels = [{k: v for k, v in ch.items() if k != "points"} for ch in channels]
    result: dict[str, Any] = {"ok": True, **data, "channels": channels}
    if not channels:
        result["note"] = "no Dzen accounts connected — add one in Publisher: Settings → Add → Дзен"
    return result


# ─── Generation ──────────────────────────────────────────────────────────────


@mcp.tool(
    annotations=ToolAnnotations(
        title="Generate content plan", readOnlyHint=False, destructiveHint=False, openWorldHint=True
    )
)
async def vyud_generate_content_plan(
    topic: str,
    days: int = 7,  # accepted for compatibility, ignored — see docstring
    platform: str = "telegram",
    model: str = "llama-3.3-70b-versatile",
    language: str = "ru",
    tone: str = "professional",
    audience: Optional[str] = None,
    context: Optional[str] = None,
) -> dict[str, Any]:
    """Generate a content plan with the Publisher's LLM. POST /api/ai/content-plan.

    Always returns a **fixed 7-day week (Mon–Sun)** — the Publisher's plan
    prompt is built around that week and cannot produce another length.

    Auth required; this *costs credits* on the Publisher side: a flat 7 credits
    per plan (one per day of the week it returns), unless the user has their own
    provider key. Returns the raw plan for review — does NOT create any posts.
    Each plan item typically carries ``day, weekday, format, topic, hook,
    outline, cta, hashtags`` but the exact shape is LLM/prompt-driven; check
    ``is_json`` before relying on structure.

    ``days`` is accepted only for backwards compatibility and is IGNORED — it
    is not sent to the API. Asking for 30 days does not produce 30 days, and
    (since 2026-07-28) no longer costs 30 credits either.
    """
    body = {
        "topic": topic,
        "platform": platform,
        "model": model,
        "language": language,
        "tone": tone,
    }
    if audience:
        body["audience"] = audience
    if context:
        body["context"] = context
    try:
        data = await _request("POST", "/ai/content-plan", json_body=body)
        return {"ok": True, **(data if isinstance(data, dict) else {"data": data})}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Generate an image", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
)
async def vyud_generate_image(
    prompt: str,
    platform: str = "telegram",
    post_id: Optional[str] = None,
) -> dict[str, Any]:
    """Generate an image and get a permanent URL. POST /api/ai/generate-image (auth).

    Generates via the Publisher's image provider (OpenRouter: FLUX / Gemini
    image models) and persists it to Supabase Storage, returning a permanent
    ``url``. This *costs credits* (5 per image) — charged up front, refunded
    automatically if generation fails. ``platform`` only picks the aspect
    ratio (telegram/vk/instagram -> 1:1, linkedin -> 16:9); it does not
    restrict which post the image can be attached to.

    If ``post_id`` is given, immediately PATCHes that post's ``image_url`` to
    the new URL — equivalent to calling ``vyud_update_post`` right after, so a
    single call can generate-and-attach in one step when planning a post.
    Only draft/scheduled posts accept the update; a claimed/sent post 409s on
    that PATCH, but the image itself is still generated and its URL returned
    (see ``post_update_error``).
    """
    try:
        # Longer than VYUD_HTTP_TIMEOUT's default (60s): the backend opens its
        # own 90s upstream OpenRouter call plus a Supabase Storage upload, so
        # the true budget for this endpoint exceeds the shared client's
        # default. A too-short timeout here would abandon a call that keeps
        # running (and stays charged) server-side — see README.
        data = await _request(
            "POST", "/ai/generate-image", json_body={"prompt": prompt, "platform": platform}, timeout=150.0
        )
    except ApiError as exc:
        return _err(exc)

    url = (data or {}).get("url")
    result: dict[str, Any] = {"ok": True, "url": url, "prompt": (data or {}).get("prompt", prompt)}

    if post_id and url:
        try:
            post = await _request("PATCH", f"/posts/{post_id}", json_body={"image_url": url})
            result["post_id"] = post.get("id")
            result["post_status"] = post.get("status")
        except ApiError as exc:
            result["post_update_error"] = exc.detail

    return result


@mcp.tool(
    annotations=ToolAnnotations(
        title="Upload a file", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
)
async def vyud_upload_file(
    filename: str,
    text: Optional[str] = None,
    path: Optional[str] = None,
) -> dict[str, Any]:
    """Upload a file and get a permanent URL. POST /api/media/upload-document (auth).

    This is how a file gets attached to a post: upload it here, then pass the
    returned ``{"url", "filename", "size"}`` in ``attachments`` on
    ``vyud_schedule_post`` / ``vyud_update_post``. Telegram sends each
    attachment as its own message replying to the published post — which is
    exactly the "file in the next message" pattern posts often promise.

    Pass either ``text`` (the file's contents, for something you just wrote —
    the only form the remote connector accepts) or ``path`` (a local file,
    stdio transport only; over the remote connector it is refused). ``filename`` is what
    the channel displays, so give it the real name (e.g.
    ``llm-audit-prompt.md``) — the storage key is a uuid and would otherwise
    show up in its place. Allowed: md, txt, csv, json, pdf, doc(x), xls(x),
    ppt(x), zip; max 20MB. Free — no credits are charged.
    """
    if (text is None) == (path is None):
        return {"ok": False, "error": "pass exactly one of `text` or `path`"}

    if path is not None:
        # `path` reads the filesystem of whatever machine this process runs on.
        # Over stdio that is the caller's own machine — fine. As the remote
        # connector it is the server, where an authenticated caller could name
        # any readable file (.env, keys, another tenant's data) and have it
        # uploaded to a permanent public URL and posted into a channel. So the
        # branch exists only on stdio.
        if TRANSPORT != "stdio":
            return {
                "ok": False,
                "error": "`path` is unavailable over the remote connector — pass the file's contents as `text`",
            }
        try:
            data = pathlib.Path(path).expanduser().read_bytes()
        except OSError as exc:
            return {"ok": False, "error": f"could not read {path!r}: {exc}"}
    else:
        data = text.encode("utf-8")

    url = f"{BASE_URL}{API_PREFIX}/media/upload-document"
    client = await _get_client()
    try:
        resp = await client.post(
            url,
            files={"file": (filename, data, "application/octet-stream")},
            headers=await _auth_headers(),
            timeout=120.0,
        )
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:  # noqa: BLE001 - normalized below
        return _err(_handle_api_error(exc))

    return {
        "ok": True,
        "url": body.get("url"),
        "filename": body.get("filename", filename),
        "size": body.get("size", len(data)),
        "attachment": {
            "url": body.get("url"),
            "filename": body.get("filename", filename),
            "size": body.get("size", len(data)),
        },
    }


# ─── Blog articles (platform="blog") ─────────────────────────────────────────
# An article carries two fields a flat social post has no room for: its
# headline and the slug its URL is built from (``/{locale}/blog/{slug}``). The
# backend keeps both in the post's ``blog_meta`` JSON and refuses to *schedule*
# a blog post that is missing either — see ``_require_blog_meta`` in
# backend/routers/posts.py of Retyreg/VYUD-AI-Scheduler.

# The same shape the backend enforces: lowercase latin, digits, single hyphens
# between them. Checked here as well so a Cyrillic or Title-Cased slug comes
# back as a pointed message instead of a 400 round-trip.
BLOG_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _blog_slug_error(slug: str) -> Optional[str]:
    """Why ``slug`` can't be used in an article URL, or None if it can."""
    if not BLOG_SLUG_RE.match(slug):
        return (
            f"slug {slug!r} can't go in an article URL: lowercase latin letters, digits "
            "and single hyphens between them (e.g. 'kak-ya-perestal-boyatsya-evals'). "
            "Transliterate a Russian title rather than passing it through."
        )
    return None


# ─── Dzen publications (platform="dzen") ─────────────────────────────────────
# Dzen has no publishing API: Publisher serves an RSS feed that Dzen pulls on
# its own, and a published dzen post simply appears in that feed. What the
# feed needs beyond the flat text lives in the post's ``dzen_meta`` JSON:
#
#   format         "article" | "post"            (required)
#   title          str — required for an article; a post falls back to its first line
#   cover_url      https image URL — required for an article (or the post's image_url)
#   description    lead for the feed card
#   index          bool, default true            (show in Dzen search/recommendations)
#   comments       "all" | "subscribers" | "none", default "all"
#   adult          bool, default false           (18+)
#   draft          bool, default false           (Dzen keeps it as a draft)
#   canonical_url  https URL of the original on your own site, no ?query/#anchor
#
# The backend (services/dzen_meta.py in Retyreg/VYUD-AI-Scheduler) enforces the
# full rules — an article needs >= 300 chars, a post <= 4000 — and 400s a
# *scheduled* dzen post that breaks any of them, listing every problem at once.
# Here only the shape is checked, so a typo'd key or missing format comes back
# as a pointed message without a round-trip.

DZEN_FORMATS = ("article", "post")
DZEN_META_KEYS = frozenset(
    {"format", "title", "cover_url", "description", "index", "comments", "adult", "draft", "canonical_url"}
)


def _dzen_meta_error(meta: Any) -> Optional[str]:
    """Why ``meta`` can't be a dzen_meta, or None if its shape is fine."""
    if not isinstance(meta, dict):
        return 'dzen_meta must be an object, e.g. {"format": "post"}'
    if meta.get("format") not in DZEN_FORMATS:
        return 'dzen_meta.format must be "article" or "post"'
    unknown = sorted(set(meta) - DZEN_META_KEYS)
    if unknown:
        return (
            f"unknown dzen_meta keys: {', '.join(unknown)} — allowed: "
            + ", ".join(sorted(DZEN_META_KEYS))
        )
    return None


# ─── Scheduling ──────────────────────────────────────────────────────────────


async def _resolve_account(account_id: str) -> dict[str, Any]:
    """Return the caller's account row by id, or {} if not found."""
    data = await _request("GET", "/accounts/")
    for a in data or []:
        if a.get("id") == account_id:
            return a
    return {}


async def _create_scheduled_post(
    content: str, platform: str, account_id: str, scheduled_at: str,
    attachments: Optional[list[dict[str, Any]]] = None,
    blog_meta: Optional[dict[str, Any]] = None,
    dzen_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "content": content,
        "platform": platform,
        "account_id": account_id,
        "scheduled_at": scheduled_at,
        "status": "scheduled",  # what the scheduler picks up (with scheduled_at <= now)
    }
    if attachments:
        body["attachments"] = attachments
    # Only ever set for platform="blog"; every other platform ignores the
    # column, and sending it would be noise in their rows.
    if blog_meta:
        body["blog_meta"] = blog_meta
    # Same for dzen_meta and platform="dzen".
    if dzen_meta:
        body["dzen_meta"] = dzen_meta
    return await _request("POST", "/posts/", json_body=body)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Submit post for approval", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
)
async def vyud_submit_for_approval(
    content: str,
    platform: str,
    account_id: str,
    scheduled_at: str,
    attachments: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Create a post in the pending_approval staging queue (human-in-the-loop).

    Nothing is published automatically: the linked Telegram chat receives an
    approval card with inline buttons. Approve -> the post flips to scheduled
    and is delivered by APScheduler at ``scheduled_at``. Reject -> it goes back
    to draft for edits.

    ``account_id`` selects the channel the post publishes to after approval.
    ``scheduled_at`` must be an ISO-8601 timestamp, ideally tz-aware.
    ``attachments`` is the same format as ``vyud_schedule_post`` (Telegram only).
    """
    account = await _resolve_account(account_id)
    if not account:
        return {"ok": False, "error": f"account_id {account_id!r} not found"}
    if account.get("platform") and account["platform"] != platform:
        return {"ok": False, "error": f"platform mismatch: account is {account['platform']!r}"}
    body: dict[str, Any] = {
        "content": content,
        "platform": platform,
        "account_id": account_id,
        "scheduled_at": scheduled_at,
        "status": "pending_approval",
    }
    if attachments:
        body["attachments"] = attachments
    post = await _request("POST", "/posts/", json_body=body)
    return {"ok": True, "post_id": post.get("id"), "status": post.get("status"), "post": post}


@mcp.tool(
    annotations=ToolAnnotations(
        title="Schedule one post", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
)
async def vyud_schedule_post(
    content: str,
    platform: str,
    account_id: str,
    scheduled_at: str,
    attachments: Optional[list[dict[str, Any]]] = None,
    title: Optional[str] = None,
    slug: Optional[str] = None,
    dzen_meta: Optional[dict[str, Any]] = None,
    model: Optional[str] = None,  # accepted for symmetry; posts store no model field
) -> dict[str, Any]:
    """Create a single SCHEDULED post for autoposting. POST /api/posts/ (auth).

    ``account_id`` is required: it selects the channel + credentials the
    scheduler publishes with — a scheduled post without it never publishes.
    ``scheduled_at`` must be an ISO-8601 timestamp, ideally tz-aware and in the
    future (a past time fires on the next scheduler tick). The post is created
    with ``status="scheduled"``.

    ``attachments`` is a list of ``{"url", "filename"}`` from
    ``vyud_upload_file`` — files sent to the channel as separate messages after
    the post. Telegram only (the backend 400s on any other platform), max 5.

    ``title`` and ``slug`` are for ``platform="blog"`` only, and there BOTH are
    required: they become the article's headline and its URL
    (``<site>/<locale>/blog/<slug>``), and the backend rejects a scheduled blog
    post without them. ``content`` is the article body in markdown. ``slug``
    must be lowercase latin letters, digits and single hyphens — transliterate
    a Russian title instead of passing it through. On every other platform both
    arguments are ignored and never sent — except ``title`` on ``dzen``, below.

    ``dzen_meta`` is for ``platform="dzen"`` and is REQUIRED there: at least
    ``{"format": "post"}`` (short text, <= 4000 chars) or ``{"format":
    "article", "title": ..., "cover_url": ...}`` (>= 300 chars, needs a title and
    a cover). Other keys: ``description``, ``comments`` (all/subscribers/none),
    ``index``, ``adult``, ``draft``, ``canonical_url`` — see the comment block
    above ``_dzen_meta_error``. A ``title`` argument fills ``dzen_meta.title``
    when the dict has none. For a cover, pass an https image URL as
    ``cover_url`` (e.g. one returned by ``vyud_generate_image``/``vyud_upload_file``).
    ``content`` is plain text: a blank line starts a paragraph, HTML is shown
    as text. Publishing only puts the post into the RSS feed; Dzen picks it up
    on its next crawl.
    """
    try:
        account = await _resolve_account(account_id)
        if not account:
            return {"ok": False, "error": f"account_id {account_id!r} not found among your accounts"}
        if account.get("platform") and account["platform"] != platform:
            return {
                "ok": False,
                "error": f"platform mismatch: account is {account['platform']!r}, post is {platform!r}",
            }
        blog_meta: Optional[dict[str, Any]] = None
        note: Optional[str] = None
        if platform == "blog":
            title_s = (title or "").strip()
            slug_s = (slug or "").strip().lower()
            missing = [name for name, value in (("title", title_s), ("slug", slug_s)) if not value]
            if missing:
                return {
                    "ok": False,
                    "error": (
                        f"a blog article needs {' and '.join(missing)} — the backend rejects a "
                        "scheduled blog post without both, since they are its headline and its URL"
                    ),
                }
            slug_err = _blog_slug_error(slug_s)
            if slug_err:
                return {"ok": False, "error": slug_err}
            blog_meta = {"title": title_s, "slug": slug_s}
        elif platform == "dzen":
            if dzen_meta is None:
                return {
                    "ok": False,
                    "error": (
                        'a Dzen post needs dzen_meta — at least {"format": "post"}, or '
                        '{"format": "article", "title": ..., "cover_url": ...} for an article'
                    ),
                }
            meta_err = _dzen_meta_error(dzen_meta)
            if meta_err:
                return {"ok": False, "error": meta_err}
            dzen_meta = dict(dzen_meta)
            if title is not None and not dzen_meta.get("title"):
                dzen_meta["title"] = title.strip()
            if slug is not None:
                note = "slug is blog-only and was ignored for platform 'dzen'"
        elif title is not None or slug is not None:
            # Say so rather than dropping them silently — on a Telegram or VK
            # post they have nowhere to go.
            note = f"title/slug are blog-only and were ignored for platform {platform!r}"
        if dzen_meta is not None and platform != "dzen":
            dzen_meta = None
            note = (note + "; " if note else "") + f"dzen_meta is dzen-only and was ignored for platform {platform!r}"
        post = await _create_scheduled_post(
            content, platform, account_id, scheduled_at, attachments, blog_meta, dzen_meta
        )
        result = {"ok": True, "post_id": post.get("id"), "status": post.get("status"), "post": post}
        if note:
            result["note"] = note
        return result
    except ApiError as exc:
        return _err(exc)


def _next_monday(today: date) -> date:
    """The nearest Monday strictly after ``today`` (never today)."""
    delta = (0 - today.weekday()) % 7
    return today + timedelta(days=delta or 7)


def _as_list(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v]
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


def _compose_from_item(item: dict[str, Any], fallback_topic: str) -> str:
    """Build a plain post body from a plan item's fields (local fallback)."""
    parts: list[str] = []
    if item.get("hook"):
        parts.append(str(item["hook"]))
    elif item.get("topic"):
        parts.append(str(item["topic"]))
    outline = item.get("outline")
    if isinstance(outline, list) and outline:
        parts.append("\n".join(f"• {x}" for x in outline))
    elif isinstance(outline, str) and outline.strip():
        parts.append(outline.strip())
    if item.get("cta"):
        parts.append(str(item["cta"]))
    tags = _as_list(item.get("hashtags"))
    if tags:
        parts.append(" ".join(t if t.startswith("#") else f"#{t}" for t in tags))
    text = "\n\n".join(p for p in parts if p)
    return text or str(item.get("topic") or fallback_topic)


async def _expand_item(
    item: dict[str, Any], platform: str, model: str, language: str, audience: Optional[str]
) -> str:
    """Turn a plan item into full post text via /api/ai/expand-plan-item.

    Falls back to a local compose if the field shape is unusable or the call
    fails — so one bad item never aborts the week.
    """
    item_topic = str(item.get("topic") or "").strip()
    if not item_topic:
        return _compose_from_item(item, fallback_topic="")
    body: dict[str, Any] = {
        "day": int(item.get("day") or 1),
        "topic": item_topic,
        "platform": platform,
        "model": model,
        "language": language,
        "outline": _as_list(item.get("outline")),
        "hashtags": _as_list(item.get("hashtags")),
    }
    for k in ("weekday", "format", "hook", "cta"):
        if item.get(k):
            body[k] = str(item[k])
    if audience:
        body["audience"] = audience
    try:
        data = await _request("POST", "/ai/expand-plan-item", json_body=body)
        text = (data or {}).get("content")
        return text.strip() if isinstance(text, str) and text.strip() else _compose_from_item(item, item_topic)
    except ApiError:
        return _compose_from_item(item, item_topic)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Schedule a week of posts",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def vyud_schedule_week(
    account_id: str,
    topic: Optional[str] = None,
    items: Optional[list[dict[str, Any]]] = None,
    platform: str = "telegram",
    model: str = "llama-3.3-70b-versatile",
    days: int = 7,
    start_date: Optional[str] = None,  # "YYYY-MM-DD"; default = next Monday
    times: Optional[list[str]] = None,  # ["10:00", "18:00"]
    tz: str = DEFAULT_TZ,
    expand: bool = True,
    language: str = "ru",
    audience: Optional[str] = None,
    dzen_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Plan a whole week and create the scheduled posts. Head workflow tool.

    Two modes:
      * ``items``: a ready list of ``{content, platform?, account_id?}`` dicts.
      * ``topic``: the Publisher generates a content plan, then each day is
        turned into post text (``expand=True`` uses the LLM; ``False`` composes
        locally from the plan fields) — this costs Publisher credits: a flat 7
        for the plan, plus one per expanded post.

    In ``topic`` mode the generated plan is always a fixed 7-day week — ``days``
    does not change that. ``days`` controls only how the resulting posts are
    spread across the schedule (see the slot rule below).

    ``account_id`` is required (the autopost channel) and its platform must
    match ``platform``. Posts are spread across the week one-time-slot-per-day
    first: with ``times=["10:00","18:00"]`` and 7 posts you get one post/day for
    7 days at 10:00; 14 posts gives two/day. ``start_date`` defaults to the next
    Monday (strictly future, so nothing fires immediately).

    For ``platform="dzen"`` every post gets ``dzen_meta`` (default
    ``{"format": "post"}`` — a week of generated posts is short-form); an item
    in ``items`` may carry its own ``dzen_meta`` to override it, e.g. to make
    one entry an article. Ignored on other platforms.

    Always returns a per-item table even on partial failure — posts already
    created in Supabase are reported, never silently discarded.
    """
    times = times or ["10:00", "18:00"]
    try:
        parsed_times = [dtime.fromisoformat(t if len(t) > 5 else t + ":00") for t in times]
    except ValueError as exc:
        return {"ok": False, "error": f"bad time in `times`: {exc}"}

    try:
        zone = ZoneInfo(tz)
    except Exception:
        return {"ok": False, "error": f"unknown timezone {tz!r}"}

    # 1) account is mandatory and must match the platform.
    try:
        account = await _resolve_account(account_id)
    except ApiError as exc:
        return _err(exc)
    if not account:
        return {"ok": False, "error": f"account_id {account_id!r} not found among your accounts"}
    if account.get("platform") and account["platform"] != platform:
        return {
            "ok": False,
            "error": f"platform mismatch: account is {account['platform']!r}, post is {platform!r}",
        }
    week_dzen_meta: Optional[dict[str, Any]] = None
    if platform == "dzen":
        week_dzen_meta = dzen_meta if dzen_meta is not None else {"format": "post"}
        meta_err = _dzen_meta_error(week_dzen_meta)
        if meta_err:
            return {"ok": False, "error": meta_err}

    # 2) Build the list of post bodies.
    posts: list[dict[str, Any]]
    week_summary = None
    if items:
        posts = []
        for it in items:
            content = (it.get("content") or "").strip()
            if not content:
                continue
            item_platform = it.get("platform") or platform
            item_meta: Optional[dict[str, Any]] = None
            if item_platform == "dzen":
                item_meta = it.get("dzen_meta") or week_dzen_meta or {"format": "post"}
                meta_err = _dzen_meta_error(item_meta)
                if meta_err:
                    return {"ok": False, "error": f"item {len(posts) + 1}: {meta_err}"}
            posts.append(
                {
                    "content": content,
                    "platform": item_platform,
                    "account_id": it.get("account_id") or account_id,
                    "dzen_meta": item_meta,
                }
            )
        if not posts:
            return {"ok": False, "error": "`items` contained no entries with non-empty `content`"}
    elif topic:
        try:
            plan_resp = await _request(
                "POST",
                "/ai/content-plan",
                json_body={
                    # No "days": the plan endpoint always returns a fixed
                    # Mon–Sun week. `days` below controls how the resulting
                    # posts are spread across the schedule, not how many the
                    # LLM generates.
                    "topic": topic,
                    "platform": platform,
                    "model": model,
                    "language": language,
                },
            )
        except ApiError as exc:
            return _err(exc)
        week_summary = plan_resp.get("week_summary")
        plan = plan_resp.get("plan")
        if not plan_resp.get("is_json") or not isinstance(plan, list):
            return {
                "ok": False,
                "error": "content-plan did not return a structured (JSON list) plan; "
                "review it with vyud_generate_content_plan and pass `items` instead.",
                "raw_plan": plan,
            }
        posts = []
        for item in plan:
            if not isinstance(item, dict):
                continue
            content = (
                await _expand_item(item, platform, model, language, audience)
                if expand
                else _compose_from_item(item, topic)
            )
            posts.append(
                {"content": content, "platform": platform, "account_id": account_id, "dzen_meta": week_dzen_meta}
            )
        if not posts:
            return {"ok": False, "error": "content-plan returned an empty/unusable plan"}
    else:
        return {"ok": False, "error": "provide either `topic` or `items`"}

    # 3) Assign slots: one time-slot per day first (column-major), so posts
    #    spread across distinct days before doubling up within a day.
    n = len(posts)
    num_days = max(days, math.ceil(n / len(parsed_times)))
    base_day = date.fromisoformat(start_date) if start_date else _next_monday(datetime.now(zone).date())
    slots: list[datetime] = []
    for t in parsed_times:
        for d in range(num_days):
            slots.append(datetime.combine(base_day + timedelta(days=d), t, tzinfo=zone))
            if len(slots) >= n:
                break
        if len(slots) >= n:
            break

    # 4) Create each scheduled post; collect per-item status, never abort early.
    table: list[dict[str, Any]] = []
    created = 0
    for post, when in zip(posts, slots):
        iso = when.isoformat()
        row: dict[str, Any] = {
            "scheduled_at": iso,
            "platform": post["platform"],
            "account_id": post["account_id"],
        }
        try:
            res = await _create_scheduled_post(
                post["content"], post["platform"], post["account_id"], iso, dzen_meta=post.get("dzen_meta")
            )
            row["post_id"] = res.get("id")
            row["status"] = res.get("status", "scheduled")
            created += 1
        except ApiError as exc:
            row["status"] = "failed"
            row["error"] = exc.detail
        table.append(row)

    return {
        "ok": created > 0,
        "requested": n,
        "created": created,
        "failed": n - created,
        "timezone": tz,
        "start_date": base_day.isoformat(),
        "week_summary": week_summary,
        "table": table,
    }


# ─── Edit / delete ───────────────────────────────────────────────────────────


@mcp.tool(
    annotations=ToolAnnotations(
        title="Update a post", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
)
async def vyud_update_post(
    post_id: str,
    content: Optional[str] = None,
    status: Optional[str] = None,
    scheduled_at: Optional[str] = None,
    platform: Optional[str] = None,
    account_id: Optional[str] = None,
    image_url: Optional[str] = None,
    attachments: Optional[list[dict[str, Any]]] = None,
    title: Optional[str] = None,
    slug: Optional[str] = None,
    dzen_meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Edit a draft or scheduled post. PATCH /api/posts/{post_id} (auth).

    Only ``draft``/``scheduled`` posts are editable — once the scheduler has
    claimed one (``publishing``) or it is ``published``/``retrying``/``failed``,
    the backend rejects the edit with 409. Only the fields you pass are
    changed; omit the rest. If you pass ``scheduled_at`` it must be a future,
    ideally tz-aware ISO-8601 timestamp (the backend 400s otherwise). To move a
    post's schedule off the calendar entirely, use ``vyud_revert_post_to_draft``
    instead (this tool cannot null a field).

    ``attachments`` replaces the post's file list wholesale with entries from
    ``vyud_upload_file`` (``{"url", "filename"}``); pass ``[]`` to clear it.
    Telegram only, max 5 — those files go out as separate messages after the
    published post.

    ``title`` and ``slug`` apply only to a ``blog`` post — either one already on
    that platform, or one this same call moves to it via ``platform="blog"``.
    They are merged into the post's existing ``blog_meta``, so changing just the
    title keeps the locale, excerpt and announce list stored beside it. On any
    other platform both are ignored. ``slug`` must be lowercase latin letters,
    digits and single hyphens.

    ``dzen_meta`` applies only to a ``dzen`` post (already there or moved via
    ``platform="dzen"``). Its keys are merged into the post's existing
    ``dzen_meta`` — pass only what changes, e.g. ``{"draft": false}``; a
    ``title`` argument on a dzen post sets ``dzen_meta.title``. Moving a post to
    dzen that has no ``dzen_meta`` yet needs at least ``{"format": ...}``.
    Setting ``image_url`` also gives an article its cover.
    """
    body: dict[str, Any] = {}
    if content is not None:
        body["content"] = content
    if status is not None:
        body["status"] = status
    if scheduled_at is not None:
        body["scheduled_at"] = scheduled_at
    if platform is not None:
        body["platform"] = platform
    if account_id is not None:
        body["account_id"] = account_id
    if image_url is not None:
        body["image_url"] = image_url
    if attachments is not None:
        body["attachments"] = attachments
    if not body and title is None and slug is None and dzen_meta is None:
        return {"ok": False, "error": "no fields to update — pass at least one of content/status/scheduled_at/platform/account_id/image_url/attachments/title/slug/dzen_meta"}
    try:
        if account_id:
            account = await _resolve_account(account_id)
            if not account:
                return {"ok": False, "error": f"account_id {account_id!r} not found among your accounts"}
            check_platform = platform or account.get("platform")
            if account.get("platform") and check_platform and account["platform"] != check_platform:
                return {
                    "ok": False,
                    "error": f"platform mismatch: account is {account['platform']!r}, post is {check_platform!r}",
                }
        note: Optional[str] = None
        if title is not None or slug is not None or dzen_meta is not None:
            # Which platform the post ends up on decides whether these mean
            # anything — the one this call sets, else the one it already has.
            current = await _request("GET", f"/posts/{post_id}") or {}
            effective_platform = platform or current.get("platform")
            if dzen_meta is not None and effective_platform != "dzen":
                note = f"dzen_meta is dzen-only and was ignored (the post's platform is {effective_platform!r})"
                dzen_meta = None
                if not body and title is None and slug is None:
                    return {"ok": False, "error": note + " — nothing left to update"}
            if effective_platform == "dzen":
                # Same as blog_meta: PATCH replaces the jsonb wholesale, so merge.
                meta = dict(current.get("dzen_meta") or {})
                if dzen_meta is not None:
                    if not isinstance(dzen_meta, dict):
                        return {"ok": False, "error": "dzen_meta must be an object"}
                    meta.update(dzen_meta)
                if title is not None:
                    meta["title"] = title.strip()
                if dzen_meta is not None or title is not None:
                    meta_err = _dzen_meta_error(meta)
                    if meta_err:
                        return {"ok": False, "error": meta_err}
                    body["dzen_meta"] = meta
                if slug is not None:
                    note = "slug is blog-only and was ignored for a dzen post"
                    if not body:
                        return {"ok": False, "error": note + " — nothing left to update"}
            elif title is None and slug is None:
                pass
            elif effective_platform == "blog":
                # PATCH replaces blog_meta wholesale (it is one jsonb column),
                # so send the merged object, not just the changed keys —
                # otherwise a title edit would drop locale/excerpt/announce_*.
                meta = dict(current.get("blog_meta") or {})
                if title is not None:
                    meta["title"] = title.strip()
                if slug is not None:
                    slug_s = slug.strip().lower()
                    slug_err = _blog_slug_error(slug_s)
                    if slug_err:
                        return {"ok": False, "error": slug_err}
                    meta["slug"] = slug_s
                body["blog_meta"] = meta
            else:
                note = (note + "; " if note else "") + (
                    "title/slug are blog-only and were ignored "
                    f"(the post's platform is {effective_platform!r})"
                )
                if not body:
                    return {"ok": False, "error": note + " — nothing left to update"}
        post = await _request("PATCH", f"/posts/{post_id}", json_body=body)
        result = {"ok": True, "post_id": post.get("id"), "status": post.get("status"), "post": post}
        if note:
            result["note"] = note
        return result
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Delete a post", readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
    )
)
async def vyud_delete_post(post_id: str) -> dict[str, Any]:
    """Permanently delete a draft or scheduled post. DELETE /api/posts/{post_id} (auth).

    Only ``draft``/``scheduled`` posts can be deleted — a post the scheduler
    has already claimed or sent is rejected with 409 instead of being yanked
    mid-publish. There is no undo; confirm with the caller before deleting a
    post that isn't clearly disposable.
    """
    try:
        await _request("DELETE", f"/posts/{post_id}")
        return {"ok": True, "post_id": post_id, "deleted": True}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Revert a post to draft", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
)
async def vyud_revert_post_to_draft(post_id: str) -> dict[str, Any]:
    """Bring a scheduled, failed or archived post back to draft. POST /api/posts/{post_id}/draft (auth).

    Sets ``status="draft"`` and clears ``scheduled_at`` so the scheduler will
    never pick it up, without deleting the content. For a ``failed`` post it
    also resets ``retry_count``/``next_retry_at``/``last_error`` — the text
    comes back as a fresh draft, not attempt four of a dead schedule. This is
    the only way out of ``archived`` too. A ``publishing``/``published``/
    ``retrying`` post 409s.
    """
    try:
        post = await _request("POST", f"/posts/{post_id}/draft")
        return {"ok": True, "post_id": post.get("id"), "status": post.get("status"), "post": post}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Archive a post", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
)
async def vyud_archive_post(post_id: str) -> dict[str, Any]:
    """Write a failed or draft post off without deleting it. POST /api/posts/{post_id}/archive (auth).

    Only ``status`` changes to ``archived``; the row, its text and its error
    history stay. Archived posts leave the default ``vyud_list_posts`` feed
    and the queue counters, and the scheduler never touches them. Reversible
    via ``vyud_revert_post_to_draft``. Prefer this over ``vyud_delete_post``
    for a failed post — the text is an asset, deletion is not undoable.
    Other statuses (scheduled/published/retrying/publishing) 409.
    """
    try:
        post = await _request("POST", f"/posts/{post_id}/archive")
        return {"ok": True, "post_id": post.get("id"), "status": post.get("status"), "post": post}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Bulk-archive one account's failed tail",
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True,
    )
)
async def vyud_bulk_archive(
    account_id: str,
    before_date: str,
    status: str = "failed",
) -> dict[str, Any]:
    """Archive every ``status`` post of one account scheduled before a cut-off. POST /api/posts/bulk-archive (auth).

    Built for one job: sweeping the tail of a single broken account (e.g. 21
    VK posts that all died on "wall is closed") in one call instead of 21.
    ``before_date`` is an ISO date/datetime (``2026-08-13`` or
    ``2026-08-13T00:00:00Z``). For ``failed`` posts it is compared against
    ``scheduled_at`` (the slot that died); for ``draft`` against
    ``created_at`` — drafts usually have no ``scheduled_at``. ``status``
    defaults to ``failed``; ``draft`` is the only other value accepted. Returns the ids actually archived — keep that list,
    it is the audit trail. Deliberately no "archive everything" form:
    writing content off is a per-account human decision, so confirm the
    account and cut-off with the caller first.
    """
    body = {"account_id": account_id, "before": before_date, "status": status}
    try:
        data = await _request("POST", "/posts/bulk-archive", json_body=body)
        ids = (data or {}).get("archived", [])
        return {
            "ok": True,
            "account_id": account_id,
            "before": before_date,
            "status": status,
            "count": len(ids),
            "archived": ids,
        }
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Publish a post now", readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
    )
)
async def vyud_publish_post_now(post_id: str) -> dict[str, Any]:
    """Publish a post immediately, bypassing its schedule. POST /api/posts/{post_id}/publish (auth).

    Sends the post to its platform right now regardless of ``scheduled_at``.
    This is irreversible (it actually posts to the live channel) — confirm
    with the caller before invoking.
    """
    try:
        result = await _request("POST", f"/posts/{post_id}/publish")
        return {"ok": True, "post_id": post_id, "result": result}
    except ApiError as exc:
        return _err(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Lint a draft for AI slop",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def vyud_lint_draft(
    content: str,
    platform: str = "linkedin",
    language: str = "auto",
    mode: str = "full",
    threshold: Optional[int] = None,
    auto_rewrite: bool = False,
    model: Optional[str] = None,
    post_id: Optional[Union[int, str]] = None,
) -> dict:
    """Check a draft for AI-slop patterns (Anti-Slop Linter). POST /api/lint/draft (auth).

    Scores the draft 0-50 across five axes — directness, rhythm, trust,
    authenticity, density — combining deterministic dictionary/regex rules
    (EN+RU, zero cost) with an optional LLM audit. Recommended to call
    BEFORE ``vyud_submit_for_approval`` so a sloppy draft gets rewritten
    instead of queued.

    Args:
        content: draft text (10..20000 chars).
        platform: target platform, e.g. ``linkedin`` / ``telegram``.
        language: ``auto`` (default) forces language detection; or ``ru`` / ``en``.
        mode: ``full`` (static + LLM audit) or ``static`` (free, <10ms).
        threshold: passing score 0-50; default 35 (or the workspace setting).
        auto_rewrite: when True and the draft fails, returns a rewritten
            version (exactly one LLM pass) with its new static score.
        model: explicit OpenRouter model id; validated against tier/price-cap
            policy (free tier always gets the default ``:free`` model).
        post_id: Publisher post id — persists lint_score/lint_passed/
            lint_report onto that post (ownership-checked).

    Returns ``{ok, score, max_score: 50, passed, threshold, dimensions,
    issues[], language, mode_used, rewritten_content?, rewritten_score?,
    model_used, latency_ms}``.
    """
    body: dict[str, Any] = {
        "content": content,
        "platform": platform,
        "language": language,
        "mode": mode,
        "auto_rewrite": auto_rewrite,
    }
    if threshold is not None:
        body["threshold"] = threshold
    if model is not None:
        body["model"] = model
    if post_id is not None:
        body["post_id"] = post_id
    try:
        data = await _request("POST", "/lint/draft", json_body=body, timeout=90.0)
        return {"ok": True, **(data or {})}
    except ApiError as exc:
        return _err(exc)


if __name__ == "__main__":
    mcp.run(transport=TRANSPORT)
