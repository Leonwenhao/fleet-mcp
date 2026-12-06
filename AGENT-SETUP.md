# Agent Setup Guide (`fleet-mcp`)

Give this file to your coding agent (Claude Code, Codex, Cursor, or any CLI agent) with a prompt like:

> Read `AGENT-SETUP.md` in this repo and set up `fleet-mcp` for my projects.

Everything below is written directly as instructions for the coding agent.

---

## Instructions for the coding agent

Your job is to configure, test, deploy, and verify `fleet-mcp` for this user with minimal manual effort on their part.

### Safety rules (follow strictly)

1. **Never print secret values into chat.** Do not read or echo `secrets/sync.env` or plaintext access codes into your replies. Let the user run secret-printing or secret-piping commands in their own terminal if needed, or pipe directly into `wrangler secret put` without echoing to stdout.
2. **Never commit personal files.** Keep `fleet.json`, `server/wrangler.jsonc`, `cards/`, `secrets/`, and `sync/state/` untracked (they are in `.gitignore`).
3. **Never modify the user's code repositories.** Only read their code repos (for drafting starter cards and read-only git summaries).
4. **Pause for browser logins and confirmation.** Ask the user before deploying to their Cloudflare account or installing background services.

---

### Step 1: Check prerequisites

Run these read-only checks first:
```sh
python3 --version   # need 3.9+
node --version      # need 24+ (or 20+ supported by wrangler)
git --version
```
If Python 3.9+ or Node is missing, tell the user what to install and stop until it is ready.

---

### Step 2: Gather project details from the user

Ask the user three short questions:
1. **Projects:** What project IDs (lowercase, hyphens, e.g. `web-app`, `api`, `research`) do you want in your fleet, and what is the local folder path (`repo_dir`, optional) for each one?
2. **Solo or team:** Is this just for you (default: one `owner` principal and one `## Open asks` section), or do you want to share a subset of projects with teammates?
3. **Cloudflare:** Do you already have a Cloudflare account and a `workers.dev` subdomain?

---

### Step 3: Initialize config, starter cards, and local secrets

Run `fleet_sync.py init` with the user's projects (add `--repo` in the same order as `--project`):

```sh
python3 sync/fleet_sync.py init \
  --name my-fleet \
  --project web-app --repo ~/code/web-app \
  --project mobile --repo ~/code/mobile
```

Tell the user to copy the one-time personal access code printed on stderr into their password manager. Do not repeat the access code in your chat message.

If the user wants team principals or custom ask sections (for example `Needs Alice` and `Needs Bob`), edit `fleet.json` accordingly, then re-run `init --no-codes` only for missing cards, or regenerate `secrets/access-codes.json` once `principals` are finalized.

Next, inspect each project's `repo_dir` (read-only: `README.md`, `git log -n 10`, open TODOs) and replace the placeholder text in `cards/<project>/STATE.md` with accurate current state following `docs/CARD-SPEC.md`. Use a fresh UTC timestamp (`date -u +%Y-%m-%dT%H:%M:%SZ`) for `as_of`.

Verify the cards pass linting and secret scanning:
```sh
python3 sync/fleet_sync.py lint
```
Fix any lint findings until it exits 0 (`lint: clean`).

---

### Step 4: Set up and deploy the Cloudflare Worker

From `server/`:
```sh
cd server
npm ci
npx tsc --noEmit
npx vitest run
```

Ask the user to authenticate Wrangler if not already logged in:
```sh
npx wrangler whoami || npx wrangler login
```

Create the two KV namespaces (only once per Cloudflare account):
```sh
npx wrangler kv namespace create OAUTH_KV
npx wrangler kv namespace create FLEET_KV
```

Update `server/wrangler.jsonc` (copied from `wrangler.example.jsonc` during `init`) with:
- `account_id` from `npx wrangler whoami`
- `OAUTH_KV` and `FLEET_KV` namespace IDs from the create output
- `vars.PUBLIC_ORIGIN` set to the exact Worker HTTPS URL (no trailing slash), e.g. `https://fleet-mcp.<subdomain>.workers.dev`
- Optionally `vars.ALLOWED_REDIRECT_HOSTS` (comma-separated extra HTTPS hostnames) if the user wants to connect an MCP client other than ChatGPT, Claude, or localhost.

Update `FLEET_SERVER_URL` inside `secrets/sync.env` to match `PUBLIC_ORIGIN` (keeping mode `600` and without printing `FLEET_SYNC_TOKEN`).

Ask the user to confirm deployment, then run:
```sh
npx wrangler deploy
```

Upload the two Worker secrets without printing them to stdout:
```sh
npx wrangler secret put ACCESS_CODES < ../secrets/access-codes.json
python3 -c '
from pathlib import Path
for line in Path("../secrets/sync.env").read_text().splitlines():
    if line.startswith("FLEET_SYNC_TOKEN="):
        print(line.split("=", 1)[1].strip(), end="")
' | npx wrangler secret put FLEET_SYNC_TOKEN
```

---

### Step 5: First sync and live verification

From the repo root, run one full sync (this automatically uploads your `fleet.json` policy to `/admin/config` and your first snapshot to `/admin/snapshot`):

```sh
python3 sync/fleet_sync.py run
```

Verify the live Worker endpoints (replace `<ORIGIN>` with `PUBLIC_ORIGIN`):
```sh
curl -fsS "<ORIGIN>/health"
# Expect: {"ok":true,"generated_at":"...","age_minutes":0,"stale":false}

curl -fsS "<ORIGIN>/.well-known/oauth-protected-resource/mcp"
curl -fsS "<ORIGIN>/.well-known/oauth-authorization-server"
```

---

### Step 6: Wire up the user's coding sessions and background sync

1. **Install the card skill:** Copy `skills/fleet-card/SKILL.md` into the user's coding-agent skills directory (for example `~/.agents/skills/fleet-card/SKILL.md` or `~/.claude/skills/fleet-card/SKILL.md`), updating the `<FLEET_ROOT>` placeholder to the absolute path of this `fleet-mcp` folder.
2. **Optional hook:** Offer to add the `Stop` hook snippet from `skills/fleet-card/SKILL.md` so coding sessions remember to update `STATE.md` automatically.
3. **Start the sync loop:** Show the user how to keep sync running in a terminal tab:
   ```sh
   python3 sync/fleet_sync.py loop
   ```
   (It runs every 5 minutes and only uploads when cards or git state change, plus a 20-minute heartbeat.)
4. **Hand off to ChatGPT:** Point the user to `CHATGPT-SETUP.md` with their exact `/mcp` URL (`<PUBLIC_ORIGIN>/mcp`) so they can connect ChatGPT and start using voice mode.
