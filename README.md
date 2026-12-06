# fleet-mcp

Connect your local coding-agent sessions to ChatGPT (including voice mode) or Claude over a read-only remote MCP server.

Each coding session keeps a short `STATE.md` card for its project. A tiny Python sync loop lints the cards, scans them for secrets, attaches optional read-only git status (branch, latest commit, dirty files), and uploads one JSON snapshot to your own Cloudflare Worker. ChatGPT or Claude connects to `https://<your-worker>/mcp` over OAuth 2.1 with a personal access code and reads your projects on demand.

This works especially well in ChatGPT voice mode: instead of pasting huge transcripts, you can walk away from your desk, start a call, and ask what your coding agents finished, what is blocked, and what needs your decision.

## Start here (agent-native setup)

You do not have to configure this by hand. Pick the guide for what you are setting up:

1. **[AGENT-SETUP.md](AGENT-SETUP.md)**: Drop this repo into your coding agent (Claude Code, Codex, Cursor, or any CLI agent) and tell it to read `AGENT-SETUP.md` and set up `fleet-mcp` for your projects.
2. **[skills/fleet-card/SKILL.md](skills/fleet-card/SKILL.md)**: Give this skill to each project's coding session so it keeps its `STATE.md` card current (includes optional hook snippets for Claude Code, Codex, and Cursor).
3. **[CHATGPT-SETUP.md](CHATGPT-SETUP.md)**: Connect your deployed `/mcp` URL in ChatGPT and paste the voice-mode instructions so your assistant gives short spoken briefings instead of reading raw markdown aloud.

## How it works

```text
Coding sessions (Claude Code, Codex, Cursor, ...)
        |  write short STATE.md / DECISIONS.md / docs/*.md
        v
  cards/<project>/
        |  sync/fleet_sync.py (lint + secret scan + read-only git facts)
        v
  Cloudflare Worker (your account, OAuth 2.1 + KV)
        |  read-only MCP over Streamable HTTP (/mcp)
        v
  ChatGPT (voice & text) / Claude
```

## What is included

- **Read-only MCP tools (`server/`):** `overview`, `project`, `open_asks`, `search`, `fetch`, and `changes_since`. `search` and `fetch` match ChatGPT's read-only connector contract.
- **Solo by default, team-ready:** One `owner` principal and one `## Open asks` section by default. Add teammates in `fleet.json` (`principals` and `ask_sections`) to share a subset of projects without exposing private ones.
- **Read-only git drift awareness:** Point `repo_dir` at a local checkout and sync attaches branch, latest commit time/subject, and dirty file count without touching git state. ChatGPT can tell you when code moved ahead of a stale card.
- **Built-in secret scanner and revocation:** `fleet_sync.py` blocks suspected secrets (including JSON/YAML keys, URL keys, seed phrases, private keys, and optional `gitleaks`) before upload and never echoes secret values into lint errors. Revoke any user immediately with `fleet_sync.py revoke <principal>`.
- **Zero external Python dependencies:** `sync/fleet_sync.py` runs on Python 3.9+ standard library only.

## Quick manual commands

```sh
# 1. Create starter fleet.json, cards/, secrets/sync.env, and access codes
python3 sync/fleet_sync.py init --project web-app --repo ~/code/web-app

# 2. Check cards and run the secret scanner
python3 sync/fleet_sync.py lint

# 3. Deploy the Cloudflare Worker (from server/)
cd server && npm ci && npx wrangler deploy

# 4. Run the sync loop (every 5 minutes; uploads only on change or 20-minute heartbeat)
python3 sync/fleet_sync.py loop
```

## Docs

- [docs/CARD-SPEC.md](docs/CARD-SPEC.md): exact format for `STATE.md`, `DECISIONS.md`, and `docs/<slug>.md`.
- [docs/SECURITY.md](docs/SECURITY.md): threat model, OAuth/KV quotas, secret scanning, and revocation.

## License

MIT. See [LICENSE](LICENSE).
