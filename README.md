# vyud-publisher-mcp

MIT-licensed Python [MCP](https://modelcontextprotocol.io) server (FastMCP, stdio) that connects **any MCP-compatible AI agent or CLI** to **[VYUD Publisher](https://publisher.vyud.tech)** — including Claude Desktop, Claude Code, Cursor, Cline, Roo Code, Gemini CLI, Codex CLI, Windsurf, Continue and anything else that speaks MCP over stdio:

- **400+ LLMs via OpenRouter** (free models included) for content planning and post generation
- **Human-in-the-loop scheduling**: the agent drafts a plan, you approve it, posts are scheduled for autoposting
- **Telegram and LinkedIn** publishing, plus analytics for your own Telegram channels

The server is a thin wrapper around the VYUD Publisher REST API — your backend and credentials are never modified.

## Tools (19)

| Tool | Purpose |
|------|---------|
| `vyud_health` | API liveness + version (no auth) |
| `vyud_list_models` | available model `id`s (no auth) |
| `vyud_list_accounts` | your connected channels (platform, id, name) |
| `vyud_list_posts` | list posts, filter by `status` / `platform` |
| `vyud_inspect_api` | verify the API contract at runtime |
| `vyud_channel_stats` / `vyud_post_stats` | own Telegram channel / per-post analytics |
| `vyud_dzen_stats` | Dzen channel analytics |
| `vyud_generate_content_plan` | LLM content plan for N days (**costs credits**) |
| `vyud_generate_image` | generate an image → permanent URL (**costs credits**) |
| `vyud_upload_file` | upload a file → permanent URL for post attachments (free) |
| `vyud_schedule_post` | schedule a single post (Telegram/LinkedIn/blog/Dzen) |
| `vyud_schedule_week` | plan a whole week and create the scheduled posts |
| `vyud_update_post` | edit a draft/scheduled post |
| `vyud_delete_post` | permanently delete a draft/scheduled post |
| `vyud_revert_post_to_draft` | bring a scheduled/failed/archived post back to draft |
| `vyud_archive_post` / `vyud_bulk_archive` | write off failed posts without deleting |
| `vyud_publish_post_now` | publish immediately, bypassing the schedule |

## Quick Start

```bash
git clone https://github.com/Retyreg/vyud-publisher-mcp.git
cd vyud-publisher-mcp
python3.11 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env   # then edit .env
```

## How to get `VYUD_API_TOKEN`

There is no personal API-token UI yet: authentication is a **Supabase JWT** obtained from the Publisher's own login endpoint. The token expires in about **1 hour**.

**Recommended — let the server log in for you.** Put your Publisher email and password into `.env`:

```
VYUD_EMAIL=you@example.com
VYUD_PASSWORD=...
```

The server calls `POST /api/auth/login`, caches the token in `.supabase_session.json` (gitignored), and re-logins automatically before it expires. You never paste a token by hand.

**Quick test — explicit token via curl** (fields verified against `routers/auth.py`):

```bash
curl -s -X POST https://publisher.vyud.tech/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"YOUR_PASSWORD"}' | jq -r .access_token
```

Paste the result into `.env` as `VYUD_API_TOKEN=...`. It works until it expires (~1h); prefer auto-login above.

`vyud_health` and `vyud_list_models` work without any token.

## Connect your agent

The server is a plain stdio MCP server, so it plugs into **any MCP client** — the only thing that differs between them is the config file.

| Client | Config location |
|--------|-----------------|
| Claude Desktop | `claude_desktop_config.json` |
| Claude Code | `claude mcp add vyud_publisher -- <python> server.py` (or `~/.claude.json`) |
| Cursor | `.cursor/mcp.json` |
| Cline / Roo Code (VS Code) | `cline_mcp_settings.json` / `.roo/mcp.json` |
| Gemini CLI | `~/.gemini/settings.json` → `mcpServers` |
| Codex CLI | `~/.codex/config.toml` → `mcp_servers` |
| Windsurf / Continue / others | their `mcpServers` config |

Generic config shape (same `command`/`args` everywhere):

```json
{
  "mcpServers": {
    "vyud_publisher": {
      "command": "/ABSOLUTE/PATH/vyud-publisher-mcp/venv/bin/python",
      "args": ["/ABSOLUTE/PATH/vyud-publisher-mcp/server.py"]
    }
  }
}
```

Credentials are read from the server's own `.env` (loaded automatically), so they stay out of your agent config. You can also pass them via the `env` block instead — supported by every client listed above.


Then try:

> "Plan a week of posts about <topic> for my Telegram channel, then schedule them."

The agent will list models, generate the plan, and create scheduled posts — each one you can review in the Publisher web UI before it goes out.

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `VYUD_PUBLISHER_BASE_URL` | `https://publisher.vyud.tech` | API base URL |
| `VYUD_API_PREFIX` | `/api` | API path prefix |
| `VYUD_EMAIL` / `VYUD_PASSWORD` | — | auto-login credentials (recommended) |
| `VYUD_API_TOKEN` | — | explicit JWT; overrides auto-login while valid |
| `VYUD_DEFAULT_TZ` | `Europe/Moscow` | timezone for weekly schedules |
| `VYUD_HTTP_TIMEOUT` | `60` | HTTP timeout in seconds (LLM generation is slow) |

## Security

- Secrets live only in `.env` / agent `env` blocks — never in code or version control. `.env`, `venv/` and session files are gitignored.
- `requirements.txt` pins `mcp>=1.2.0,<2` — the FastMCP import path changed in `mcp` 2.x, so do not upgrade past 1.x.
- A remote streamable-HTTP transport with OAuth 2.1 is also included (`VYUD_MCP_TRANSPORT=streamable-http`) for self-hosting the connector; stdio is the default for local agents.

## Directory Listing

This server is listed in the Glama MCP directory:
[glama.ai/mcp/servers/@Retyreg/vyud-publisher-mcp](https://glama.ai/mcp/servers/@Retyreg/vyud-publisher-mcp)

## License

[MIT](LICENSE) © 2026 Dmitry Vatyutov
