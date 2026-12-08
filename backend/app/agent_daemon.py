from __future__ import annotations

import asyncio
import difflib
import html
import json
import logging
import re
from typing import Any, AsyncIterator

from .avatar_gen import generate_bot_avatar
from .command_room import CommandRoom
from .connectors.beeper import BeeperConnector
from .connectors.discord_conn import extract_discord_invite_code
from .connectors.matrix_bot import MatrixBotConnector
from .connectors.x_conn import normalize_x_handle
from .db import Database, utcnow_iso
from .engine import SignalEngine

logger = logging.getLogger(__name__)

# Animated Braille spinner frames for Codex-style live thinking in Beeper
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Canonical slash commands for help, Beeper prefix auto-completion, and /api/agent/completions
SLASH_COMMANDS: dict[str, dict[str, Any]] = {
    "status": {"category": "Browse", "usage": "status [question]", "desc": "Bot health, LLM, Matrix identity & signal counts (or ask a question about status).", "freeform": True},
    "briefing": {"category": "Browse", "usage": "briefing [question]", "desc": "Post Signal-First daily briefing (or ask a question over today's briefing).", "freeform": True},
    "repos": {"category": "Browse", "usage": "repos [question]", "desc": "Live GitHub repos overview — append any question for CoT analysis.", "freeform": True},
    "prs": {"category": "Browse", "usage": "prs [n|question]", "desc": "Recent Open PRs with diff stats — append any question to triage/review.", "freeform": True},
    "issues": {"category": "Browse", "usage": "issues [n|question]", "desc": "Recent Open Issues — append any question to cluster or prioritize.", "freeform": True},
    "topics": {"category": "Browse", "usage": "topics [active|snoozed|all|question]", "desc": "Clustered topics with 7 objective dimensions — append any question.", "freeform": True},
    "topic": {"category": "Browse", "usage": "topic <id> [question]", "desc": "Full 7-dimension breakdown for topic <id> — append any question.", "freeform": True},
    "search": {"category": "Browse", "usage": "search <keyword>", "desc": "Full-text search across this bot's synced signals.", "freeform": False},
    "sync": {"category": "Manage", "usage": "sync [all]", "desc": "Pull latest signals silently (`sync all` syncs every bot).", "freeform": False},
    "notify": {"category": "Manage", "usage": "notify [on|off|status]", "desc": "Toggle automatic push notifications for this bot (default OFF).", "freeform": False},
    "sources": {"category": "Manage", "usage": "sources [question]", "desc": "List monitored sources — append any question.", "freeform": True},
    "watch": {"category": "Manage", "usage": "watch <github|github_user|x|discord|reddit> <target>", "desc": "Add a monitored source.", "freeform": False},
    "unwatch": {"category": "Manage", "usage": "unwatch <id_or_identifier>", "desc": "Remove a monitored source.", "freeform": False},
    "draft": {"category": "Actions", "usage": "draft <topic_id> [adopt|snooze|decline] [discord|x|github]", "desc": "Generate Safe-by-Default reply draft into Beeper's draft box.", "freeform": False},
    "snooze": {"category": "Actions", "usage": "snooze <topic_id> [reason]", "desc": "Snooze a topic for later resurface.", "freeform": False},
    "resolve": {"category": "Actions", "usage": "resolve <topic_id>", "desc": "Mark a topic as adopted/resolved.", "freeform": False},
    "adopt": {"category": "Actions", "usage": "adopt <topic_id>", "desc": "Alias for resolve <topic_id>.", "freeform": False},
    "rules": {"category": "Actions", "usage": "rules [question]", "desc": "Show active Procedural Memory filter rules — append any question.", "freeform": True},
    "rule": {"category": "Actions", "usage": "rule <text>", "desc": "Add a new filter/triage rule immediately.", "freeform": False},
    "clear": {"category": "Actions", "usage": "clear", "desc": "Wipe this bot's DB history and both Beeper rooms.", "freeform": False},
    "bots": {"category": "Bots", "usage": "bots [question]", "desc": "List all bots, rooms, and Matrix identities — append any question.", "freeform": True},
    "group": {"category": "Bots", "usage": "group [slug]", "desc": "View or switch default active bot.", "freeform": False},
    "newbot": {"category": "Bots", "usage": "newbot <slug> <github|github_user|x|discord> <target>", "desc": "Create a new isolated Beeper bot and rooms.", "freeform": False},
    "matrix": {"category": "Identity", "usage": "matrix [status|bind <homeserver> <@bot:domain> <token>|test|invite|unbind]", "desc": "Configure separate Matrix identity so this bot replies on the LEFT in Beeper.", "freeform": False},
    "icon": {"category": "Identity", "usage": "icon <emoji>", "desc": "Set this bot's icon.", "freeform": False},
    "persona": {"category": "Identity", "usage": "persona [instructions|clear]", "desc": "View or customize this agent's persona & autonomy directives.", "freeform": False},
    "ask": {"category": "AI", "usage": "ask <question>", "desc": "Ask agent_01 directly with CoT reasoning (or chat without any prefix).", "freeform": True},
    "help": {"category": "AI", "usage": "help [cmd]", "desc": "Show commands or details for a specific command.", "freeform": False},
}

# Prefixes used by the bot itself when posting into Beeper rooms, so the
# listener never responds to its own messages (since Beeper local API sends
# messages under the user's Matrix account).
BOT_ZERO_WIDTH_MARKER = "\u200b"
BOT_MESSAGE_PREFIXES = (
    BOT_ZERO_WIDTH_MARKER,
    "🤖",
    "⚡",
    "🧭",
    "🐙",
    "🛡️",
    "📋",
    "🧹",
    "✦",
    "⠋",
    "⠙",
    "⠹",
    "⠸",
    "⠼",
    "⠴",
    "⠦",
    "⠧",
    "⠇",
    "⠏",
    "**🤖",
    "**⚡",
    "**🧭",
    "**🐙",
    "**🛡️",
    "**📋",
    "**🧹",
)


def _strip_html(raw: str) -> str:
    """Convert Beeper HTML-formatted message text back to plain text."""
    text = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*<p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def is_bot_generated_message(text: str) -> bool:
    """Return True if a Beeper room message was posted by Signal-First Agent itself."""
    cleaned = _strip_html(text)
    if not cleaned:
        return True
    if cleaned.lower() in ("you joined the chat", "you created the room"):
        return True
    return any(cleaned.startswith(prefix) for prefix in BOT_MESSAGE_PREFIXES)


class BeeperAgentDaemon:
    """Headless multi-bot autonomous agent plugged directly into local Beeper Desktop.

    1. Polls EVERY configured project group's Beeper Command Room concurrently
       (`hypit`, `agent-reach`, `vincentwei1021`, plus dynamically added bots).
    2. Scopes every slash command and agent_01-powered natural-language query to
       the specific bot room's `project_slug`.
    3. Periodically syncs monitored sources across all projects (GitHub repos/users,
       X public, Discord servers, Reddit, Beeper Discord/X — strictly ignoring WeChat)
       and pushes deduplicated GitHub Issue/PR cards to each bot's own GitHub room.
    4. Enforces Safe-by-Default: external replies are ONLY written to Beeper's
       native draft box (`PATCH /v1/chats/{chatID}`), never auto-sent.
    """

    def __init__(
        self,
        database: Database,
        beeper: BeeperConnector,
        engine: SignalEngine,
        command_room: CommandRoom,
        *,
        matrix_bot: MatrixBotConnector | None = None,
        poll_interval_sec: float = 1.2,
        sync_interval_sec: float = 180.0,
    ) -> None:
        self.db = database
        self.beeper = beeper
        self.engine = engine
        self.command_room = command_room
        self.matrix_bot = matrix_bot or MatrixBotConnector(database)
        self.poll_interval_sec = poll_interval_sec
        self.sync_interval_sec = sync_interval_sec

        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._last_poll_at: str | None = None
        self._last_sync_at: str | None = None
        self._last_sync_mono: float = 0.0
        self._commands_handled: int = 0
        self._sync_cycles: int = 0
        self._last_error: str | None = None
        self._active_palettes: dict[str, dict[str, str]] = {}

    def _get_polled_rooms(self) -> list[dict[str, Any]]:
        """Return unique (project_slug, group_name, chat_id) tuples across all project groups."""
        rooms: list[dict[str, Any]] = []
        seen: set[str] = set()
        for g in self.db.list_project_groups():
            cid = (g.get("demo_chat_id") or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                rooms.append(
                    {
                        "project_slug": g["slug"],
                        "group_name": g["name"],
                        "chat_id": cid,
                        "matrix_configured": bool(g.get("matrix_configured")),
                        "matrix_user_id": g.get("matrix_user_id") or "",
                    }
                )
        fallback_cid = self.db.get_setting("beeper_demo_chat_id", "").strip()
        if fallback_cid and fallback_cid not in seen:
            active = self.db.get_active_project_group()
            rooms.append(
                {
                    "project_slug": active.get("slug", "hypit"),
                    "group_name": active.get("name", "hypit"),
                    "chat_id": fallback_cid,
                    "matrix_configured": bool(active.get("matrix_configured")),
                    "matrix_user_id": active.get("matrix_user_id") or "",
                }
            )
        return rooms

    def _get_bot_matrix_user_ids(self) -> set[str]:
        ids: set[str] = set()
        for g in self.db.list_project_groups():
            uid = (g.get("matrix_user_id") or "").strip().lower()
            if uid:
                ids.add(uid)
        return ids

    def _transport_for(self, project_slug: str) -> str:
        return "matrix" if self.matrix_bot.is_configured(project_slug) else "beeper"

    async def _send_room_message(
        self, project_slug: str, chat_id: str, markdown_text: str, *, allow_matrix: bool = True
    ) -> dict[str, Any]:
        """Send via per-bot Matrix identity (LEFT side in Beeper) when configured, else Beeper Local API."""
        if allow_matrix and self.matrix_bot.is_configured(project_slug):
            mres = await self.matrix_bot.send_message(project_slug, chat_id, markdown_text)
            if mres.get("ok"):
                return {**mres, "transport": "matrix"}
            logger.warning(
                "Matrix send failed for %s (%s), falling back to Beeper Local API",
                project_slug,
                mres.get("message"),
            )
        safe_text = (
            markdown_text
            if markdown_text.startswith(BOT_ZERO_WIDTH_MARKER)
            else f"{BOT_ZERO_WIDTH_MARKER}{markdown_text}"
        )
        bres = await self.beeper.send_message(chat_id, safe_text)
        return {**bres, "transport": "beeper"}

    async def _edit_room_message(
        self, project_slug: str, chat_id: str, message_id: str, markdown_text: str, transport: str
    ) -> dict[str, Any]:
        if transport == "matrix":
            return await self.matrix_bot.edit_message(project_slug, chat_id, message_id, markdown_text)
        safe_text = (
            markdown_text
            if markdown_text.startswith(BOT_ZERO_WIDTH_MARKER)
            else f"{BOT_ZERO_WIDTH_MARKER}{markdown_text}"
        )
        return await self.beeper.edit_message(chat_id, message_id, safe_text)

    async def _delete_room_message(
        self, project_slug: str, chat_id: str, message_id: str, transport: str
    ) -> dict[str, Any]:
        if transport == "matrix":
            return await self.matrix_bot.redact_message(project_slug, chat_id, message_id)
        return await self.beeper.delete_message(chat_id, message_id)

    async def _react_room_message(
        self, project_slug: str, chat_id: str, message_id: str, emoji: str = "👀"
    ) -> None:
        if not message_id:
            return
        try:
            if self.matrix_bot.is_configured(project_slug):
                res = await self.matrix_bot.react_message(project_slug, chat_id, message_id, emoji)
                if res.get("ok"):
                    return
            await self.beeper.add_reaction(chat_id, message_id, emoji)
        except Exception:
            pass

    async def _unreact_room_message(self, chat_id: str, message_id: str, emoji: str = "👀") -> None:
        if not message_id:
            return
        try:
            await self.beeper.remove_reaction(chat_id, message_id, emoji)
        except Exception:
            pass

    async def _set_typing(self, project_slug: str, chat_id: str, typing: bool) -> None:
        if self.matrix_bot.is_configured(project_slug):
            try:
                await self.matrix_bot.set_typing(project_slug, chat_id, typing=typing)
            except Exception:
                pass

    def get_completions(self, prefix: str = "", project_slug: str | None = None) -> dict[str, Any]:
        """Return matching slash commands and dynamic suggestions (bots, repos) for live autocomplete."""
        raw = (prefix or "").strip()
        used_backslash = raw.startswith("\\")
        p = "\\" if used_backslash else "/"
        cleaned = raw.lstrip("/\\")
        parts = cleaned.split(None, 1)
        cmd_part = parts[0].lower() if parts else ""
        arg_part = parts[1].strip().lower() if len(parts) > 1 else ""

        matches: list[dict[str, Any]] = []
        if not cmd_part:
            for name, meta in SLASH_COMMANDS.items():
                matches.append({"command": f"{p}{name}", "name": name, **meta})
        else:
            for name, meta in SLASH_COMMANDS.items():
                if name.startswith(cmd_part):
                    matches.append({"command": f"{p}{name}", "name": name, **meta})
            if not matches:
                fuzzy = difflib.get_close_matches(cmd_part, list(SLASH_COMMANDS.keys()), n=6, cutoff=0.45)
                for name in fuzzy:
                    matches.append({"command": f"{p}{name}", "name": name, **SLASH_COMMANDS[name]})

        sub_suggestions: list[dict[str, str]] = []
        slug = (project_slug or self.db.get_active_project_group().get("slug") or "hypit").strip().lower()
        if cmd_part == "matrix":
            for sub, desc in (
                ("status", "Show current Matrix left-side identity status"),
                ("bind <homeserver> <@bot:domain> <token>", "Bind a dedicated Matrix bot account"),
                ("test", "Verify token and send a test message from the left"),
                ("invite", "Invite and join this bot into its Beeper rooms"),
                ("unbind", "Revert to Beeper Local API"),
            ):
                if not arg_part or sub.startswith(arg_part):
                    sub_suggestions.append({"value": f"{p}matrix {sub}", "desc": desc})
        elif cmd_part == "notify":
            for sub, desc in (
                ("on", "Enable auto-push for this bot"),
                ("off", "Quiet mode (default)"),
                ("status", "Check notify setting"),
            ):
                if not arg_part or sub.startswith(arg_part):
                    sub_suggestions.append({"value": f"{p}notify {sub}", "desc": desc})
        elif cmd_part == "group":
            for g in self.db.list_project_groups():
                if not arg_part or g["slug"].startswith(arg_part):
                    sub_suggestions.append(
                        {"value": f"{p}group {g['slug']}", "desc": f"Switch to {g.get('icon') or '🤖'} {g['name']}"}
                    )
        elif cmd_part == "watch":
            for kind, ex in (
                ("github", "owner/repo"),
                ("github_user", "username"),
                ("x", "@handle"),
                ("discord", "invite_url"),
                ("reddit", "r/subreddit"),
            ):
                if not arg_part or kind.startswith(arg_part):
                    sub_suggestions.append({"value": f"{p}watch {kind} <{ex}>", "desc": f"Monitor {kind}"})
        elif cmd_part in ("repos", "prs", "issues", "topics"):
            for prompt_hint in (
                "which needs attention first?",
                "summarize top priorities",
                "flag risks or blockers",
            ):
                if not arg_part or arg_part in prompt_hint:
                    sub_suggestions.append(
                        {"value": f"{p}{cmd_part} {prompt_hint}", "desc": "Stream CoT analysis over live data"}
                    )

        repos = [
            s["identifier"]
            for s in self._list_monitored_sources(project_slug=slug)
            if s.get("source_type") in ("github_repo", "github_user")
        ]
        bots = [g["slug"] for g in self.db.list_project_groups()]
        return {
            "prefix": raw,
            "project_slug": slug,
            "commands": matches,
            "subcommands": sub_suggestions,
            "bots": bots,
            "repos": repos,
        }

    def build_command_palette(self, draft_text: str, group: dict[str, Any]) -> str:
        """Render an interactive live `/` command palette inside Beeper as the user types."""
        raw = (draft_text or "").strip()
        used_backslash = raw.startswith("\\")
        p = "\\" if used_backslash else "/"
        comp = self.get_completions(raw, project_slug=group.get("slug"))
        cmds = comp["commands"]
        subs = comp["subcommands"]
        ic = (group.get("icon") or "🤖").strip()
        gname = group.get("name") or group.get("slug") or "bot"

        if subs:
            lines = [f"✦ **{ic} {gname} · Suggestions for `{raw}`**"]
            for s in subs[:6]:
                lines.append(f"- `{s['value']}` — {s['desc']}")
            lines.append("_Tip: append any question after a command to stream CoT analysis._")
            return "\n".join(lines)

        if raw in ("/", "\\"):
            by_cat: dict[str, list[str]] = {}
            for c in cmds:
                by_cat.setdefault(c["category"], []).append(f"`{p}{c['name']}`")
            lines = [
                f"✦ **{ic} {gname} · Command Palette** _(type `{p}<prefix>` to filter, or add any question after a command)_"
            ]
            for cat in ("Browse", "Manage", "Actions", "Bots", "Identity", "AI"):
                if cat in by_cat:
                    lines.append(f"- **{cat}**: " + " · ".join(by_cat[cat]))
            return "\n".join(lines)

        if not cmds:
            return f"✦ **{ic} {gname}** — No command matching `{raw}`. Clear or send `{p}help` for all commands."

        if len(cmds) == 1:
            c = cmds[0]
            freeform_note = " · _append any question for CoT_" if c.get("freeform") else ""
            return (
                f"✦ **{ic} {gname} · Match for `{raw}`**\n"
                f"- `{p}{c['usage']}` — {c['desc']}{freeform_note}"
            )

        lines = [f"✦ **{ic} {gname} · Matching `{raw}`** ({len(cmds)})"]
        for c in cmds[:8]:
            lines.append(f"- `{p}{c['usage']}` — {c['desc']}")
        return "\n".join(lines)

    async def _clear_ephemeral_palette(self, chat_id: str) -> None:
        state = self._active_palettes.pop(chat_id, None)
        if not state:
            return
        mid = state.get("message_id") or ""
        if mid:
            await self._delete_room_message(
                state.get("project_slug") or "hypit",
                chat_id,
                mid,
                state.get("transport") or "beeper",
            )

    async def sync_live_command_palettes_once(self) -> dict[str, Any]:
        """Watch live Beeper composer drafts (`GET /v1/chats/{id}`) so typing `/` pops up a live command list."""
        updated = 0
        cleared = 0
        for room in self._get_polled_rooms():
            chat_id = room["chat_id"]
            pslug = room["project_slug"]
            chat = await self.beeper.get_chat(chat_id)
            if not chat:
                continue
            draft_obj = chat.get("draft")
            draft_text = _strip_html(str(draft_obj.get("text") or "")) if isinstance(draft_obj, dict) else ""

            should_show = (
                bool(draft_text)
                and draft_text[0] in ("/", "\\")
                and "\n" not in draft_text
                and len(draft_text) <= 32
                and len(draft_text.split()) <= 2
            )
            prev = self._active_palettes.get(chat_id)

            if should_show:
                if prev and prev.get("draft") == draft_text:
                    continue
                group = self.db.get_project_group(pslug) or {"slug": pslug, "name": room["group_name"], "icon": "🤖"}
                palette_md = self.build_command_palette(draft_text, group)
                if prev and prev.get("message_id"):
                    eres = await self._edit_room_message(
                        pslug, chat_id, prev["message_id"], palette_md, prev.get("transport") or "beeper"
                    )
                    if eres.get("ok"):
                        prev["draft"] = draft_text
                        prev["message_id"] = str(eres.get("message_id") or prev["message_id"])
                        updated += 1
                        continue
                sres = await self._send_room_message(pslug, chat_id, palette_md)
                if sres.get("ok"):
                    mid = str(sres.get("message_id") or "")
                    transport = str(sres.get("transport") or "beeper")
                    if transport == "beeper" and mid:
                        mid = await self.beeper.resolve_message_id(chat_id, mid, retries=3, delay_sec=0.15)
                    self._active_palettes[chat_id] = {
                        "draft": draft_text,
                        "message_id": mid,
                        "transport": transport,
                        "project_slug": pslug,
                    }
                    updated += 1
            elif prev:
                await self._clear_ephemeral_palette(chat_id)
                cleared += 1
        return {"updated": updated, "cleared": cleared}

    @staticmethod
    def _format_live_bubble(
        icon: str,
        group_name: str,
        *,
        step: str = "",
        thought: str = "",
        content: str = "",
        done: bool = False,
        frame_idx: int = 0,
        is_matrix: bool = False,
    ) -> str:
        """Render a Codex-style live animated thinking + CoT + streaming answer bubble for Beeper."""
        ic = (icon or "🤖").strip() or "🤖"
        prefix = "" if is_matrix else BOT_ZERO_WIDTH_MARKER

        def _quote_thought(raw_thought: str, *, live: bool) -> str:
            lines = [ln.strip() for ln in raw_thought.strip().splitlines() if ln.strip()]
            if not lines:
                return ""
            if live and len(lines) > 5:
                lines = lines[-5:]
            elif not live and len(lines) > 6:
                lines = lines[:6]
            quoted = "\n".join(f"> {ln[:180]}" for ln in lines)
            return f"> 💭 **Thinking**\n{quoted}"

        if not done:
            spin = SPINNER_FRAMES[frame_idx % len(SPINNER_FRAMES)]
            label = step or ("Streaming response…" if content else ("Reasoning…" if thought else "Thinking…"))
            header = f"{prefix}{spin} **{group_name}** · _{label}_"
            blocks = [header]
            if thought.strip():
                blocks.append(_quote_thought(thought, live=True))
            if content.strip():
                blocks.append(f"{content.rstrip()} ▍")
            return "\n\n".join(blocks)

        body = content.strip()
        if not body:
            return ""
        thought_block = _quote_thought(thought, live=False) if thought.strip() else ""
        if is_matrix:
            if thought_block:
                return f"{thought_block}\n\n{body}"
            return body
        if thought_block:
            return f"{prefix}{ic} **{group_name}**\n{thought_block}\n\n{body}"
        if any(body.startswith(p) for p in BOT_MESSAGE_PREFIXES):
            return f"{prefix}{body}"
        return f"{prefix}{ic} {body}"

    def get_status(self) -> dict[str, Any]:
        polled = self._get_polled_rooms()
        return {
            "running": self._running,
            "poll_interval_sec": self.poll_interval_sec,
            "sync_interval_sec": self.sync_interval_sec,
            "last_poll_at": self._last_poll_at,
            "last_sync_at": self._last_sync_at,
            "commands_handled": self._commands_handled,
            "sync_cycles": self._sync_cycles,
            "last_error": self._last_error,
            "active_group": self.db.get_active_project_group().get("slug", "hypit"),
            "polled_bots": polled,
            "command_room_chat_id": self.db.get_setting("beeper_demo_chat_id", ""),
            "github_feed_chat_id": self.db.get_setting("beeper_github_feed_chat_id", ""),
        }

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="beeper-agent-daemon")
        logger.info(
            "BeeperAgentDaemon started (poll=%.1fs, sync=%.1fs, bots=%d)",
            self.poll_interval_sec,
            self.sync_interval_sec,
            len(self._get_polled_rooms()),
        )

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("BeeperAgentDaemon stopped")

    async def sync_bot_avatar(self, project_slug: str, *, update_titles: bool = False) -> dict[str, Any]:
        """Generate and apply crisp avatar icons for a bot's Beeper rooms and Matrix profile."""
        slug = project_slug.strip().lower()
        group = self.db.get_project_group(slug)
        if not group:
            return {"ok": False, "message": f"Unknown bot: {slug}"}
        icon = (group.get("icon") or "🤖").strip() or "🤖"
        name = (group.get("name") or slug).strip()
        avatar_dir = self.db.db_path.parent / "avatars"
        main_png = generate_bot_avatar(slug, icon, avatar_dir, variant="main")
        gh_png = generate_bot_avatar(slug, icon, avatar_dir, variant="github")

        demo_cid = (group.get("demo_chat_id") or "").strip()
        gh_cid = (group.get("github_feed_chat_id") or "").strip()
        demo_res = await self.beeper.set_room_avatar(demo_cid, str(main_png)) if demo_cid else {"ok": False}
        gh_res = await self.beeper.set_room_avatar(gh_cid, str(gh_png)) if gh_cid else {"ok": False}
        if update_titles:
            if demo_cid:
                await self.beeper.update_room_title(demo_cid, f"{icon} {name}")
            if gh_cid:
                await self.beeper.update_room_title(gh_cid, f"{icon} {name} · GitHub")

        matrix_res: dict[str, Any] = {"skipped": True}
        if self.matrix_bot.is_configured(slug):
            await self.matrix_bot.set_display_name(slug, f"{icon} {name}")
            matrix_res = await self.matrix_bot.set_avatar_from_file(slug, main_png)

        return {
            "ok": True,
            "project_slug": slug,
            "icon": icon,
            "main_avatar": str(main_png),
            "github_avatar": str(gh_png),
            "demo_room": demo_res,
            "github_room": gh_res,
            "matrix": matrix_res,
        }

    async def sync_all_bot_avatars(self, *, update_titles: bool = False) -> dict[str, Any]:
        """Ensure every configured bot has a distinct visual avatar icon in Beeper & Matrix."""
        results: dict[str, Any] = {}
        for g in self.db.list_project_groups():
            slug = g["slug"]
            try:
                results[slug] = await self.sync_bot_avatar(slug, update_titles=update_titles)
            except Exception as exc:
                results[slug] = {"ok": False, "message": str(exc)}
        return {"ok": True, "results": results}

    async def _loop(self) -> None:
        await self._seed_watermarks_if_needed()
        try:
            await self.sync_all_bot_avatars()
        except Exception as av_exc:
            logger.debug("Initial bot avatar sync skipped: %s", av_exc)
        # Defer first background auto-sync by sync_interval_sec so cleared bots stay clean until synced or interval elapses
        self._last_sync_mono = asyncio.get_running_loop().time()
        while self._running:
            try:
                await self.poll_command_room_once()
                try:
                    await self.sync_live_command_palettes_once()
                except Exception as pal_exc:
                    logger.debug("Live command palette sync error: %s", pal_exc)
                now_mono = asyncio.get_running_loop().time()
                if (now_mono - self._last_sync_mono) >= self.sync_interval_sec:
                    await self.run_sync_cycle_once()
                    self._last_sync_mono = now_mono
                self._last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("BeeperAgentDaemon loop error: %s", exc)
            await asyncio.sleep(self.poll_interval_sec)

    async def _seed_watermarks_if_needed(self) -> None:
        for room in self._get_polled_rooms():
            await self._seed_room_watermark(room["chat_id"])

    async def _seed_room_watermark(self, chat_id: str, *, force: bool = False) -> str:
        if not chat_id:
            return ""
        wm_key = f"agent_watermark_{chat_id}"
        if not force and self.db.get_setting(wm_key, "").strip():
            return self.db.get_setting(wm_key, "").strip()
        msgs = await self.beeper.fetch_chat_messages(chat_id, limit=5)
        if msgs:
            latest_sort = str(msgs[0].get("sortKey") or msgs[0].get("id") or "")
            if latest_sort:
                self.db.set_setting(wm_key, latest_sort)
                return latest_sort
        if force:
            self.db.set_setting(wm_key, "")
        return ""

    async def _handle_room_message_streaming(
        self, pslug: str, chat_id: str, user_msg_id: str, clean_cmd: str
    ) -> bool:
        """Process a Beeper room message with Codex-style live animation, CoT trace, and streaming edits."""
        group = self.db.get_project_group(pslug) or self.db.get_active_project_group()
        icon = (group.get("icon") or "🤖").strip() or "🤖"
        group_name = group.get("name") or pslug
        is_matrix = self.matrix_bot.is_configured(pslug)

        await self._clear_ephemeral_palette(chat_id)
        if user_msg_id:
            await self._react_room_message(pslug, chat_id, user_msg_id, "👀")
        await self._set_typing(pslug, chat_id, True)

        bubble_id = ""
        bubble_transport = "matrix" if is_matrix else "beeper"
        step_text = ""
        thought_parts: list[str] = []
        content_parts: list[str] = []
        frame_idx = 0
        last_edit_mono = 0.0
        edit_lock = asyncio.Lock()
        stream_active = True
        spinner_task: asyncio.Task[None] | None = None

        async def _ensure_or_update_bubble(*, force: bool = False) -> None:
            nonlocal bubble_id, bubble_transport, frame_idx, last_edit_mono
            now_mono = asyncio.get_running_loop().time()
            if not force and bubble_id and (now_mono - last_edit_mono) < 0.65:
                return
            async with edit_lock:
                if not stream_active:
                    return
                frame_idx += 1
                rendered = self._format_live_bubble(
                    icon,
                    group_name,
                    step=step_text,
                    thought="".join(thought_parts),
                    content="".join(content_parts),
                    done=False,
                    frame_idx=frame_idx,
                    is_matrix=(bubble_transport == "matrix") if bubble_id else is_matrix,
                )
                if not bubble_id:
                    sres = await self._send_room_message(pslug, chat_id, rendered)
                    if sres.get("ok"):
                        bubble_transport = str(sres.get("transport") or "beeper")
                        mid = str(sres.get("message_id") or "")
                        if bubble_transport == "beeper" and mid:
                            mid = await self.beeper.resolve_message_id(chat_id, mid, retries=3, delay_sec=0.15)
                        bubble_id = mid
                        last_edit_mono = asyncio.get_running_loop().time()
                else:
                    eres = await self._edit_room_message(
                        pslug, chat_id, bubble_id, rendered, bubble_transport
                    )
                    if eres.get("ok") and eres.get("message_id"):
                        bubble_id = str(eres["message_id"])
                    last_edit_mono = asyncio.get_running_loop().time()

        async def _spinner_ticker() -> None:
            try:
                while stream_active:
                    await asyncio.sleep(0.85)
                    if not stream_active:
                        break
                    if bubble_id:
                        await _ensure_or_update_bubble(force=False)
            except asyncio.CancelledError:
                pass

        handled = False
        final_reply = ""
        final_thought = ""
        try:
            async for event in self.stream_execute_chat_command(
                clean_cmd, project_slug=pslug, chat_id=chat_id
            ):
                etype = event.get("type")
                if etype == "step":
                    step_text = str(event.get("text") or "").strip()
                    await _ensure_or_update_bubble(force=True)
                    if spinner_task is None and bubble_id:
                        spinner_task = asyncio.create_task(_spinner_ticker())
                elif etype == "thought_delta":
                    thought_parts.append(str(event.get("text") or ""))
                    await _ensure_or_update_bubble(force=not bubble_id)
                elif etype == "content_delta":
                    content_parts.append(str(event.get("text") or ""))
                    if bubble_id:
                        await _ensure_or_update_bubble(force=False)
                elif etype == "done":
                    final_reply = str(event.get("reply") or "".join(content_parts)).strip()
                    final_thought = str(event.get("thought") or "".join(thought_parts)).strip()
                    handled = bool(event.get("handled", True))
                    break

            stream_active = False
            if spinner_task and not spinner_task.done():
                spinner_task.cancel()
                try:
                    await spinner_task
                except asyncio.CancelledError:
                    pass

            if final_reply:
                final_md = self._format_live_bubble(
                    icon,
                    group_name,
                    thought=final_thought,
                    content=final_reply,
                    done=True,
                    is_matrix=(bubble_transport == "matrix") if bubble_id else is_matrix,
                )
                async with edit_lock:
                    if bubble_id:
                        eres = await self._edit_room_message(
                            pslug, chat_id, bubble_id, final_md, bubble_transport
                        )
                        if not eres.get("ok"):
                            await self._send_room_message(pslug, chat_id, final_md)
                    else:
                        await self._send_room_message(pslug, chat_id, final_md)
                handled = True
            elif bubble_id:
                await self._delete_room_message(pslug, chat_id, bubble_id, bubble_transport)
        finally:
            stream_active = False
            if spinner_task and not spinner_task.done():
                spinner_task.cancel()
                try:
                    await spinner_task
                except asyncio.CancelledError:
                    pass
            await self._set_typing(pslug, chat_id, False)
            if user_msg_id:
                await self._unreact_room_message(chat_id, user_msg_id, "👀")
        return handled

    async def poll_command_room_once(self) -> dict[str, Any]:
        """Poll all configured bot Command Rooms in Beeper for new founder commands."""
        self._last_poll_at = utcnow_iso()
        rooms = self._get_polled_rooms()
        if not rooms:
            return {"ok": False, "handled": 0, "reason": "no_command_room"}

        bot_matrix_ids = self._get_bot_matrix_user_ids()
        total_handled = 0
        per_room: dict[str, Any] = {}
        for room in rooms:
            chat_id = room["chat_id"]
            pslug = room["project_slug"]
            wm_key = f"agent_watermark_{chat_id}"
            last_wm = self.db.get_setting(wm_key, "").strip()

            msgs = await self.beeper.fetch_chat_messages(chat_id, limit=15)
            if not msgs:
                per_room[pslug] = {"handled": 0, "watermark": last_wm}
                continue

            # Seed watermark on newly created room if none exists yet
            if not last_wm:
                latest_sort = str(msgs[0].get("sortKey") or msgs[0].get("id") or "")
                latest_sender = str(msgs[0].get("senderID") or "").strip().lower()
                # If the latest message is a bot welcome/Matrix-bot message, mark watermark and skip replaying history
                if (
                    (latest_sender and latest_sender in bot_matrix_ids)
                    or is_bot_generated_message(str(msgs[0].get("text") or ""))
                ):
                    if latest_sort:
                        self.db.set_setting(wm_key, latest_sort)
                    per_room[pslug] = {"handled": 0, "watermark": latest_sort}
                    continue

            ordered = list(reversed(msgs))
            new_wm = last_wm
            handled = 0

            for m in ordered:
                sort_key = str(m.get("sortKey") or m.get("id") or "")
                if not sort_key:
                    continue
                if last_wm and sort_key <= last_wm:
                    continue
                new_wm = sort_key

                sender_id = str(m.get("senderID") or "").strip().lower()
                if sender_id and sender_id in bot_matrix_ids:
                    continue

                raw_text = str(m.get("text") or "")
                if is_bot_generated_message(raw_text):
                    continue

                clean_cmd = _strip_html(raw_text)
                if not clean_cmd:
                    continue

                msg_id = str(m.get("id") or "")
                did_handle = await self._handle_room_message_streaming(pslug, chat_id, msg_id, clean_cmd)
                if did_handle:
                    handled += 1
                    total_handled += 1
                    self._commands_handled += 1

            if new_wm and new_wm != last_wm:
                self.db.set_setting(wm_key, new_wm)
            per_room[pslug] = {"handled": handled, "watermark": new_wm}

        return {"ok": True, "handled": total_handled, "rooms": per_room}

    async def run_sync_cycle_once(self, project_slug: str | None = None) -> dict[str, Any]:
        """Run one autonomous sync of monitored sources + push new GitHub signals to Beeper."""
        self._last_sync_at = utcnow_iso()
        sync_res = await self.engine.sync_monitored_sources(project_slug=project_slug)
        gh_push = sync_res.get("beeper_github_feed") or sync_res.get("beeper_github_feeds")
        self._sync_cycles += 1
        return {"ok": True, "sync": sync_res, "github_push": gh_push}

    def _list_monitored_sources(self, project_slug: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if project_slug:
                rows = conn.execute(
                    "SELECT * FROM monitored_sources WHERE enabled = 1 AND project_slug = ? ORDER BY id ASC",
                    (project_slug.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM monitored_sources WHERE enabled = 1 ORDER BY id ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
            out.append(d)
        return out

    @staticmethod
    def build_welcome_guide(
        group_name: str,
        slug: str,
        tag: str,
        llm_label: str = "agent_01 / gpt-4.1-mini",
        icon: str = "🤖",
    ) -> str:
        ic = (icon or "🤖").strip() or "🤖"
        return f"{BOT_ZERO_WIDTH_MARKER}{ic} **{group_name}** ready (`{tag}` · `{llm_label}` · quiet mode). Type `/` or `/help` for commands, or chat freely."

    def _build_help_text(self, group_name: str, *, prefix: str = "/", topic: str = "") -> str:
        p = "\\" if prefix == "\\" else "/"
        sub = topic.strip().lstrip("/\\").lower()
        if sub:
            if sub in SLASH_COMMANDS:
                meta = SLASH_COMMANDS[sub]
                freeform_tip = (
                    f"\n- _Freeform CoT_: append any question after `{p}{sub}` (e.g. `{p}{sub} what needs attention first?`)."
                    if meta.get("freeform")
                    else ""
                )
                return f"🤖 **[{group_name}] Help · `{p}{sub}`**\n- `{p}{meta['usage']}` — {meta['desc']}{freeform_tip}"
            close = difflib.get_close_matches(sub, list(SLASH_COMMANDS.keys()), n=3, cutoff=0.45)
            hint = (" Did you mean: " + ", ".join(f"`{p}{c}`" for c in close) + "?") if close else ""
            return f"🤖 No help entry for `{p}{sub}`.{hint}\n" + self._build_help_text(group_name, prefix=p)

        _, _, model = self.engine.llm.get_config()
        provider = self.engine.llm.get_provider_name()
        return (
            f"🤖 **[{group_name}]** (`{provider}` · `{model}`)\n"
            f"- **Browse** _(append any question for CoT)_: `{p}status` · `{p}briefing` · `{p}repos` · `{p}prs [n]` · `{p}issues [n]` · `{p}topics` · `{p}topic <id>` · `{p}search <kw>`\n"
            f"- **Manage**: `{p}sync [all]` · `{p}notify on|off` · `{p}sources` · `{p}watch <type> <target>` · `{p}unwatch <id>`\n"
            f"- **Actions**: `{p}draft <id> [adopt|snooze|decline] [discord|x|github]` · `{p}snooze <id>` · `{p}resolve <id>` · `{p}rules` · `{p}rule <text>` · `{p}clear`\n"
            f"- **Bots & Identity**: `{p}bots` · `{p}newbot <slug> <type> <target>` · `{p}matrix [status|bind|test|invite|unbind]` · `{p}icon <emoji>` · `{p}persona` · `{p}help <cmd>`\n"
            f"- _Live Palette_: typing `{p}` in Beeper pops up matching commands automatically (or use `./chat.sh` for Tab autocomplete)."
        )

    async def clear_project_and_rooms(
        self, project_slug: str, *, clear_beeper: bool = True, post_welcome: bool = True
    ) -> dict[str, Any]:
        slug = project_slug.strip().lower()
        group = self.db.get_project_group(slug)
        if not group:
            raise ValueError(f"未找到项目组: {slug}")

        db_res = self.db.clear_project_history(slug)
        room_results: dict[str, Any] = {}
        if clear_beeper:
            for key, cid in (
                ("command_room", (group.get("demo_chat_id") or "").strip()),
                ("github_feed_room", (group.get("github_feed_chat_id") or "").strip()),
            ):
                if cid:
                    await self._clear_ephemeral_palette(cid)
                    room_results[key] = await self.beeper.clear_room_messages(cid)
                    self.db.set_setting(f"agent_watermark_{cid}", "")

        welcome_res: dict[str, Any] | None = None
        demo_cid = (group.get("demo_chat_id") or "").strip()
        if post_welcome and demo_cid:
            _, _, model = self.engine.llm.get_config()
            provider = self.engine.llm.get_provider_name()
            welcome_msg = self.build_welcome_guide(
                group["name"],
                slug,
                group.get("beeper_tag") or f"u.{slug}",
                f"{provider} / {model}",
                icon=group.get("icon") or "🤖",
            )
            welcome_res = await self._send_room_message(slug, demo_cid, welcome_msg)
            await self._seed_room_watermark(demo_cid, force=True)

        return {
            "ok": True,
            "project_slug": slug,
            "db_cleared": db_res,
            "beeper_rooms_cleared": room_results,
            "welcome_posted": bool(welcome_res and welcome_res.get("ok")),
        }

    def _build_sources_text(self, slug: str, group_name: str) -> str:
        sources = self._list_monitored_sources(project_slug=slug)
        if not sources:
            return f"🤖 `[{group_name}]` 当前暂无启用的监控源，使用 `/watch github owner/repo` 或 `/watch github_user username` 添加。"
        lines = [f"🤖 **`[{group_name}]` 已启用的监控源（共 {len(sources)} 个）：**"]
        for s in sources:
            meta = s.get("metadata") or {}
            extra_parts: list[str] = []
            if s["source_type"] == "github_user" and meta.get("total_repos"):
                extra_parts.append(
                    f"{meta['total_repos']} 仓库 · {meta.get('total_stars', 0):,}★ · {meta.get('total_open_matches', 0)} Open"
                )
            if s["source_type"] == "x_handle" and meta.get("followers"):
                extra_parts.append(f"{meta['followers']} followers")
            if s["source_type"] == "discord_server" and meta.get("member_count"):
                extra_parts.append(
                    f"{meta['member_count']} 成员 / {meta.get('online_count', '?')} 在线"
                )
            if s.get("last_synced_at"):
                extra_parts.append(f"最近同步 {s['last_synced_at']}")
            extra = f"（{' · '.join(extra_parts)}）" if extra_parts else ""
            lines.append(
                f"- **#{s['id']}** `{s['source_type']}` `{s['identifier']}` — {s['display_name']}{extra}"
            )
        return "\n".join(lines)

    async def _build_repos_text(self, slug: str, group_name: str) -> str:
        sources = self._list_monitored_sources(project_slug=slug)
        gh_users = [s for s in sources if s["source_type"] == "github_user"]
        gh_repos = [s for s in sources if s["source_type"] == "github_repo"]
        if not gh_users and not gh_repos:
            return f"🤖 `[{group_name}]` no GitHub sources yet. Try `/watch github_user <username>`."
        lines = [f"🤖 **[{group_name}] GitHub Repos**"]
        for us in gh_users:
            ov = await self.engine.github.fetch_user_repos_overview(us["identifier"])
            lines.append(
                f"- **@{ov['username']}**: {ov['total_repos']} repos ({ov['non_fork_repos']} original) · {ov['total_stars']:,}★ · {ov['open_issues_sum']} open"
            )
            for r in ov["top_repos"][:8]:
                lang = f" · {r['language']}" if r.get("language") else ""
                lines.append(
                    f"  - `{r['name']}` ({r['stars']:,}★ · {r['open_issues']} open{lang}) — {r['html_url']}"
                )
        for rs in gh_repos:
            meta = rs.get("metadata") or {}
            stars_txt = f" ({meta['stars']:,}★)" if meta.get("stars") else ""
            lines.append(f"- `{rs['identifier']}`{stars_txt} — {rs.get('url') or 'https://github.com/' + rs['identifier']}")
        return "\n".join(lines)

    async def _build_status_text(self, slug: str, group_name: str, group: dict[str, Any]) -> str:
        bp = await self.beeper.get_status()
        sources = self._list_monitored_sources(project_slug=slug)
        briefing = self.engine.get_daily_briefing(project_slug=slug)
        st = self.get_status()
        api_key, _base_url, model = self.engine.llm.get_config()
        provider = self.engine.llm.get_provider_name()
        notify_val = self.db.get_setting(
            f"beeper_notify_{slug}", self.db.get_setting("beeper_github_auto_push", "false")
        ).lower()
        notify_state = "ON" if notify_val in ("true", "1", "yes", "on") else "OFF"
        creds = self.matrix_bot.get_credentials(slug)
        if self.matrix_bot.is_configured(slug):
            transport_txt = f"Matrix (`{creds['user_id']}`) · **LEFT-side replies**"
        else:
            transport_txt = "Beeper local (use `/matrix bind` for separate LEFT-side identity)"
        return (
            f"🤖 **[{group_name}]** (`{group['beeper_tag']}`)\n"
            f"- LLM: `{provider}` / `{model}` ({'live' if api_key else 'fallback'}) · Notify: **{notify_state}**\n"
            f"- Identity: {transport_txt}\n"
            f"- Beeper: {'online' if bp.get('authenticated') else 'offline'} (v{bp.get('version', '?')}) · Bots: {len(st['polled_bots'])}\n"
            f"- Signals: {briefing['scanned_total']} scanned · {briefing['active_topics_count']} topics · {briefing['noise_blocked']} noise · {len(sources)} sources"
        )

    def _build_briefing_context(self, slug: str, group_name: str) -> str:
        briefing = self.engine.get_daily_briefing(project_slug=slug)
        lines = [
            f"[{group_name}] Daily Briefing Snapshot",
            f"- Scanned: {briefing['scanned_total']} | Active Topics: {briefing['active_topics_count']} | Noise Blocked: {briefing['noise_blocked']} | FAQ: {briefing['support_faq_count']}",
        ]
        for t in (briefing.get("top_topics") or [])[:8]:
            dims = t.get("dimensions") or {}
            reach = (dims.get("independent_reach") or {}).get("value", "")
            lines.append(f"- Topic #{t['id']} [{t['module']}] {t['title']} ({reach}): {t.get('summary', '')[:160]}")
        return "\n".join(lines)

    def _build_topics_text(self, slug: str, group_name: str, st_filter: str = "active") -> str:
        topics = self.engine.list_topics(status=st_filter, sort_by="recent", project_slug=slug)[:10]
        if not topics:
            return f"🤖 `[{group_name}]` 当前暂无 `{st_filter}` 议题，发送 `/sync` 拉取最新信号。"
        lines = [f"🤖 **`[{group_name}]` 议题列表（`{st_filter}` · 客观 7 维，无黑盒打分）：**"]
        for t in topics:
            dims = t.get("dimensions") or {}
            reach = (dims.get("independent_reach") or {}).get("value", "")
            lines.append(f"- **#{t['id']}** `{t['module']}` [{t['status']}] {t['title']} — {reach}")
        lines.append("\n> 发送 `/topic <id>` 查看 7 维详情，或 `/draft <id> adopt github` 生成回复草稿写入草稿箱。")
        return "\n".join(lines)

    def _build_topic_detail_text(self, slug: str, tid: int) -> tuple[bool, str]:
        topics = self.engine.list_topics(status="all", project_slug=slug)
        found = next((t for t in topics if int(t["id"]) == tid), None)
        if not found:
            all_topics = self.engine.list_topics(status="all")
            found = next((t for t in all_topics if int(t["id"]) == tid), None)
        if not found:
            return False, f"🤖 未找到议题 #{tid}，发送 `/topics` 查看当前议题列表。"
        dims = found.get("dimensions") or {}
        lines = [
            f"🤖 **议题 #{found['id']}｜{found['title']}**（`{found['module']}` · 状态 `{found['status']}`）",
            f"- 摘要：{found['summary'][:220]}",
            "**7 项客观维度（零黑盒打分）：**",
        ]
        for _k, dim in dims.items():
            if isinstance(dim, dict):
                lines.append(f"- **{dim.get('label', _k)}**：{dim.get('value', '')}")
        msgs = found.get("messages") or []
        if msgs:
            lines.append("**关联原话与链接：**")
            for m in msgs[:4]:
                url_part = f" · {m['url']}" if m.get("url") else ""
                lines.append(
                    f"- [{m['source_type']}] **{m['author_display']}**：{(m.get('title') or m.get('original_content', ''))[:90]}{url_part}"
                )
        lines.append(f"\n> 可执行：`/draft {tid} adopt github` · `/snooze {tid}` · `/resolve {tid}`")
        return True, "\n".join(lines)

    def _build_prs_or_issues_text(self, slug: str, group_name: str, kind: str, lim: int = 8) -> str:
        stype = "github_pr" if kind == "prs" else "github_issue"
        label = "Open PR" if kind == "prs" else "Open Issue"
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, author_display, channel_name, url, triage_pool, triage_reason, metadata_json, created_at
                FROM raw_messages
                WHERE project_slug = ? AND source_type = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (slug, stype, lim),
            ).fetchall()
        if not rows:
            return f"🤖 `[{group_name}]` no {label}s yet — run `/sync`."
        lines = [f"🤖 **[{group_name}] {label}s ({len(rows)})**"]
        for r in rows:
            meta = json.loads(r["metadata_json"] or "{}")
            extra = ""
            if kind == "prs":
                fp = f"+{meta.get('additions', 0)}/-{meta.get('deletions', 0)}"
                if meta.get("has_tests"):
                    fp += " ✅tests"
                if meta.get("suspected_ai_slop"):
                    fp += " ⚠️slop"
                extra = f" (`{fp}`)"
            lines.append(f"- **#{r['id']}** {r['title']}{extra} — @{r['author_display']} · {r['url']}")
        return "\n".join(lines)

    def _build_rules_text(self) -> str:
        rules = self.engine.memory.list_rules(include_history=False)
        if not rules:
            return "🤖 当前暂无生效规则，使用 `/rule <规则描述>` 添加。"
        lines = ["🤖 **当前生效的 Procedural Memory 过滤规则（支持随时回滚）：**"]
        for r in rules[:12]:
            kws = ", ".join(r.get("pattern_keywords") or [])
            lines.append(f"- **#{r['id']} v{r['version']}** `[{r['rule_type']}]` {r['title']}（词: `{kws}`）")
        return "\n".join(lines)

    def _build_bots_text(self, slug: str) -> str:
        groups = self.db.list_project_groups()
        lines = ["🤖 **当前运行中的 Beeper Multi-Bot 集群：**"]
        for g in groups:
            srcs = self._list_monitored_sources(project_slug=g["slug"])
            room_ok = "✅ 房间已连" if g.get("demo_chat_id") else "⏳ 未建房间"
            if g.get("matrix_configured"):
                id_txt = f"Matrix `{g.get('matrix_user_id')}` · left"
            else:
                id_txt = "Beeper local"
            here = " 👈 当前房间" if g["slug"] == slug else ""
            lines.append(
                f"- **`{g['slug']}`**（{g.get('icon') or '🤖'} {g['name']} · 标签 `{g['beeper_tag']}` · {len(srcs)} 源 · {room_ok} · {id_txt}）{here}"
            )
        lines.append("\n> 💡 发送 `/newbot <slug> <github|github_user|x|discord> <目标>` 可随时孵化新 Bot；`/matrix bind` 可为单个 Bot 绑定独立 Matrix 左侧身份。")
        return "\n".join(lines)

    async def _handle_matrix_command(
        self, slug: str, group_name: str, group: dict[str, Any], args: str, chat_id: str | None = None
    ) -> str:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else "status"

        if sub == "status":
            creds = self.matrix_bot.get_credentials(slug)
            if self.matrix_bot.is_configured(slug):
                return (
                    f"🤖 **[{group_name}] Matrix Identity: ACTIVE (LEFT-side replies)**\n"
                    f"- Homeserver: `{creds['homeserver']}`\n"
                    f"- Bot User ID: `{creds['user_id']}`\n"
                    f"- Access Token: configured (masked)\n"
                    f"- Actions: `/matrix test` · `/matrix invite` · `/matrix unbind`"
                )
            return (
                f"🤖 **[{group_name}] Matrix Identity: NOT CONFIGURED** (currently replying via Beeper Local API).\n"
                f"- Bind a dedicated Matrix bot account so `{group_name}` replies on the **LEFT** with its own name & avatar:\n"
                f"  `/matrix bind https://matrix.org @my_{slug.replace('-', '_')}_bot:matrix.org <access_token>`\n"
                f"- Or set `MATRIX_HOMESERVER`, `MATRIX_BOT_{slug.upper().replace('-', '_')}_USER_ID`, and `MATRIX_BOT_{slug.upper().replace('-', '_')}_ACCESS_TOKEN` in `.env`."
            )

        if sub in ("unbind", "clear", "reset"):
            self.db.update_project_group(slug, matrix_homeserver="", matrix_user_id="", matrix_access_token="")
            return f"🤖 Cleared Matrix bot identity for **[{group_name}]**. Reverted to Beeper Local API."

        if sub == "bind":
            if len(parts) < 4:
                return "🤖 Usage: `/matrix bind <homeserver_url> <@bot:domain> <access_token>` (e.g. `/matrix bind https://matrix.org @hypit_bot:matrix.org syt_...`)"
            homeserver = parts[1].strip().rstrip("/")
            if not homeserver.startswith("http"):
                homeserver = f"https://{homeserver}"
            user_id = parts[2].strip()
            token = parts[3].strip()
            self.db.update_project_group(
                slug,
                matrix_homeserver=homeserver,
                matrix_user_id=user_id,
                matrix_access_token=token,
            )
            verify = await self.matrix_bot.verify_identity(slug)
            if not verify.get("ok"):
                return (
                    f"🤖 Saved Matrix credentials for **[{group_name}]** (`{user_id}` on `{homeserver}`), "
                    f"but verification failed: {verify.get('message', 'unknown error')}. "
                    f"Check token/homeserver or run `/matrix unbind`."
                )
            # Best-effort display name, avatar & join sync
            ic = (group.get("icon") or "🤖").strip()
            await self.matrix_bot.set_display_name(slug, f"{ic} {group_name}")
            try:
                main_png = generate_bot_avatar(slug, ic, self.db.db_path.parent / "avatars", variant="main")
                await self.matrix_bot.set_avatar_from_file(slug, main_png)
            except Exception:
                pass
            target_room = chat_id or (group.get("demo_chat_id") or "").strip()
            join_note = ""
            if target_room:
                jres = await self.matrix_bot.join_room(slug, target_room)
                if jres.get("ok"):
                    join_note = "\n- Room Join: ✅ joined this Beeper room — future replies will appear on the **LEFT**!"
                else:
                    join_note = (
                        f"\n- Room Join: pending (`{jres.get('message', '')}`). "
                        f"Invite `{verify.get('user_id', user_id)}` in Beeper Desktop room settings, then run `/matrix invite`."
                    )
            return (
                f"🤖 **[{group_name}] Matrix identity bound & verified!**\n"
                f"- User ID: `{verify.get('user_id', user_id)}`\n"
                f"- Homeserver: `{homeserver}`{join_note}"
            )

        if sub == "test":
            if not self.matrix_bot.is_configured(slug):
                return "🤖 Matrix bot identity not configured yet. Run `/matrix bind <homeserver> <@bot:domain> <token>` first."
            verify = await self.matrix_bot.verify_identity(slug)
            if not verify.get("ok"):
                return f"🤖 Matrix verification failed: {verify.get('message', 'unknown error')}"
            target_room = chat_id or (group.get("demo_chat_id") or "").strip()
            if target_room:
                sres = await self.matrix_bot.send_message(
                    slug, target_room, f"{group.get('icon') or '🤖'} **{group_name}** Matrix identity test OK (`{verify.get('user_id')}`)."
                )
                if sres.get("ok"):
                    return ""
                return f"🤖 Verified `{verify.get('user_id')}`, but sending into room failed: {sres.get('message', '')}. Invite the bot in Beeper Desktop first."
            return f"🤖 Matrix identity verified: `{verify.get('user_id')}` on `{verify.get('homeserver')}`."

        if sub == "invite":
            if not self.matrix_bot.is_configured(slug):
                return "🤖 Matrix bot identity not configured yet. Run `/matrix bind <homeserver> <@bot:domain> <token>` first."
            creds = self.matrix_bot.get_credentials(slug)
            uid = creds["user_id"]
            rooms_to_join = [r for r in (chat_id, group.get("demo_chat_id"), group.get("github_feed_chat_id")) if r]
            seen_r: list[str] = []
            for r in rooms_to_join:
                if r not in seen_r:
                    seen_r.append(r)
            lines = [f"🤖 **[{group_name}] Matrix Room Invite/Join (`{uid}`)**"]
            for rid in seen_r:
                inv = await self.beeper.invite_matrix_user(rid, uid)
                jn = await self.matrix_bot.join_room(slug, rid)
                if jn.get("ok"):
                    lines.append(f"- `{rid[:20]}…`: ✅ joined")
                else:
                    lines.append(f"- `{rid[:20]}…`: ⚠️ {inv.get('message') or jn.get('message')}")
            return "\n".join(lines)

        return "🤖 Usage: `/matrix [status|bind <homeserver> <@bot:domain> <token>|test|invite|unbind]`"

    async def stream_execute_chat_command(
        self, text: str, *, project_slug: str | None = None, chat_id: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a slash command or freeform query, yielding Codex-style step/CoT/content_delta/done events."""
        cmd = text.strip()
        used_backslash = cmd.startswith("\\")
        if used_backslash:
            cmd = "/" + cmd[1:].lstrip()
        prefix = "\\" if used_backslash else "/"
        low = cmd.lower()
        group = (
            self.db.get_project_group(project_slug)
            if project_slug
            else (self.db.get_project_group_by_chat_id(chat_id) if chat_id else None)
        ) or self.db.get_active_project_group()
        slug = group["slug"]
        group_name = group["name"]
        ic = group.get("icon") or "🤖"

        async def _stream_with_context(
            question: str, extra_context: str, step_label: str
        ) -> AsyncIterator[dict[str, Any]]:
            async for ev in self.command_room.stream_handle_command(
                question,
                project_slug=slug,
                extra_context=extra_context,
                step_label=step_label,
            ):
                yield ev

        # Bare \, /, \?, /?, or \help [cmd] / /help [cmd]
        if low in ("/", "/?", "/help", "help", "帮助", "命令", "指令"):
            yield {"type": "done", "reply": self._build_help_text(group_name, prefix=prefix), "thought": ""}
            return
        help_topic_match = re.match(r"^/(?:help|\?)\s+(\S+)$", cmd, flags=re.IGNORECASE)
        if help_topic_match:
            yield {"type": "done", "reply": self._build_help_text(group_name, prefix=prefix, topic=help_topic_match.group(1)), "thought": ""}
            return

        # /matrix [status|bind|test|invite|unbind]
        matrix_match = re.match(r"^/matrix(?:\s+(.*))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if matrix_match:
            args = (matrix_match.group(1) or "").strip()
            if args.lower().startswith("bind") or args.lower() in ("test", "invite"):
                yield {"type": "step", "text": "Contacting Matrix homeserver…"}
            reply = await self._handle_matrix_command(slug, group_name, group, args, chat_id=chat_id)
            yield {"type": "done", "reply": reply, "thought": "", "handled": True}
            return

        # /icon <emoji>
        icon_match = re.match(r"^/icon(?:\s+(\S+))?$", cmd, flags=re.IGNORECASE)
        if icon_match:
            new_icon = (icon_match.group(1) or "").strip()
            if not new_icon:
                reply = f"{BOT_ZERO_WIDTH_MARKER}{ic} Current icon for **{group_name}**. Change with `/icon <emoji>`."
            else:
                self.db.update_project_group(slug, icon=new_icon)
                await self.sync_bot_avatar(slug, update_titles=True)
                reply = f"{BOT_ZERO_WIDTH_MARKER}{new_icon} Updated **{group_name}** icon & room avatar to {new_icon}."
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /persona [instructions|clear]
        persona_match = re.match(r"^/persona(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if persona_match:
            val = (persona_match.group(1) or "").strip()
            if not val:
                cur_p = (group.get("persona") or "").strip() or "(default: autonomous co-founder)"
                reply = f"{BOT_ZERO_WIDTH_MARKER}{ic} **{group_name}** persona: {cur_p}\n- Set with `/persona <instructions>` or reset with `/persona clear`."
            elif val.lower() in ("clear", "reset", "default"):
                self.db.update_project_group(slug, persona="")
                reply = f"{BOT_ZERO_WIDTH_MARKER}{ic} Reset **{group_name}** persona to default autonomous mode."
            else:
                self.db.update_project_group(slug, persona=val)
                reply = f"{BOT_ZERO_WIDTH_MARKER}{ic} Updated **{group_name}** persona:\n> {val}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /notify on|off|status
        notify_match = re.match(r"^/notify(?:\s+(on|off|status))?$", cmd, flags=re.IGNORECASE)
        if notify_match:
            mode = (notify_match.group(1) or "status").lower()
            key = f"beeper_notify_{slug}"
            if mode in ("on", "off"):
                self.db.set_setting(key, "true" if mode == "on" else "false")
                reply = f"🤖 `[{group_name}]` auto-push notifications: **{mode.upper()}**."
            else:
                cur = self.db.get_setting(key, self.db.get_setting("beeper_github_auto_push", "false")).lower()
                state = "ON" if cur in ("true", "1", "yes", "on") else "OFF"
                reply = f"🤖 `[{group_name}]` auto-push notifications: **{state}** (use `/notify on` or `/notify off`)."
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /bots [question] or /group [slug]
        bots_match = re.match(r"^/bots(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        group_match = re.match(r"^/group(?:\s+([a-zA-Z0-9_\-]+))?$", cmd, flags=re.IGNORECASE)
        if bots_match or group_match or low in ("bots", "机器人", "所有bot"):
            if group_match and group_match.group(1):
                target_slug = group_match.group(1)
                try:
                    g = self.db.activate_project_group(target_slug)
                    reply = f"🤖 已将默认活跃项目组切换为 `{g['name']}`（标签 `{g['beeper_tag']}`）。提示：每个 Bot 房间都可独立并发交互。"
                except Exception as exc:
                    reply = f"🤖 切换项目组失败：{exc}"
                yield {"type": "done", "reply": reply, "thought": ""}
                return
            bots_txt = self._build_bots_text(slug)
            trailing_q = (bots_match.group(1) or "").strip() if bots_match else ""
            if trailing_q:
                yield {"type": "step", "text": "Inspecting active bots…"}
                async for ev in _stream_with_context(trailing_q, bots_txt, "Analyzing multi-bot cluster…"):
                    yield ev
                return
            yield {"type": "done", "reply": bots_txt, "thought": ""}
            return

        # /newbot <slug> <kind> <target>
        newbot_match = re.match(r"^/newbot\s+([a-zA-Z0-9_\-]+)\s+(\S+)\s+(.+)$", cmd, flags=re.IGNORECASE)
        if newbot_match:
            yield {"type": "step", "text": "Creating new isolated bot & Beeper rooms…"}
            new_slug = newbot_match.group(1).strip().lower()
            kind = newbot_match.group(2).strip().lower()
            target = newbot_match.group(3).strip()
            try:
                existing = self.db.get_project_group(new_slug)
                if not existing:
                    existing = self.db.create_project_group(
                        slug=new_slug,
                        name=new_slug,
                        description=f"通过 Beeper `/newbot` 创建的独立监控 Bot ({kind}: {target})",
                        query_keywords=f"{new_slug},{target}",
                        activate=False,
                    )
                add_msg = await self._add_monitored_source(new_slug, kind, target)
                tag = existing.get("beeper_tag") or f"u.{new_slug}"
                bot_ic = existing.get("icon") or "🤖"
                avatar_dir = self.db.db_path.parent / "avatars"
                main_png = generate_bot_avatar(new_slug, bot_ic, avatar_dir, variant="main")
                gh_png = generate_bot_avatar(new_slug, bot_ic, avatar_dir, variant="github")
                demo_res = await self.beeper.ensure_dedicated_room(
                    title=f"{bot_ic} {existing['name']}",
                    topic=f"[{existing['name']}] Signal-First Beeper Bot 独立交互指令室。",
                    setting_key=f"beeper_demo_chat_id_{new_slug}",
                    tag=tag,
                    existing_chat_id=existing.get("demo_chat_id", ""),
                    welcome_message=self.build_welcome_guide(existing["name"], new_slug, tag, icon=bot_ic),
                    avatar_path=str(main_png),
                )
                gh_res = await self.beeper.ensure_dedicated_room(
                    title=f"{bot_ic} {existing['name']} · GitHub",
                    topic=f"[{existing['name']}] 专属 GitHub 实时信号推送流。",
                    setting_key=f"beeper_github_feed_chat_id_{new_slug}",
                    tag=tag,
                    existing_chat_id=existing.get("github_feed_chat_id", ""),
                    avatar_path=str(gh_png),
                )
                self.db.update_project_group_rooms(
                    new_slug,
                    demo_chat_id=demo_res.get("chat_id") if demo_res.get("ok") else None,
                    github_feed_chat_id=gh_res.get("chat_id") if gh_res.get("ok") else None,
                )
                if demo_res.get("chat_id"):
                    await self._seed_room_watermark(demo_res["chat_id"], force=True)
                reply = (
                    f"🤖 **新 Bot `[{existing['name']}]` 已创建并接入实时监听！**\n"
                    f"- 监控源：{add_msg}\n"
                    f"- Beeper 标签：`{tag}`\n"
                    f"- 指令室：`{existing['name']}`（{'已就绪' if demo_res.get('ok') else '待创建'}）\n"
                    f"- GitHub 频道：`{existing['name']} · GitHub`（{'已就绪' if gh_res.get('ok') else '待创建'}）\n"
                    f"- 独立左侧身份：进入新房间发送 `/matrix bind <homeserver> <@bot:domain> <token>`"
                )
            except Exception as exc:
                reply = f"🤖 创建新 Bot 失败：{exc}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /sources [question]
        sources_match = re.match(r"^/sources(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if sources_match or low in ("sources", "来源", "数据源"):
            src_txt = self._build_sources_text(slug, group_name)
            trailing_q = (sources_match.group(1) or "").strip() if sources_match else ""
            if trailing_q:
                yield {"type": "step", "text": "Loading monitored sources…"}
                async for ev in _stream_with_context(trailing_q, src_txt, "Analyzing monitored sources…"):
                    yield ev
                return
            yield {"type": "done", "reply": src_txt, "thought": ""}
            return

        # /repos [question]
        repos_match = re.match(r"^/repos(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if repos_match or low in ("repos", "仓库", "所有仓库"):
            trailing_q = (repos_match.group(1) or "").strip() if repos_match else ""
            yield {"type": "step", "text": "Fetching live GitHub repos…"}
            repos_txt = await self._build_repos_text(slug, group_name)
            if trailing_q:
                async for ev in _stream_with_context(trailing_q, repos_txt, "Reasoning over live GitHub repos…"):
                    yield ev
                return
            yield {"type": "done", "reply": repos_txt, "thought": ""}
            return

        # /watch <kind> <target>
        watch_match = re.match(r"^/watch\s+(\S+)\s+(.+)$", cmd, flags=re.IGNORECASE)
        if watch_match:
            kind = watch_match.group(1).strip().lower()
            target = watch_match.group(2).strip()
            reply = await self._add_monitored_source(slug, kind, target)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /unwatch <id_or_identifier>
        unwatch_match = re.match(r"^/unwatch\s+#?(\S+)$", cmd, flags=re.IGNORECASE)
        if unwatch_match:
            token = unwatch_match.group(1).strip()
            with self.db.connect() as conn:
                if token.isdigit():
                    row = conn.execute(
                        "SELECT id, source_type, identifier FROM monitored_sources WHERE id = ?",
                        (int(token),),
                    ).fetchone()
                else:
                    clean = normalize_x_handle(token)
                    row = conn.execute(
                        "SELECT id, source_type, identifier FROM monitored_sources WHERE project_slug = ? AND (identifier = ? OR identifier = ?)",
                        (slug, token, clean),
                    ).fetchone()
                if not row:
                    reply = f"🤖 未找到监控源 `{token}`，发送 `/sources` 查看编号。"
                else:
                    conn.execute("DELETE FROM monitored_sources WHERE id = ?", (row["id"],))
                    reply = f"🤖 已移除监控源 **#{row['id']}**（`{row['source_type']}` `{row['identifier']}`）。"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /status [question]
        status_match = re.match(r"^/status(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if status_match or low in ("status", "状态"):
            trailing_q = (status_match.group(1) or "").strip() if status_match else ""
            status_txt = await self._build_status_text(slug, group_name, group)
            if trailing_q:
                yield {"type": "step", "text": "Checking live bot status…"}
                async for ev in _stream_with_context(trailing_q, status_txt, "Analyzing bot status…"):
                    yield ev
                return
            yield {"type": "done", "reply": status_txt, "thought": ""}
            return

        # /sync [all]
        if low in ("/sync", "sync", "同步", "/sync all"):
            sync_all = low.endswith("all")
            yield {"type": "step", "text": f"Syncing {'all bots' if sync_all else group_name}…"}
            res = await self.run_sync_cycle_once(project_slug=None if sync_all else slug)
            sync_info = res.get("sync") or {}
            synced = sync_info.get("synced_sources") or []
            errs = sync_info.get("errors") or []
            lines = [
                f"🤖 **[{'all' if sync_all else group_name}]** synced {len(synced)} source(s) · +{sync_info.get('inserted', 0)} new."
            ]
            for item in synced:
                note = f" ({item['note']})" if item.get("note") else ""
                p_label = f"[{item.get('project_slug', slug)}] " if sync_all else ""
                lines.append(f"- {p_label}`{item['identifier']}`: {item['fetched']} fetched / +{item['inserted']} new{note}")
            for err in errs:
                lines.append(f"- ⚠️ `{err.get('source')}`: {err.get('error')}")
            lines.append("Use `/prs`, `/issues`, `/topics`, or `/briefing` to view.")
            yield {"type": "done", "reply": "\n".join(lines), "thought": ""}
            return

        # /briefing [question]
        briefing_match = re.match(r"^/briefing(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if briefing_match or low in ("briefing", "简报"):
            trailing_q = (briefing_match.group(1) or "").strip() if briefing_match else ""
            if trailing_q:
                yield {"type": "step", "text": "Loading Signal-First daily briefing…"}
                brief_ctx = self._build_briefing_context(slug, group_name)
                async for ev in _stream_with_context(trailing_q, brief_ctx, "Reasoning over daily briefing…"):
                    yield ev
                return
            res = await self.engine.push_briefing_to_beeper_demo(project_slug=slug)
            if res.get("ok"):
                yield {"type": "done", "reply": "", "thought": "", "handled": True}
            else:
                yield {"type": "done", "reply": f"🤖 简报推送失败：{res.get('message', '未知错误')}", "thought": ""}
            return

        # /topics [active|snoozed|all] [question]
        topics_match = re.match(r"^/(?:topics|议题)(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if topics_match or low in ("topics", "议题"):
            rest = (topics_match.group(1) or "").strip() if topics_match else ""
            st_filter = "active"
            trailing_q = ""
            if rest:
                toks = rest.split(None, 1)
                if toks[0].lower() in ("active", "snoozed", "all"):
                    st_filter = toks[0].lower()
                    trailing_q = toks[1].strip() if len(toks) > 1 else ""
                else:
                    trailing_q = rest
            topics_txt = self._build_topics_text(slug, group_name, st_filter=st_filter)
            if trailing_q:
                yield {"type": "step", "text": f"Loading {st_filter} topics…"}
                async for ev in _stream_with_context(trailing_q, topics_txt, "Analyzing clustered topics…"):
                    yield ev
                return
            yield {"type": "done", "reply": topics_txt, "thought": ""}
            return

        # /topic <id> [question]
        topic_detail_match = re.match(r"^/topic\s+#?(\d+)(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if topic_detail_match:
            tid = int(topic_detail_match.group(1))
            trailing_q = (topic_detail_match.group(2) or "").strip()
            found_ok, detail_txt = self._build_topic_detail_text(slug, tid)
            if trailing_q and found_ok:
                yield {"type": "step", "text": f"Inspecting topic #{tid}…"}
                async for ev in _stream_with_context(trailing_q, detail_txt, f"Reasoning over topic #{tid}…"):
                    yield ev
                return
            yield {"type": "done", "reply": detail_txt, "thought": ""}
            return

        # /prs [limit] [question] or /issues [limit] [question]
        pr_iss_match = re.match(r"^/(prs|issues)(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if pr_iss_match:
            kind = pr_iss_match.group(1).lower()
            rest = (pr_iss_match.group(2) or "").strip()
            lim = 8
            trailing_q = ""
            if rest:
                toks = rest.split(None, 1)
                if toks[0].isdigit():
                    lim = min(max(int(toks[0]), 1), 20)
                    trailing_q = toks[1].strip() if len(toks) > 1 else ""
                else:
                    lim = 15
                    trailing_q = rest
            items_txt = self._build_prs_or_issues_text(slug, group_name, kind, lim=lim)
            if trailing_q:
                yield {"type": "step", "text": f"Loading {kind} for {group_name}…"}
                async for ev in _stream_with_context(trailing_q, items_txt, f"Analyzing /{kind}…"):
                    yield ev
                return
            yield {"type": "done", "reply": items_txt, "thought": ""}
            return

        # /search <keyword>
        search_match = re.match(r"^/search\s+(.+)$", cmd, flags=re.IGNORECASE)
        if search_match:
            kw = search_match.group(1).strip()
            like = f"%{kw}%"
            with self.db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT source_type, author_display, title, triage_pool, url, created_at
                    FROM raw_messages
                    WHERE project_slug = ? AND (title LIKE ? OR original_content LIKE ? OR channel_name LIKE ? OR author_display LIKE ?)
                    ORDER BY created_at DESC LIMIT 10
                    """,
                    (slug, like, like, like, like),
                ).fetchall()
            if not rows:
                reply = f"🤖 在 `[{group_name}]` 中未搜索到包含 `{kw}` 的记录。"
            else:
                lines = [f"🤖 **`[{group_name}]` 搜索 `{kw}` 命中 {len(rows)} 条：**"]
                for r in rows:
                    url_part = f" · {r['url']}" if r["url"] else ""
                    lines.append(f"- `[{r['source_type']}|{r['triage_pool']}]` **{r['title'][:70]}** (by {r['author_display']}){url_part}")
                reply = "\n".join(lines)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /rules [question]
        rules_match = re.match(r"^/rules(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if rules_match or low in ("rules", "规则"):
            rules_txt = self._build_rules_text()
            trailing_q = (rules_match.group(1) or "").strip() if rules_match else ""
            if trailing_q:
                yield {"type": "step", "text": "Loading Procedural Memory rules…"}
                async for ev in _stream_with_context(trailing_q, rules_txt, "Analyzing filter rules…"):
                    yield ev
                return
            yield {"type": "done", "reply": rules_txt, "thought": ""}
            return

        # /rule <text>
        rule_cmd = re.match(r"^/rule\s+(.+)$", cmd, flags=re.IGNORECASE)
        if rule_cmd:
            rule_text = rule_cmd.group(1).strip()
            tokens = [t.strip() for t in re.findall(r"[A-Za-z0-9_\-]{2,}|[\u4e00-\u9fff]{2,6}", rule_text) if len(t.strip()) >= 2]
            rtype = "triage_faq" if "faq" in rule_text.lower() else ("triage_noise" if any(k in rule_text for k in ("拦截", "忽略", "噪音", "过滤", "drop", "ignore")) else "consolidation")
            res = self.engine.memory.add_or_update_rule(
                rule_key=f"beeper_rule_{abs(hash(rule_text)) % 100000}",
                rule_type=rtype,
                title=f"[{group_name}] 主理人规则：{rule_text[:36]}",
                rule_text=rule_text,
                pattern_keywords=tokens[:6] or [rule_text[:16]],
                explicit_command=True,
                created_by="beeper_slash",
            )
            r = res["rule"]
            reply = (
                f"🤖 已将规则写入 Procedural Memory **v{r['version']}**（`{r['rule_type']}`）：\n"
                f"- 标题：{r['title']}\n- 关键词：{', '.join(r['pattern_keywords'])}"
            )
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /draft <topic_id> [action] [channel] [reason]
        draft_match = re.match(r"^/draft\s+#?(\d+)(?:\s+(\w+))?(?:\s+(\w+))?(?:\s+(.*))?$", cmd, flags=re.IGNORECASE)
        if draft_match:
            yield {"type": "step", "text": "Drafting Safe-by-Default reply…"}
            tid = int(draft_match.group(1))
            action = (draft_match.group(2) or "adopt").lower()
            if action not in ("adopt", "snooze", "decline", "clarify"):
                action = "adopt"
            channel = (draft_match.group(3) or "github").lower()
            if channel not in ("discord", "x", "github", "reddit"):
                channel = "github"
            reason = (draft_match.group(4) or "").strip()
            try:
                res = await self.engine.act_and_draft(
                    topic_id=tid,
                    action_type=action,
                    channel=channel,
                    reason=reason,
                    push_to_beeper=True,
                )
                draft = res.get("draft") or {}
                reply = (
                    f"🤖 **已由 `agent_01` 为议题 #{tid} 生成回复草稿（`{action}` · `{channel}`）**\n"
                    f"- Safe-by-Default 状态：{draft.get('beeper_push_status', '')}\n"
                    f"- 草稿预览：\n> {draft.get('content', '')}"
                )
            except Exception as exc:
                reply = f"🤖 生成草稿失败：{exc}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /snooze <topic_id> [reason]
        snooze_match = re.match(r"^/snooze\s+#?(\d+)(?:\s+(.*))?$", cmd, flags=re.IGNORECASE)
        if snooze_match:
            tid = int(snooze_match.group(1))
            reason = (snooze_match.group(2) or "暂缓 / 下个版本再看").strip()
            try:
                res = await self.engine.snooze_topic(tid, reason=reason)
                reply = f"🤖 已休眠议题 #{tid}（原因：{reason}）。{res.get('beeper_reminder', '')}"
            except Exception as exc:
                reply = f"🤖 休眠失败：{exc}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /resolve or /adopt <topic_id>
        resolve_match = re.match(r"^/(?:resolve|adopt)\s+#?(\d+)$", cmd, flags=re.IGNORECASE)
        if resolve_match:
            tid = int(resolve_match.group(1))
            with self.db.connect() as conn:
                cur = conn.execute(
                    "UPDATE topics SET status = 'adopted', updated_at = ? WHERE id = ?",
                    (utcnow_iso(), tid),
                )
            if cur.rowcount == 0:
                reply = f"🤖 未找到议题 #{tid}。"
            else:
                reply = f"🤖 已将议题 **#{tid}** 标记为 `adopted`（已采纳/解决）。"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /clear
        if low in ("/clear", "/clear-history", "清空历史"):
            await self.clear_project_and_rooms(slug, clear_beeper=True, post_welcome=True)
            yield {"type": "done", "reply": "", "thought": "", "handled": True}
            return

        # /ask <question> — explicit agent_01 contextual Q&A with CoT streaming
        ask_match = re.match(r"^/ask\s+(.+)$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if ask_match:
            question = ask_match.group(1).strip()
            async for ev in self.command_room.stream_handle_command(question, project_slug=slug):
                yield ev
            return

        # Unknown slash/backslash command -> suggest close matches + help
        if cmd.startswith("/"):
            first_tok = cmd.split()[0]
            if len(first_tok) <= 24 and "/" not in first_tok[1:] and "\\" not in first_tok[1:]:
                display_tok = ("\\" + first_tok[1:]) if used_backslash else first_tok
                close = difflib.get_close_matches(first_tok[1:].lower(), list(SLASH_COMMANDS.keys()), n=3, cutoff=0.45)
                hint = (" Did you mean: " + ", ".join(f"`{prefix}{c}`" for c in close) + "?") if close else ""
                yield {
                    "type": "done",
                    "reply": f"🤖 Unknown command `{display_tok}`.{hint}\n" + self._build_help_text(group_name, prefix=prefix),
                    "thought": "",
                }
                return

        # Fallback: stream natural language directly to agent_01-powered CommandRoom scoped to this bot
        async for ev in self.command_room.stream_handle_command(cmd, project_slug=slug):
            yield ev

    async def execute_chat_command(
        self, text: str, *, project_slug: str | None = None, chat_id: str | None = None
    ) -> str:
        """Handle a slash command or natural language instruction and return the final Markdown reply."""
        final_reply = ""
        content_parts: list[str] = []
        async for ev in self.stream_execute_chat_command(text, project_slug=project_slug, chat_id=chat_id):
            if ev.get("type") == "content_delta":
                content_parts.append(str(ev.get("text") or ""))
            elif ev.get("type") == "done":
                final_reply = str(ev.get("reply") or "".join(content_parts))
                break
        if not final_reply:
            return ""
        if any(final_reply.startswith(p) for p in BOT_MESSAGE_PREFIXES):
            return final_reply
        group = (
            self.db.get_project_group(project_slug)
            if project_slug
            else (self.db.get_project_group_by_chat_id(chat_id) if chat_id else None)
        ) or self.db.get_active_project_group()
        ic = group.get("icon") or "🤖"
        return f"{BOT_ZERO_WIDTH_MARKER}{ic} {final_reply}"

    async def _add_monitored_source(self, project_slug: str, kind: str, target: str) -> str:
        now = utcnow_iso()
        source_type = ""
        identifier = ""
        display_name = ""
        description = ""
        url = ""
        meta: dict[str, Any] = {}

        if kind in ("x", "twitter", "x_handle"):
            handle = normalize_x_handle(target)
            if not handle:
                return "🤖 请提供有效的 X handle，例如 `/watch x @hypitai`"
            source_type = "x_handle"
            identifier = handle
            display_name = f"@{handle} (X Public)"
            description = f"X 公开时间线监控 (@{handle})"
            url = f"https://x.com/{handle}"
        elif kind in ("discord", "dc", "discord_server"):
            code = extract_discord_invite_code(target)
            if code:
                inv = await self.engine.discord.fetch_invite_info(code)
                if inv and inv.get("guild_id"):
                    source_type = "discord_server"
                    identifier = inv["guild_id"]
                    display_name = f"{inv.get('guild_name') or 'Discord Server'} (Discord)"
                    description = inv.get("description") or "Discord 官方社区服务器"
                    url = inv.get("url") or f"https://discord.gg/{code}"
                    meta = {
                        "invite_code": code,
                        "guild_name": inv.get("guild_name", ""),
                        "member_count": inv.get("member_count"),
                        "online_count": inv.get("online_count"),
                    }
                else:
                    return f"🤖 无法解析 Discord 邀请链接 `{target}`，请确认邀请码有效。"
            elif target.startswith("!"):
                source_type = "beeper_discord"
                identifier = target
                display_name = f"Beeper Discord ({target[:14]})"
                description = "通过 Beeper 监听的 Discord 会话"
            else:
                source_type = "discord_server"
                identifier = target
                display_name = f"Discord Server {target}"
                description = "Discord 服务器 ID 监控"
        elif kind in ("github_user", "gh_user", "all_repos", "user_repos"):
            clean_user = re.sub(r"^https?://github\.com/", "", target, flags=re.IGNORECASE).strip("/").lstrip("@")
            if not clean_user or "/" in clean_user:
                return "🤖 请提供有效的 GitHub 用户名，例如 `/watch github_user Vincentwei1021`"
            source_type = "github_user"
            identifier = clean_user
            display_name = f"{clean_user} (All Repos Monitor)"
            description = f"全仓库监控 GitHub 用户 {clean_user} 名下全部公开仓库的 Open Issue & PR"
            url = f"https://github.com/{clean_user}"
            meta = {"username": clean_user, "mode": "all_repos"}
        elif kind in ("github", "gh", "repo", "github_repo"):
            clean_repo = re.sub(r"^https?://github\.com/", "", target, flags=re.IGNORECASE).strip("/")
            if "/" not in clean_repo:
                # Treat bare username under /watch github <user> as github_user for convenience
                source_type = "github_user"
                identifier = clean_repo.lstrip("@")
                display_name = f"{identifier} (All Repos Monitor)"
                description = f"全仓库监控 GitHub 用户 {identifier} 名下全部公开仓库"
                url = f"https://github.com/{identifier}"
                meta = {"username": identifier, "mode": "all_repos"}
            else:
                source_type = "github_repo"
                identifier = clean_repo
                display_name = clean_repo
                description = f"GitHub 仓库监控 ({clean_repo})"
                url = f"https://github.com/{clean_repo}"
        elif kind in ("reddit", "sub", "subreddit"):
            if target.lower().startswith("r/"):
                source_type = "reddit_subreddit"
                identifier = target
                display_name = target
                url = f"https://reddit.com/{target}"
            else:
                source_type = "reddit_keyword"
                identifier = target
                display_name = f"Reddit 关键词: {target}"
            description = "Reddit 信号监控"
        else:
            return "🤖 不支持的来源类型，请使用：`github`、`github_user`、`x`、`discord` 或 `reddit`。"

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO monitored_sources (project_slug, source_type, identifier, display_name, description, url, enabled, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(source_type, identifier) DO UPDATE SET
                    project_slug = excluded.project_slug,
                    enabled = 1,
                    display_name = excluded.display_name,
                    description = excluded.description,
                    url = CASE WHEN excluded.url != '' THEN excluded.url ELSE monitored_sources.url END,
                    metadata_json = excluded.metadata_json
                """,
                (
                    project_slug,
                    source_type,
                    identifier,
                    display_name,
                    description,
                    url,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM monitored_sources WHERE source_type = ? AND identifier = ?",
                (source_type, identifier),
            ).fetchone()
        sid = row["id"] if row else "?"
        return f"🤖 已为 `[{project_slug}]` 添加监控源 **#{sid}**：`{source_type}` `{identifier}`（{display_name}）。发送 `/sync` 即可立即拉取。"
