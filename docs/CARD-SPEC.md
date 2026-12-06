# Context Card Specification

One folder per project under the `cards_dir` configured in `fleet.json` (default: `cards/<project>/`).
Readers (ChatGPT, Claude, teammates) read these files directly; nobody should need a coding transcript to know what is happening.

## Files in a project folder

- `STATE.md` (required): the current picture. Overwrite it when things change; do not append history to it.
- `DECISIONS.md` (optional): append-only log. Never edit or remove old entries; add a new entry at the bottom that notes what it supersedes.
- `docs/<slug>.md` (optional): longer specs, plans, or handoff notes linked from `STATE.md` by ID (`<project>/docs/<slug>`). File names use lowercase letters, digits, and hyphens only.

To retire a doc instead of deleting it, add a first line:
`Status: retired on YYYY-MM-DD, replaced by <doc-id>`

## STATE.md format

```markdown
---
project: web-app
title: Web app
status: on_track
as_of: 2026-12-06T18:00:00Z
updated_by: Claude Code session
---

## Goal
One or two sentences: what this project is trying to achieve and by when.

## Status
- Three to eight bullets of what is true right now, with dates and concrete numbers.
- State clearly when something is unverified.

## Open asks
- One bullet per decision or action waiting on you, with the date opened. Write `- None` when nothing is waiting.

## Next
1. What happens next and who does it, in order.

## Key links
- Doc IDs (`web-app/docs/auth-plan`), PRs, dashboards, or repo paths.
```

### Rules

- Front matter keys are exactly `project`, `title`, `status`, `as_of`, and `updated_by`. `project` must match the folder name.
- `status` is one of `on_track`, `at_risk`, `blocked`, `paused`, `done`.
- `as_of` is the UTC timestamp when you wrote the card (`date -u +%Y-%m-%dT%H:%M:%SZ`), not more than 5 minutes in the future. Never reuse an old timestamp.
- Required `##` sections appear once each, in exact order:
  1. `## Goal`
  2. `## Status`
  3. Each heading listed in `ask_sections` in `fleet.json` (default: `## Open asks`; teams can configure e.g. `## Needs Alice`, `## Needs Bob`)
  4. `## Next`
  5. `## Key links`
- Each ask section must contain at least one list item (`- None` when empty). Both bullet lists (`-`, `*`, `+`) and ordered lists (`1.`, `1)`) are supported.
- Maximum length for `STATE.md` is 6,000 characters. Put long material in `docs/<slug>.md` and link it by ID.
- Write for a reader with zero chat history: full names, concrete dates, no "as discussed above".

## DECISIONS.md format

```markdown
## 2026-12-06: Use SQLite for local cache
Decided by: Alice
We keep the local cache in SQLite instead of Redis to avoid running another daemon during development.
Supersedes: 2026-11-20: Redis cache plan
```

- Newest entry goes at the bottom.
- Headings must match `## YYYY-MM-DD: title`.

## Never put in a card or doc

Passwords, API keys, private keys, seed phrases, session tokens, 2FA codes, access codes, bank or card numbers, `.env` contents, or private personal data that should not go to your AI assistant or shared teammates.
