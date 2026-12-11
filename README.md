# Signal-First CRMbot

A **Beeper-native headless multi-bot autonomous agent** for open-source maintainers and builders. It plugs into **Beeper Desktop** with per-bot Matrix identities, live `/` command discovery, quiet syncing, and reply drafts for review.

## Features

- **One Bot and one Beeper conversation per project**. Open the project controls in Beeper to browse recent GitHub, Discord, X, and other linked activity together. Each Bot keeps its own sources, topics, history, and memory across platforms.
- **Project resources across platforms**. Link GitHub repos, X profiles, Discord communities, and Reddit subreddits to enable monitoring. Attach individual posts, documents, Slack or Telegram URLs, and other webpages as project references. Each Bot can cite its own references in answers.
- **One finished reply in Beeper**. Configure a bot identity with `/matrix bind` to show its own avatar and Beeper's native typing indicator during longer waits. Projects using the Beeper Local API display the final reply when it is ready. The terminal and SSE API still support streamed answers.
- **Quick commands run directly**. `/inbox` reads pending topics, `/updates` shows recent product problems reported across platforms, and `/search` finds local messages. `/help` shows everyday commands and `/help all` shows the full list. Append a question to commands such as `/repos`, `/prs`, `/issues`, or `/topics` for project-aware analysis.
- **Live `/` Command Palette in Beeper + Tab-Autocomplete CLI**:
  - Type `/` in a Beeper project room for six common commands. Keep typing to find other commands. The macOS companion shows suggestions above the composer and inserts the option you choose into the draft.
  - **In Terminal (`./chat.sh`)**: Codex-style interactive CLI (`prompt_toolkit` + `rich`) with instant `/` live dropdown & Tab autocomplete, live bot/repo suggestions, left-aligned streaming bot panels, and `/use <slug>` bot switching.
- **Quiet by default**. Enable summary notifications from the project panel to get one grouped update in the project conversation when new signals arrive.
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

## Command menu above the Beeper composer on macOS

With the CRMbot backend running, launch the companion with `./macos/composer.sh --request-access`. Enable **CRMbot Composer** in macOS **Privacy & Security → Accessibility** to open the menu and choose with the mouse. Enable **Input Monitoring** for keyboard selection if macOS offers it. If a permission is missing, click **CRMbot** in the macOS menu bar. Open the relevant setting, or choose **复制 / 命令** to copy a command and paste it into a Beeper project room. `./macos/composer.sh --check` reports the installed app's access.

For everyday use, run `./macos/composer.sh`. If the installed app lacks Accessibility and macOS already authorizes the terminal launch, the script starts the companion in that terminal context. `--check` lists those permissions on the `terminal_` lines.

In a CRMbot command room, type `/` to open the menu above the composer. Continue typing to filter. Scroll to see more options and click one to insert it. With Input Monitoring available, you can also move with **↑ / ↓**, insert with **Tab** or **Return**, and dismiss with **Esc**. Send the completed command from Beeper after the menu closes. Give each project room a distinct title so the companion can recognize it.

Start with `/inbox` for pending topics or `/updates [platform]` for the latest across linked feeds. `/search <keyword>` returns signal IDs. Use `/open signal <id>` for a signal or `/open <id>` for a topic. `/draft <id>` prepares a reply for review and fills the target input box when it's empty. The Bot's reply contains the prepared draft.

## Keyboard shortcuts in the web console

Type `/` in the composer and keep typing to filter. On touchscreens, tap the `/` button and then a suggestion. Use **↑ / ↓** to move through suggestions, **Tab** to fill the highlighted item, and **Esc** to close the menu. **Enter** fills a selected suggestion or executes the completed draft. **Shift+Enter** adds a line, while **Ctrl+R** searches recent commands for the current console. Press **↑** on an empty draft to recall the latest command and **↓** to step back toward the empty draft.

The `/mobile` preview has a **命令** button with the read-only preview commands. `/clear` resets that local command panel. In `./chat.sh`, **Ctrl+J** adds a line and **Ctrl+R** searches the terminal prompt history.

## Project controls in Beeper

The **项目** button opens a popover that follows the Beeper window. The overview shows five recent items and opens an item when you click its row. Use the platform filters to narrow the activity, or click the chat bubble to open the project conversation. Click **+** to create a project or **添加来源** to link a repository, community, or document. Each project can sync on demand and opt in to grouped summaries.

Click outside the overview or press **Esc** to close it. Switching apps keeps an unfinished project or source form. The popover reuses recent project data for its first paint and follows the macOS **Reduce motion** setting.

Existing GitHub-only conversations can be archived in Beeper. The project's main conversation receives future updates and the archived transcript remains available in Beeper's archive.

Add a question or an instruction after a command, such as `/inbox which issue should we handle first?` or `/draft 12 ask for a minimal reproduction in a friendly tone`. Short interactive requests take the fast model. Cross-channel comparisons, debugging, and prioritization take the capable model. Quick database commands return directly. Set `CRMBOT_LLM_FAST_MODEL` and `CRMBOT_LLM_CAPABLE_MODEL` to use a different pair with your provider.

Model replies, drafts, and classification reasons use the same writing rules. English follows ASD-STE100 Issue 9. In other languages, the bot writes short, natural sentences in the reader's language. A custom persona can change the tone within these rules. The bot keeps technical identifiers, commands, and quotes as supplied. [ASD Simplified Technical English](https://www.asd-ste100.org/)

## Connect an external channel

Create a binding locally with `POST /api/projects/{slug}/channels`. Pass a `platform` and the adapter's exact `channel_key`. Supported platform identifiers are `discord`, `github`, `matrix`, `reddit`, `slack`, `telegram`, `webhook`, and `x`.

The response includes the binding ID and a bearer token shown at creation. Store the token in the adapter. Each adapter verifies its provider's events and sends normalized JSON to `POST /api/project-channels/{id}/signals` with the token in `Authorization`. The body takes `channel_key`, `event_id`, and `text`, with optional `author`, `title`, `url`, `occurred_at`, and attachment links. A repeated event in the same binding is deduplicated.

Send `channel_key` and `command` to `POST /api/project-channels/{id}/commands` for a read-only reply from the same Bot. It returns the reply to the adapter over HTTP. The gateway stores incoming signals and leaves platform delivery to the adapter. Revoke a token by deleting its binding with `DELETE /api/projects/{slug}/channels/{id}`.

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

## Slash commands

Type `/` for `/inbox`, `/updates`, `/brief`, `/ask`, `/search`, `/draft`, and `/help`. Continue typing to find a specific command. `/help <command>` explains its arguments and what it waits for. `/help all` lists the full catalogue.

`/brief` groups reported product problems by platform and links to the original reports. Use `/updates github` or `/updates x` for a single platform, `/search <keyword>` for saved messages, and `/brief What should I prioritize?` for suggested next steps.

The macOS Composer Companion shows **详情**, **更新**, and **追问** beside supported bot replies in Beeper Desktop. Details show product reports and a separate area for community comments. Each item links to its original. Refresh uses the original view for briefings and other repeatable reports. Follow-up fills an empty Beeper composer for you to review and send.

Open **Bot Creator** at the top of Beeper Desktop or from the web header. Search for a project and select the sources you want to add. Bot Creator finds public repositories and links published by those projects. Set `GEMINI_API_KEY` to rank the candidates with Gemini 4 Neon. You can also enter a key for a single search.

| Execution path | Examples |
|---|---|
| Local project data | `/inbox`, `/updates github`, `/brief`, `/search login`, `/project list`, `/resolve 42`, `/clear` in the web console or terminal |
| Beeper interaction | `/open signal 42`, `/project open hypit`, `/clear` in Beeper, `/matrix invite` |
| Network sources | `/sync`, `/sync all`, `/watch discord <invite>` |
| Model response | `/ask What changed?`, `/brief What should I prioritize?`, `/draft 42`, `/repos which repository needs attention?` |

`/clear` resets the current project's conversation. In Beeper it opens a fresh project room and retires the previous room. Signals, topics, and drafts remain available. `/clear-history` clears those project records as well.

Saved scripts can still run `/briefing`, `/projects`, `/adopt`, and `/newbot`.

## API Endpoints (Highlights)

- `GET /api/projects` and `POST /api/projects` list and create projects. `GET /api/projects/{slug}` returns the Bot, rooms, references, monitored sources, and channel bindings.
- `GET` and `POST /api/projects/{slug}/links` list and add links. Send `monitor: false` to save a supported source URL as a reference only.
- `POST /api/agent/command/stream` — SSE stream emitting `meta`, `step`, `thought_delta`, `content_delta`, and `done`.
- `GET /api/agent/completions?prefix=/re&project_slug=hypit` returns prefix matches. Use `prefix=/&catalog=true` for the full catalogue.
- `POST /api/groups/{slug}/matrix` — Bind, verify, and join a per-bot Matrix identity.
- `POST /api/beeper/rooms/avatars` — Regenerate and apply crisp gradient PNG icons to all bot rooms and Matrix profiles.

## Testing

```bash
cd backend && PYTHONPATH=. .venv/bin/pytest -v
```

## Mobile evaluation preview

Run `./start-mobile-preview.sh` and open `http://<Mac-LAN-address>:8766/mobile` from the same network. The preview uses the current frontend build and a temporary sandbox database. The phone can compare tap, double tap, hold, and right swipe on the same inbox card. All four call the existing CRMbot inbox command.

Beeper’s mobile client is a separate route for using existing rooms. CRMbot’s floating command palette and project popover are part of the macOS companion. [Beeper platform availability](https://www.beeper.com/) · [Beeper Desktop API](https://www.beeper.com/desktop-api)
