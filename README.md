# Signal-First CRMbot

A **Beeper-native headless multi-bot autonomous agent** for open-source maintainers and builders. Plugs directly into **Beeper Desktop** (no extra web dashboard required) to monitor GitHub repos/users, Discord, X, and Reddit with **quiet-by-default** syncing, **zero black-box scoring**, and **Safe-by-Default** reply drafting.

## Features

- **Beeper-Native Multi-Bot Rooms**: Run isolated bots per project (`⚡ hypit`, `🧭 Agent Reach`, `🐙 vincentwei1021`, or create your own with `/newbot`) directly inside Beeper Desktop.
- **Quiet-by-Default (Pull, Don't Spam)**: Background sync updates SQLite silently without flooding rooms. Toggle per-bot notifications anytime with `/notify on|off`.
- **Flexible Commands + Freeform Agent Chat**: Use `/` (or `\`) for instant commands (`/help`, `/status`, `/repos`, `/prs`, `/issues`, `/topics`, `/draft`, `/sync`, `/icon`, `/persona`, `/clear`) or chat naturally with multi-turn memory powered by `agent_01` / OpenAI-compatible LLMs.
- **Customizable Icons & Agent Freedom**: Personalize each bot's icon (`/icon 🚀`) and persona/autonomy instructions (`/persona ...`) per room.
- **Safe-by-Default & Privacy First**:
  - Strictly ignores WeChat accounts across all Beeper endpoints.
  - Never auto-sends external messages; reply drafts are written into Beeper's native draft box.
  - Sanitizes secrets/PII locally before any LLM call.

## Quick Install

```bash
git clone https://github.com/Laurence-Wu/CRMbot.git
cd CRMbot
chmod +x install.sh start.sh
./install.sh
```

Edit `.env` with your `AGENT_01_API_KEY` (or `DEEPSEEK_API_KEY`) and `BEEPER_ACCESS_TOKEN`, then start:

```bash
# Recommended: Headless Beeper-only mode (no frontend needed)
./start.sh --headless

# Or full mode (Backend + optional React UI)
./start.sh
```

## Beeper Commands

Type `/` or `/help` in any bot's Command Room (or `/help <cmd>` for details):

| Category | Commands |
| --- | --- |
| **Browse** | `/status`, `/briefing`, `/repos`, `/prs [n]`, `/issues [n]`, `/topics`, `/topic <id>`, `/search <kw>` |
| **Manage** | `/sync [all]`, `/notify on\|off`, `/sources`, `/watch <type> <target>`, `/unwatch <id>` |
| **Actions** | `/draft <id> [adopt\|snooze\|decline] [discord\|x\|github]`, `/snooze <id>`, `/resolve <id>`, `/clear` |
| **Bots & Freedom** | `/bots`, `/newbot <slug> <type> <target>`, `/icon <emoji>`, `/persona <instructions>`, or chat naturally |

## Testing

```bash
cd backend && PYTHONPATH=. .venv/bin/pytest -v
```
