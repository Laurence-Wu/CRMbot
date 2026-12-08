# Signal-First CRMbot

A **Beeper-native headless multi-bot autonomous agent** for open-source maintainers and builders. Plugs directly into **Beeper Desktop** (no extra web dashboard required) with **Codex-style live thinking animations, Chain-of-Thought streaming, per-bot Matrix identities, live `/` command discovery**, quiet-by-default syncing, zero black-box scoring, and Safe-by-Default reply drafting.

## Features

- **Beeper-Native Multi-Bot Rooms + Custom Bot Icons**: Run isolated bots per project (`⚡ hypit`, `🧭 Agent Reach`, `🐙 vincentwei1021`, or create your own with `/newbot`) directly inside Beeper Desktop. Every bot automatically gets a generated 512×512 gradient PNG room avatar (plus a dark GitHub Feed variant) applied via Beeper Desktop and Matrix profile sync; update any bot's icon live with `/icon <emoji>`.
- **Separate Per-Bot Matrix Identities (Left-Side Replies in Beeper)**: Bind each bot to its own Matrix account via `/matrix bind` (or `.env`) so replies render on the **left** in Beeper with distinct display name/avatar, native typing indicator (`m.typing`), `👀` acknowledgment reactions, and in-place streaming edits (`m.replace`). Falls back seamlessly to Beeper Local API when unconfigured.
- **Codex-Style Thinking Animation + CoT + Token Streaming**: Streams replies token-by-token via SSE (`POST /api/agent/command/stream`) with an animated Braille spinner (`⠋..⠏`) and concise Chain-of-Thought reasoning block updated in place inside Beeper and the CLI.
- **Freeform Questions Behind Any `/` Command**: Append natural language to commands (e.g., `/repos which repo needs attention first?`, `/prs flag risky diffs`, `/issues cluster open bugs`, `/topics what is surging?`) to inject live data context and stream an `agent_01` analysis.
- **Live `/` Command Palette in Beeper + Tab-Autocomplete CLI**:
  - **In Beeper**: Type `/` in a bot room's composer and wait for the command card to appear in the conversation. Add a prefix like `/re` to narrow the matches. Send a command or clear the draft to dismiss the card.
  - **In Terminal (`./chat.sh`)**: Codex-style interactive CLI (`prompt_toolkit` + `rich`) with instant `/` live dropdown & Tab autocomplete, live bot/repo suggestions, left-aligned streaming bot panels, and `/use <slug>` bot switching.
- **Quiet-by-Default (Pull, Don't Spam)**: Background sync updates SQLite silently without flooding rooms. Toggle per-bot notifications anytime with `/notify on|off`.
- **Safe-by-Default & Privacy First**:
  - Reply drafts are written to Beeper's native Draft Box — never auto-sent.
  - WeChat accounts/chats are strictly ignored at the connector layer.
  - PII & secrets are sanitized before LLM calls.
  - **7 Objective Dimensions (Zero Black-Box Scoring)** for every clustered topic.

## Quick Start

```bash
# 1. Install Python virtualenv & verify tests
./install.sh

# 2. Configure API keys in .env (AGENT_01_API_KEY / BEEPER_ACCESS_TOKEN)
cp -n .env.example .env

# 3. Run headless Beeper multi-bot daemon
./start.sh --headless

# 4. (Optional) Launch Codex-style interactive CLI with Tab autocomplete
./chat.sh
# Or start backend + CLI together:
./start.sh --chat
```

## Giving Each Bot Its Own Left-Side Matrix Identity (1-Minute Setup)

Because Beeper Desktop Local API posts as your own account (`isSelf: true`, right side), giving each bot its own Matrix account makes its replies appear on the **left** with its own name and avatar:

1. Create a free Matrix account for the bot (e.g., on `https://matrix.org` or your own Synapse/Conduit homeserver) and copy its access token.
2. In Beeper Desktop, invite `@your_bot:matrix.org` into that bot's Command Room.
3. Inside that room (or via `./chat.sh`), run:
   ```text
   /matrix bind https://matrix.org @your_bot:matrix.org <access_token>
   ```
   (Or set `MATRIX_HOMESERVER`, `MATRIX_BOT_<SLUG>_USER_ID`, and `MATRIX_BOT_<SLUG>_ACCESS_TOKEN` in `.env`.)
4. Verify anytime with `/matrix status` or `/matrix test`.

## Commands (works with `/` or `\`)

| Category | Commands |
|---|---|
| **Browse** *(append any question for CoT)* | `/status`, `/briefing`, `/repos`, `/prs [n]`, `/issues [n]`, `/topics [active\|snoozed\|all]`, `/topic <id>`, `/search <kw>` |
| **Manage** | `/sync [all]`, `/notify on\|off`, `/sources`, `/watch <type> <target>`, `/unwatch <id>` |
| **Actions** | `/draft <id> [adopt\|snooze\|decline] [discord\|x\|github]`, `/snooze <id>`, `/resolve <id>`, `/rules`, `/rule <text>`, `/clear` |
| **Bots & Identity** | `/bots`, `/newbot <slug> <type> <target>`, `/matrix [status\|bind\|test\|invite\|unbind]`, `/icon <emoji>`, `/persona <instructions>`, `/help [cmd]` |

## API Endpoints (Highlights)

- `POST /api/agent/command/stream` — SSE stream emitting `meta`, `step`, `thought_delta`, `content_delta`, and `done`.
- `GET /api/agent/completions?prefix=/re&project_slug=hypit` — Live slash-command & subcommand completions.
- `POST /api/groups/{slug}/matrix` — Bind, verify, and join a per-bot Matrix identity.
- `POST /api/daemon/palettes/sync` — Trigger a Beeper composer draft check for the live `/` command palette.
- `POST /api/beeper/rooms/avatars` — Regenerate and apply crisp gradient PNG icons to all bot rooms and Matrix profiles.

## Testing

```bash
cd backend && PYTHONPATH=. .venv/bin/pytest -v
```
