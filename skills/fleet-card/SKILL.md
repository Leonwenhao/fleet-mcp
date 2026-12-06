---
name: fleet-card
description: Use at the end of any turn where a project's status, open asks, decisions, or next steps changed, or when asked to update the project's fleet context card for ChatGPT or Claude.
---

# Fleet context cards

Your assistant (ChatGPT voice/text or Claude) reads project state from one short card per project instead of reading raw chat transcripts. If this session is working on a project listed in `<FLEET_ROOT>/fleet.json`, keep its card current.

## How to update a card

1. Check the format in `<FLEET_ROOT>/docs/CARD-SPEC.md`.
2. Rewrite `<FLEET_ROOT>/cards/<project>/STATE.md` with a fresh UTC `as_of` (`date -u +%Y-%m-%dT%H:%M:%SZ`). Overwrite the file; do not append history to it.
3. If an important decision was made, append an entry at the bottom of `<FLEET_ROOT>/cards/<project>/DECISIONS.md` (`## YYYY-MM-DD: Short title`). Never edit or delete old entries.
4. If your assistant needs a longer spec or handoff in full, write `<FLEET_ROOT>/cards/<project>/docs/<slug>.md` and link it from `STATE.md` by ID (`<project>/docs/<slug>`).
5. Lint the card before finishing:
   ```sh
   python3 <FLEET_ROOT>/sync/fleet_sync.py lint --project <project>
   ```

## Rules

- **No secrets or credentials.** Never put API keys, passwords, private keys, seed phrases, `.env` values, tokens, or account numbers in a card or doc.
- **No cross-project private leaks.** If a project is shared with teammates in `fleet.json`, never reference private projects or their cards inside it.
- **Write for zero chat history.** Use concrete dates, numbers, and names. State clearly when something is unverified.
- **Keep `STATE.md` concise.** Stay well under 6,000 characters; short bullets work much better in voice calls.
- **Only update when something changed.** Skip the rewrite on pure Q&A or read-only turns.

---

## Optional: keep cards fresh automatically

Agents sometimes forget to update a card at the end of a long session. You can add one of these lightweight reminders to your tool:

### Claude Code (`~/.claude/settings.json` Stop hook)
```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 <FLEET_ROOT>/sync/fleet_sync.py lint --no-gitleaks >/dev/null || echo 'Fleet card lint failed: run fleet_sync.py lint'"
          }
        ]
      }
    ]
  }
}
```

### Codex (`AGENTS.md` in your repo)
```markdown
## Fleet context card
When this session changes project status, blockers, open asks, or next steps, update `<FLEET_ROOT>/cards/<project>/STATE.md` following `<FLEET_ROOT>/skills/fleet-card/SKILL.md` and run `python3 <FLEET_ROOT>/sync/fleet_sync.py lint --project <project>`.
```

### Cursor (`.cursor/rules/fleet-card.mdc`)
Copy the "How to update a card" and "Rules" sections above into `.cursor/rules/fleet-card.mdc` with `alwaysApply: false` and a description matching project status updates.
