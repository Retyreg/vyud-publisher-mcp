# Vyud MCP

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org)
[![Glama MCP Server](https://glama.ai/mcp/servers/Retyreg/vyud-publisher-mcp/badges/score.svg)](https://glama.ai/mcp/servers/Retyreg/vyud-publisher-mcp)

An MCP (stdio) server that wraps the **Vyud** REST API
(`vyud.app`). From an agent you can list models/accounts, generate a
weekly content plan with the Publisher's own LLMs, and **schedule a whole week
of posts** — autoposting then happens through the Publisher's existing
APScheduler. The Publisher backend is not modified; this is a pure wrapper.

Server name: `vyud_publisher_mcp`. Python 3.11+ (FastMCP, httpx, pydantic v2).

> **Быстрая памятка на русском** (как подключено в Code/Desktop/Cowork, авторизация,
> планирование постов, справочник каналов, пересборка `.mcpb`, траблшутинг): [ПАМЯТКА.md](ПАМЯТКА.md).

## Tools

| Tool | Method | Auth | Notes |
|------|--------|------|-------|
| `vyud_health` | `GET /health` | no | liveness + version |
| `vyud_list_models` | `GET /api/ai/models` | no | model `id`s for `model=` args |
| `vyud_list_accounts` | `GET /api/accounts/` | yes | `id` + `platform` of channels |
| `vyud_list_posts` | `GET /api/posts/` | yes | client-side `limit`/`offset`, `status`/`platform` filters |
| `vyud_inspect_api` | `GET /openapi.json` | no | usually `available:false` in prod (SPA serves root) |
| `vyud_channel_stats` | `GET /api/analytics/tg/channels` | yes | own MTProto collector: subscribers begin/end/Δ, posts + views per period |
| `vyud_post_stats` | `GET /api/analytics/tg/posts` | yes | per-post views/forwards/replies/reactions, `t.me` link, Publisher `post_id` when matched |
| `vyud_dzen_stats` | `GET /api/analytics/dzen/channels` | yes | Dzen channels: subscribers and views begin/end/Δ per period, freshness; `include_points` for the raw series |
| `vyud_generate_content_plan` | `POST /api/ai/content-plan` | yes | returns raw plan for review; **costs credits** |
| `vyud_generate_image` | `POST /api/ai/generate-image` | yes | FLUX/Gemini via OpenRouter; **costs credits**; optional `post_id` attaches it in one call |
| `vyud_upload_file` | `POST /api/media/upload-document` | yes | upload a file (text or local path) → permanent URL for `attachments`; free |
| `vyud_submit_for_approval` | `POST /api/posts/` | yes | human-in-the-loop: creates `status="pending_approval"`; the linked Telegram chat gets an Approve/Reject card — approve schedules the post, reject reverts it to draft |
| `vyud_schedule_post` | `POST /api/posts/` | yes | one post, `status="scheduled"`; optional `attachments`; `title`/`slug` for **blog articles — see below**; `dzen_meta` for **Dzen — see below**; **Instagram posts need an image — see below** |
| `vyud_schedule_week` | content-plan + posts | yes | head workflow; **costs credits** when expanding; on `dzen` every post gets `dzen_meta` (default `{"format": "post"}`) |
| `vyud_update_post` | `PATCH /api/posts/{id}` | yes | edit content/schedule/platform/account/`attachments`/blog `title`/`slug`/`dzen_meta` of a draft/scheduled post |
| `vyud_delete_post` | `DELETE /api/posts/{id}` | yes | permanently delete a draft/scheduled post; no undo |
| `vyud_revert_post_to_draft` | `POST /api/posts/{id}/draft` | yes | bring a scheduled / **failed** / archived post back to draft; clears `scheduled_at` and retry state |
| `vyud_archive_post` | `POST /api/posts/{id}/archive` | yes | write a failed/draft post off: `status=archived`, row kept, hidden from the default list; reversible via revert-to-draft |
| `vyud_bulk_archive` | `POST /api/posts/bulk-archive` | yes | archive one account's `failed` posts scheduled before a cut-off; returns the archived ids |
| `vyud_publish_post_now` | `POST /api/posts/{id}/publish` | yes | publish immediately, bypassing the schedule; irreversible |
| `vyud_lint_draft` | `POST /api/lint/draft` | yes | Anti-slop check of a draft: 0–50 over 5 axes (directness/rhythm/trust/authenticity/density); call **before** `vyud_submit_for_approval`; optional one-pass rewrite (`auto_rewrite`) |

### Attaching files to a post (Telegram)

A post can carry files that Telegram sends as separate messages replying to the
published post — the "промт файлом в следующем сообщении" pattern, done in one
operation instead of by hand afterwards. Two steps:

1. `vyud_upload_file(filename="llm-audit-prompt.md", text=<file contents>)` —
   or `path=<local file>` when this server runs on the caller's machine.
   Returns an `attachment` object ready to pass through.
2. `vyud_schedule_post(..., attachments=[<that object>])`, or
   `vyud_update_post(post_id=..., attachments=[...])` on an existing draft.

Telegram only: the backend rejects `attachments` on any other platform with
400, because no other provider here can send a file. Max 5 files, 20MB each.
`vyud_update_post` replaces the whole list — pass `[]` to clear it.

### Blog articles need a title and a slug

`platform="blog"` publishes an article to the site (vatyutov.com) instead of a
social channel, and an article has two fields a flat post has no room for: its
headline and the slug its URL is built from. The backend keeps both in the
post's `blog_meta` JSON and rejects a **scheduled** blog post that is missing
either with a 400 — so pass them explicitly:

```
vyud_schedule_post(
    content="<article body in markdown>",
    platform="blog",
    account_id=<blog account>,
    scheduled_at="2026-10-01T09:00:00+03:00",
    title="Как я перестал бояться evals",
    slug="kak-ya-perestal-boyatsya-evals",
)
```

- `slug` goes straight into the URL (`<site>/<locale>/blog/<slug>`): lowercase
  latin letters, digits and single hyphens between them. Transliterate a
  Russian title — a Cyrillic slug is rejected before the request is sent.
  Casing is normalized for you (`My-Post` → `my-post`).
- `vyud_update_post(post_id=..., title=..., slug=...)` **merges** into the
  article's existing `blog_meta`, so changing only the title keeps the
  `locale`, `excerpt` and announce-channel list stored beside it.
- On every other platform both arguments are ignored and never sent; the tool
  says so in a `note` on the result.
- Other `blog_meta` fields (`locale`, `excerpt`, `cover_url`,
  `announce_account_ids`) are not exposed here — set them in the Publisher UI.
  `locale` defaults to the blog account's `default_locale`, and the cover comes
  from the post's `image_url` (`vyud_generate_image` writes it).

### Dzen posts need `dzen_meta`

`platform="dzen"` does not call Dzen at all: Publisher serves an RSS feed that
Dzen pulls by itself, and a published dzen post simply appears in it (Dzen picks
it up on its next crawl — not instantly). What the feed needs beyond the flat
text lives in the post's `dzen_meta`, and the backend rejects a **scheduled**
dzen post without a valid one:

```
vyud_schedule_post(
    content="Свободные окна на пятницу!\nПишите в директ.",
    platform="dzen",
    account_id=<dzen account>,
    scheduled_at="2026-10-21T10:00:00+03:00",
    dzen_meta={"format": "post"},
)

vyud_schedule_post(
    content="<plain text, 300+ chars; a blank line starts a paragraph>",
    platform="dzen",
    account_id=<dzen account>,
    scheduled_at="2026-10-22T10:00:00+03:00",
    title="Осенний пилинг: что важно знать",
    dzen_meta={"format": "article", "cover_url": "https://…/cover.jpg"},
)
```

| Key | Rule |
|---|---|
| `format` | **required**: `post` (≤ 4000 chars, title optional — first line is used) or `article` (≥ 300 chars, needs `title` and a cover) |
| `title` | ≤ 250 chars; the tool's `title` argument fills it when the dict has none |
| `cover_url` | https image URL (e.g. from `vyud_generate_image` / `vyud_upload_file`); or set the post's `image_url` |
| `description` | lead for the feed card, ≤ 1000 chars |
| `comments` | `all` (default) / `subscribers` / `none` |
| `index` / `adult` / `draft` | booleans; `draft: true` makes Dzen keep it as a draft |
| `canonical_url` | https URL of the original on your own site, without `?…`/`#…` |

- The connector checks only the shape (`format`, unknown keys) before sending;
  the backend checks the rest and its 400 lists every problem at once.
- `vyud_update_post(post_id=..., dzen_meta={"draft": false})` **merges** into
  the existing `dzen_meta`; `title=` on a dzen post sets `dzen_meta.title`.
- `content` is plain text: HTML in it is shown as text, not rendered.
- On other platforms `dzen_meta` is ignored and never sent; the result carries
  a `note`.
- `vyud_dzen_stats(since?)` reads channel stats (subscribers, views) collected
  from the public Dzen channel page every 3h. `views` sums the publication cards
  visible on that page — a trend, not the channel total. There are no
  per-publication Dzen stats.

### Editing and deleting posts

A post can only be edited, reverted to draft, or deleted while it is still
`draft` or `scheduled`. Once the scheduler has claimed it (`publishing`) or it
is `published`/`retrying`/`failed`, the backend rejects the mutation with 409
— this closes the race against an in-flight publish rather than yanking a post
out from under it. `vyud_update_post` only changes the fields you pass (it
can't null a field, e.g. clear `scheduled_at` — use `vyud_revert_post_to_draft`
for that instead).

### Instagram posts require an image

`vyud_schedule_post` has no `image_url` argument — the field doesn't exist on
the create endpoint, and Instagram's Graph API has no text-only post type. The
backend enforces this: a `platform="instagram"` post with `status="scheduled"`
and no `image_url` gets rejected with 400 (`draft` posts are exempt). This is
not a missing MCP capability, it's a two-step flow. Note: `vyud_schedule_post`
always creates `status="scheduled"` (it has no way to create a `draft`), so for
Instagram you must create the post on **another platform first**, attach the
image, then switch `platform` to `instagram`:

1. `vyud_schedule_post(...)` with a non-Instagram `platform`/`account_id`
   (e.g. `telegram`) — creates the post as `scheduled`, no image required yet.
2. Attach the image with **either**:
   - `vyud_generate_image(prompt=..., post_id=<id>)` — generates via
     OpenRouter and PATCHes `image_url` onto the post in one call, or
   - `vyud_update_post(post_id=<id>, image_url=<existing url>)` — if you
     already have a hosted image URL.
3. `vyud_update_post(post_id=<id>, platform="instagram", account_id=<ig account>)`
   to switch it onto the Instagram channel now that it has an image.

Skipping step 2 surfaces as a 400 (verified 2026-07-21) as soon as a write
would leave the post `platform="instagram"` + `status="scheduled"` with no
`image_url` — whether that's `vyud_schedule_post` creating it directly on
Instagram, or `vyud_update_post` switching platform on a still-imageless post
— not a silent failure.

### How scheduling works (verified against the backend)

- The scheduler publishes posts where `status == "scheduled"` **and**
  `scheduled_at <= now`. So `scheduled_at` must be a **future, tz-aware**
  ISO-8601 timestamp — a past time fires on the next tick.
- Publishing resolves the channel + credentials from `account_id`. A scheduled
  post with no `account_id` can never publish, so **`account_id` is required**
  for `vyud_schedule_post` and `vyud_schedule_week`, and its platform must match
  the post's `platform`.
- `vyud_schedule_week` spreads posts **one time-slot per day first**: with
  `times=["10:00","18:00"]` and 7 posts you get one post/day for 7 days at
  10:00; 14 posts → two/day. `start_date` defaults to the **next Monday**
  (strictly future). It returns a per-item table even on partial failure, so
  posts already created are never silently lost.

## Setup

```bash
cd vyud-publisher-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then edit .env
```

**Auth.** Two options (see `.env.example`):

- **Auto-login (recommended).** Set `VYUD_EMAIL` + `VYUD_PASSWORD` to your
  Publisher credentials. The server logs in via `POST /api/auth/login`, caches
  the access token in `.supabase_session.json` (chmod 600, gitignored), and
  re-logins automatically when it nears expiry. This is needed because the
  Publisher access token lives ~1h and there is no refresh endpoint — the token
  is never pasted by hand. A helper is included: `python3 set_creds.py` prompts
  for email + password (password hidden) and writes them to `.env`.
- **Explicit token.** Set `VYUD_API_TOKEN` to a Supabase JWT for a quick test;
  it takes precedence while valid but expires in ~1h.

Without either, only `vyud_health` and `vyud_list_models` work; everything else
returns a 401 with a hint.

Run standalone (stdio):

```bash
python server.py
```

### Inspect with MCP Inspector

```bash
npx @modelcontextprotocol/inspector \
  --command "$(pwd)/.venv/bin/python" --args "$(pwd)/server.py"
```

Then call `vyud_health` and `vyud_list_models` (no token needed), and
`vyud_list_accounts` once `VYUD_API_TOKEN` is set.

## Claude Desktop

Add to `claude_desktop_config.json`
(`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "vyud_publisher": {
      "command": "/ABSOLUTE/PATH/vyud-publisher-mcp/.venv/bin/python",
      "args": ["/ABSOLUTE/PATH/vyud-publisher-mcp/server.py"],
      "env": {
        "VYUD_DEFAULT_TZ": "Europe/Moscow"
      }
    }
  }
}
```

Credentials live in the server's own `.env` (loaded automatically, chmod-600,
gitignored), so they do **not** need to go in this JSON. If you prefer, you can
instead put `VYUD_EMAIL` / `VYUD_PASSWORD` in the `env` block above and skip
`.env` entirely.

Restart Claude Desktop; the `vyud_*` tools appear in the tools list.

## Remote connector (streamable-HTTP + OAuth)

By default this server only runs over stdio (Code / Desktop-chat / the `.mcpb`
extension). It can also run as a public **remote MCP connector** — one
deployment, reachable over HTTPS, gated by an OAuth 2.1 login instead of a
local process — for clients that only take a URL (e.g. Cowork).

Set these on the deployment that should serve remote traffic (leave unset
everywhere else — stdio stays the default):

| Env | Purpose |
|-----|---------|
| `VYUD_MCP_TRANSPORT` | `streamable-http` to enable it |
| `VYUD_MCP_HOST` / `VYUD_MCP_PORT` | bind address for the reverse proxy to target (default `127.0.0.1:8000`) |
| `VYUD_MCP_PUBLIC_URL` | the externally-visible `https://` origin (OAuth issuer/resource identifier) |
| `VYUD_MCP_OAUTH_DB` | SQLite path for client registrations + tokens (default: next to `server.py`) |

The OAuth authorization server is self-hosted (`oauth_provider.py`, using the
`mcp` SDK's `OAuthAuthorizationServerProvider`): clients register themselves
(RFC 7591 DCR), PKCE is required, and the `/authorize` step shows a login
form. That form's credentials are checked against the Publisher API's own
`POST /api/auth/login` and **must match `VYUD_EMAIL`** — this is a single-
tenant gate, not a multi-user system. Logging in does not give the caller
their own Publisher session; the tools still call the Publisher API using
this server's own cached session (`VYUD_EMAIL`/`VYUD_PASSWORD` as above).

Deployment templates: [`deploy/vyud-publisher-mcp.service`](deploy/vyud-publisher-mcp.service)
(systemd) and [`deploy/nginx-publisher-mcp.conf`](deploy/nginx-publisher-mcp.conf)
(reverse proxy — terminate TLS with certbot in front of this).

In Claude's connector UI, add `https://<your-domain>/mcp` as a custom
connector with OAuth; the discovery endpoints
(`/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource`)
and DCR (`/register`) mean no manual client ID/secret entry is needed.

After a redeploy + restart, a client that is already connected keeps the **tool
schema it fetched when it connected** — new parameters do not appear until the
connector is reconnected (or a new session starts). The server accepts them
straight away, so verify a deploy with a live call, never by looking at the
schema.

## Example: plan and schedule a week

> "Use `vyud_list_accounts` to find my Telegram channel, then
> `vyud_schedule_week` with `topic="запуск Vyud"`,
> `account_id=<that id>`, `platform="telegram"` to generate and schedule
> 7 posts for next week."

`vyud_schedule_week` calls `POST /api/ai/content-plan`, expands each day into
full post text via `POST /api/ai/expand-plan-item` (set `expand=false` to skip
the LLM and compose locally from the plan fields), assigns one slot per day, and
creates each post with `status="scheduled"`.

## Configuration

| Env | Default | Purpose |
|-----|---------|---------|
| `VYUD_PUBLISHER_BASE_URL` | `https://vyud.app` | API base URL |
| `VYUD_API_PREFIX` | `/api` | API path prefix |
| `VYUD_EMAIL` | — | Publisher login email (auto-login) |
| `VYUD_PASSWORD` | — | Publisher password (auto-login) |
| `VYUD_API_TOKEN` | — | explicit Supabase JWT; overrides auto-login while valid |
| `VYUD_SESSION_FILE` | `./​.supabase_session.json` | cached access-token path |
| `VYUD_DEFAULT_TZ` | `Europe/Moscow` | default tz for week slots |
| `VYUD_HTTP_TIMEOUT` | `60` | HTTP timeout (s); LLM calls are slow |

Secrets are read only from the environment — never hardcoded. `.env` is for
local use; do not commit it.

`vyud_generate_image` uses a fixed 150s timeout regardless of
`VYUD_HTTP_TIMEOUT` — the backend opens its own 90s upstream call to
OpenRouter plus a Supabase Storage upload, exceeding the default budget.

## Links

- Website: <https://vyud.app>
- GitHub: <https://github.com/Retyreg/vyud-publisher-mcp>
- Glama MCP directory: [![Vyud MCP Server MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/Retyreg/vyud-publisher-mcp/badges/card.svg)](https://glama.ai/mcp/servers/Retyreg/vyud-publisher-mcp)
