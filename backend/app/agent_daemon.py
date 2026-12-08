from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from typing import Any

from .command_room import CommandRoom
from .connectors.beeper import BeeperConnector
from .connectors.discord_conn import extract_discord_invite_code
from .connectors.x_conn import normalize_x_handle
from .db import Database, utcnow_iso
from .engine import SignalEngine

logger = logging.getLogger(__name__)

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
        poll_interval_sec: float = 5.0,
        sync_interval_sec: float = 180.0,
    ) -> None:
        self.db = database
        self.beeper = beeper
        self.engine = engine
        self.command_room = command_room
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

    def _get_polled_rooms(self) -> list[dict[str, str]]:
        """Return unique (project_slug, group_name, chat_id) tuples across all project groups."""
        rooms: list[dict[str, str]] = []
        seen: set[str] = set()
        for g in self.db.list_project_groups():
            cid = (g.get("demo_chat_id") or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                rooms.append({"project_slug": g["slug"], "group_name": g["name"], "chat_id": cid})
        fallback_cid = self.db.get_setting("beeper_demo_chat_id", "").strip()
        if fallback_cid and fallback_cid not in seen:
            active = self.db.get_active_project_group()
            rooms.append(
                {
                    "project_slug": active.get("slug", "hypit"),
                    "group_name": active.get("name", "hypit"),
                    "chat_id": fallback_cid,
                }
            )
        return rooms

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

    async def _loop(self) -> None:
        await self._seed_watermarks_if_needed()
        # Defer first background auto-sync by sync_interval_sec so cleared bots stay clean until synced or interval elapses
        self._last_sync_mono = asyncio.get_running_loop().time()
        while self._running:
            try:
                await self.poll_command_room_once()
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

    async def poll_command_room_once(self) -> dict[str, Any]:
        """Poll all configured bot Command Rooms in Beeper for new founder commands."""
        self._last_poll_at = utcnow_iso()
        rooms = self._get_polled_rooms()
        if not rooms:
            return {"ok": False, "handled": 0, "reason": "no_command_room"}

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
                # If the latest message is a bot welcome message, mark watermark and skip replaying history
                if is_bot_generated_message(str(msgs[0].get("text") or "")):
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

                raw_text = str(m.get("text") or "")
                if is_bot_generated_message(raw_text):
                    continue

                clean_cmd = _strip_html(raw_text)
                if not clean_cmd:
                    continue

                reply_md = await self.execute_chat_command(clean_cmd, project_slug=pslug, chat_id=chat_id)
                if reply_md:
                    await self.beeper.send_message(chat_id, reply_md)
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
        details: dict[str, str] = {
            "status": f"`{p}status` — Show bot health, LLM model, Beeper status, notify mode, and signal counts.",
            "briefing": f"`{p}briefing` — Post the current Signal-First daily briefing into this room.",
            "repos": f"`{p}repos` — Live GitHub repo overview (stars, open issues/PRs, top repos).",
            "prs": f"`{p}prs [n]` — List recent Open PRs (default 8, max 20) with diff size & test flags.",
            "issues": f"`{p}issues [n]` — List recent Open Issues (default 8, max 20).",
            "topics": f"`{p}topics [active|snoozed|all]` — List clustered topics with 7 objective dimensions.",
            "topic": f"`{p}topic <id>` — Inspect full 7-dimension breakdown and source quotes for topic `<id>`.",
            "search": f"`{p}search <keyword>` — Full-text search across this bot's synced signals.",
            "sync": f"`{p}sync [all]` — Pull latest signals silently (`{p}sync all` syncs every bot).",
            "notify": f"`{p}notify [on|off|status]` — Toggle automatic push notifications for this bot (default OFF).",
            "sources": f"`{p}sources` — List all monitored sources for this bot.",
            "watch": f"`{p}watch <github|github_user|x|discord|reddit> <target>` — Add a monitored source (e.g. `{p}watch github_user Vincentwei1021`).",
            "unwatch": f"`{p}unwatch <id_or_identifier>` — Remove a monitored source by `#id` or name.",
            "draft": f"`{p}draft <topic_id> [adopt|snooze|decline] [discord|x|github]` — Generate a Safe-by-Default reply draft into Beeper's draft box.",
            "snooze": f"`{p}snooze <topic_id> [reason]` — Snooze a topic for later resurface.",
            "resolve": f"`{p}resolve <topic_id>` (or `{p}adopt <topic_id>`) — Mark a topic as adopted/resolved.",
            "rules": f"`{p}rules` — Show active Procedural Memory filter rules.",
            "rule": f"`{p}rule <text>` — Add a new filter/triage rule immediately.",
            "clear": f"`{p}clear` — Wipe this bot's DB history and both Beeper rooms.",
            "bots": f"`{p}bots` — List all running Beeper bots and their room status.",
            "newbot": f"`{p}newbot <slug> <github|github_user|x|discord> <target>` — Create a new isolated Beeper bot and rooms.",
            "icon": f"`{p}icon <emoji>` — Set this bot's icon (e.g. `{p}icon 🚀`).",
            "persona": f"`{p}persona [instructions|clear]` — View or customize this agent's persona & autonomy directives.",
            "ask": f"`{p}ask <question>` — Ask `agent_01` directly (or just type without any prefix).",
        }
        if sub:
            if sub in details:
                return f"🤖 **[{group_name}] Help · `{p}{sub}`**\n- {details[sub]}"
            return f"🤖 No help entry for `{p}{sub}`.\n" + self._build_help_text(group_name, prefix=p)

        _, _, model = self.engine.llm.get_config()
        provider = self.engine.llm.get_provider_name()
        return (
            f"🤖 **[{group_name}]** (`{provider}` · `{model}`)\n"
            f"- **Browse**: `{p}status` · `{p}briefing` · `{p}repos` · `{p}prs [n]` · `{p}issues [n]` · `{p}topics` · `{p}topic <id>` · `{p}search <kw>`\n"
            f"- **Manage**: `{p}sync [all]` · `{p}notify on|off` · `{p}sources` · `{p}watch <type> <target>` · `{p}unwatch <id>`\n"
            f"- **Actions**: `{p}draft <id> [adopt|snooze|decline] [discord|x|github]` · `{p}snooze <id>` · `{p}resolve <id>` · `{p}rules` · `{p}rule <text>` · `{p}clear`\n"
            f"- **Bots & Help**: `{p}bots` · `{p}newbot <slug> <type> <target>` · `{p}help <cmd>` · or chat naturally with `agent_01`."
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
            welcome_res = await self.beeper.send_message(demo_cid, welcome_msg)
            await self._seed_room_watermark(demo_cid, force=True)

        return {
            "ok": True,
            "project_slug": slug,
            "db_cleared": db_res,
            "beeper_rooms_cleared": room_results,
            "welcome_posted": bool(welcome_res and welcome_res.get("ok")),
        }

    async def execute_chat_command(
        self, text: str, *, project_slug: str | None = None, chat_id: str | None = None
    ) -> str:
        """Handle a slash command or natural language instruction sent inside a project's Beeper Command Room."""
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

        # Bare \, /, \?, /?, or \help [cmd] / /help [cmd]
        if low in ("/", "/?", "/help", "help", "帮助", "命令", "指令"):
            return self._build_help_text(group_name, prefix=prefix)
        help_topic_match = re.match(r"^/(?:help|\?)\s+(\S+)$", cmd, flags=re.IGNORECASE)
        if help_topic_match:
            return self._build_help_text(group_name, prefix=prefix, topic=help_topic_match.group(1))

        # /icon <emoji>
        icon_match = re.match(r"^/icon(?:\s+(\S+))?$", cmd, flags=re.IGNORECASE)
        if icon_match:
            new_icon = (icon_match.group(1) or "").strip()
            if not new_icon:
                return f"{BOT_ZERO_WIDTH_MARKER}{group.get('icon') or '🤖'} Current icon for **{group_name}**. Change with `/icon <emoji>`."
            self.db.update_project_group(slug, icon=new_icon)
            return f"{BOT_ZERO_WIDTH_MARKER}{new_icon} Updated **{group_name}** icon to {new_icon}."

        # /persona [instructions|clear]
        persona_match = re.match(r"^/persona(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if persona_match:
            val = (persona_match.group(1) or "").strip()
            ic = group.get("icon") or "🤖"
            if not val:
                cur_p = (group.get("persona") or "").strip() or "(default: autonomous co-founder)"
                return f"{BOT_ZERO_WIDTH_MARKER}{ic} **{group_name}** persona: {cur_p}\n- Set with `/persona <instructions>` or reset with `/persona clear`."
            if val.lower() in ("clear", "reset", "default"):
                self.db.update_project_group(slug, persona="")
                return f"{BOT_ZERO_WIDTH_MARKER}{ic} Reset **{group_name}** persona to default autonomous mode."
            self.db.update_project_group(slug, persona=val)
            return f"{BOT_ZERO_WIDTH_MARKER}{ic} Updated **{group_name}** persona:\n> {val}"

        # /notify on|off
        notify_match = re.match(r"^/notify(?:\s+(on|off|status))?$", cmd, flags=re.IGNORECASE)
        if notify_match:
            mode = (notify_match.group(1) or "status").lower()
            key = f"beeper_notify_{slug}"
            if mode in ("on", "off"):
                self.db.set_setting(key, "true" if mode == "on" else "false")
                return f"🤖 `[{group_name}]` auto-push notifications: **{mode.upper()}**."
            cur = self.db.get_setting(key, self.db.get_setting("beeper_github_auto_push", "false")).lower()
            state = "ON" if cur in ("true", "1", "yes", "on") else "OFF"
            return f"🤖 `[{group_name}]` auto-push notifications: **{state}** (use `/notify on` or `/notify off`)."

        # /bots or /group [slug]
        if low in ("/bots", "bots", "机器人", "所有bot") or re.match(r"^/group(?:\s+([a-zA-Z0-9_\-]+))?$", cmd, flags=re.IGNORECASE):
            group_match = re.match(r"^/group\s+([a-zA-Z0-9_\-]+)$", cmd, flags=re.IGNORECASE)
            if group_match:
                target_slug = group_match.group(1)
                try:
                    g = self.db.activate_project_group(target_slug)
                    return f"🤖 已将默认活跃项目组切换为 `{g['name']}`（标签 `{g['beeper_tag']}`）。提示：每个 Bot 房间都可独立并发交互。"
                except Exception as exc:
                    return f"🤖 切换项目组失败：{exc}"
            groups = self.db.list_project_groups()
            lines = ["🤖 **当前运行中的 Beeper Multi-Bot 集群：**"]
            for g in groups:
                srcs = self._list_monitored_sources(project_slug=g["slug"])
                room_ok = "✅ 房间已连" if g.get("demo_chat_id") else "⏳ 未建房间"
                here = " 👈 当前房间" if g["slug"] == slug else ""
                lines.append(
                    f"- **`{g['slug']}`**（{g['name']} · 标签 `{g['beeper_tag']}` · {len(srcs)} 源 · {room_ok}）{here}"
                )
            lines.append("\n> 💡 发送 `/newbot <slug> <github|github_user|x|discord> <目标>` 可随时孵化新 Bot。")
            return "\n".join(lines)

        # /newbot <slug> <kind> <target>
        newbot_match = re.match(r"^/newbot\s+([a-zA-Z0-9_\-]+)\s+(\S+)\s+(.+)$", cmd, flags=re.IGNORECASE)
        if newbot_match:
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
                demo_res = await self.beeper.ensure_dedicated_room(
                    title=f"[{existing['name']}] Command Room",
                    topic=f"[{existing['name']}] Signal-First Beeper Bot 独立交互指令室。",
                    setting_key=f"beeper_demo_chat_id_{new_slug}",
                    tag=tag,
                    existing_chat_id=existing.get("demo_chat_id", ""),
                    welcome_message=self.build_welcome_guide(existing["name"], new_slug, tag),
                )
                gh_res = await self.beeper.ensure_dedicated_room(
                    title=f"[{existing['name']}] GitHub PR & Issues",
                    topic=f"[{existing['name']}] 专属 GitHub 实时信号推送流。",
                    setting_key=f"beeper_github_feed_chat_id_{new_slug}",
                    tag=tag,
                    existing_chat_id=existing.get("github_feed_chat_id", ""),
                )
                self.db.update_project_group_rooms(
                    new_slug,
                    demo_chat_id=demo_res.get("chat_id") if demo_res.get("ok") else None,
                    github_feed_chat_id=gh_res.get("chat_id") if gh_res.get("ok") else None,
                )
                if demo_res.get("chat_id"):
                    await self._seed_room_watermark(demo_res["chat_id"], force=True)
                return (
                    f"🤖 **新 Bot `[{existing['name']}]` 已创建并接入实时监听！**\n"
                    f"- 监控源：{add_msg}\n"
                    f"- Beeper 标签：`{tag}`\n"
                    f"- 指令室：`[{existing['name']}] Command Room`（{'已就绪' if demo_res.get('ok') else '待创建'}）\n"
                    f"- GitHub 频道：`[{existing['name']}] GitHub PR & Issues`（{'已就绪' if gh_res.get('ok') else '待创建'}）"
                )
            except Exception as exc:
                return f"🤖 创建新 Bot 失败：{exc}"

        # /sources
        if low in ("/sources", "sources", "来源", "数据源"):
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

        # /repos
        if low in ("/repos", "repos", "仓库", "所有仓库"):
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

        # /watch <kind> <target>
        watch_match = re.match(r"^/watch\s+(\S+)\s+(.+)$", cmd, flags=re.IGNORECASE)
        if watch_match:
            kind = watch_match.group(1).strip().lower()
            target = watch_match.group(2).strip()
            return await self._add_monitored_source(slug, kind, target)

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
                    return f"🤖 未找到监控源 `{token}`，发送 `/sources` 查看编号。"
                conn.execute("DELETE FROM monitored_sources WHERE id = ?", (row["id"],))
            return f"🤖 已移除监控源 **#{row['id']}**（`{row['source_type']}` `{row['identifier']}`）。"

        # /status
        if low in ("/status", "status", "状态"):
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
            return (
                f"🤖 **[{group_name}]** (`{group['beeper_tag']}`)\n"
                f"- LLM: `{provider}` / `{model}` ({'live' if api_key else 'fallback'}) · Notify: **{notify_state}**\n"
                f"- Beeper: {'online' if bp.get('authenticated') else 'offline'} (v{bp.get('version', '?')}) · Bots: {len(st['polled_bots'])}\n"
                f"- Signals: {briefing['scanned_total']} scanned · {briefing['active_topics_count']} topics · {briefing['noise_blocked']} noise · {len(sources)} sources"
            )

        # /sync [all]
        if low in ("/sync", "sync", "同步", "/sync all"):
            sync_all = low.endswith("all")
            res = await self.run_sync_cycle_once(project_slug=None if sync_all else slug)
            sync_info = res.get("sync") or {}
            synced = sync_info.get("synced_sources") or []
            errs = sync_info.get("errors") or []
            lines = [
                f"🤖 **[{'all' if sync_all else group_name}]** synced {len(synced)} source(s) · +{sync_info.get('inserted', 0)} new."
            ]
            for item in synced:
                note = f" ({item['note']})" if item.get("note") else ""
                prefix = f"[{item.get('project_slug', slug)}] " if sync_all else ""
                lines.append(f"- {prefix}`{item['identifier']}`: {item['fetched']} fetched / +{item['inserted']} new{note}")
            for err in errs:
                lines.append(f"- ⚠️ `{err.get('source')}`: {err.get('error')}")
            lines.append("Use `/prs`, `/issues`, `/topics`, or `/briefing` to view.")
            return "\n".join(lines)

        # /briefing
        if low in ("/briefing", "briefing", "简报"):
            res = await self.engine.push_briefing_to_beeper_demo(project_slug=slug)
            if res.get("ok"):
                return ""
            return f"🤖 简报推送失败：{res.get('message', '未知错误')}"

        # /topics [active|snoozed|all]
        topics_match = re.match(r"^/(?:topics|议题)(?:\s+(active|snoozed|all))?$", cmd, flags=re.IGNORECASE)
        if topics_match or low in ("topics", "议题"):
            st_filter = (topics_match.group(1).lower() if (topics_match and topics_match.group(1)) else "active")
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

        # /topic <id>
        topic_detail_match = re.match(r"^/topic\s+#?(\d+)$", cmd, flags=re.IGNORECASE)
        if topic_detail_match:
            tid = int(topic_detail_match.group(1))
            topics = self.engine.list_topics(status="all", project_slug=slug)
            found = next((t for t in topics if int(t["id"]) == tid), None)
            if not found:
                all_topics = self.engine.list_topics(status="all")
                found = next((t for t in all_topics if int(t["id"]) == tid), None)
            if not found:
                return f"🤖 未找到议题 #{tid}，发送 `/topics` 查看当前议题列表。"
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
            return "\n".join(lines)

        # /prs [limit] or /issues [limit]
        pr_iss_match = re.match(r"^/(prs|issues)(?:\s+(\d+))?$", cmd, flags=re.IGNORECASE)
        if pr_iss_match:
            kind = pr_iss_match.group(1).lower()
            lim = min(max(int(pr_iss_match.group(2) or 8), 1), 20)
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
                return f"🤖 在 `[{group_name}]` 中未搜索到包含 `{kw}` 的记录。"
            lines = [f"🤖 **`[{group_name}]` 搜索 `{kw}` 命中 {len(rows)} 条：**"]
            for r in rows:
                url_part = f" · {r['url']}" if r["url"] else ""
                lines.append(f"- `[{r['source_type']}|{r['triage_pool']}]` **{r['title'][:70]}** (by {r['author_display']}){url_part}")
            return "\n".join(lines)

        # /rules
        if low in ("/rules", "rules", "规则"):
            rules = self.engine.memory.list_rules(include_history=False)
            if not rules:
                return "🤖 当前暂无生效规则，使用 `/rule <规则描述>` 添加。"
            lines = ["🤖 **当前生效的 Procedural Memory 过滤规则（支持随时回滚）：**"]
            for r in rules[:12]:
                kws = ", ".join(r.get("pattern_keywords") or [])
                lines.append(f"- **#{r['id']} v{r['version']}** `[{r['rule_type']}]` {r['title']}（词: `{kws}`）")
            return "\n".join(lines)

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
            return (
                f"🤖 已将规则写入 Procedural Memory **v{r['version']}**（`{r['rule_type']}`）：\n"
                f"- 标题：{r['title']}\n- 关键词：{', '.join(r['pattern_keywords'])}"
            )

        # /draft <topic_id> [action] [channel] [reason]
        draft_match = re.match(r"^/draft\s+#?(\d+)(?:\s+(\w+))?(?:\s+(\w+))?(?:\s+(.*))?$", cmd, flags=re.IGNORECASE)
        if draft_match:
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
                return (
                    f"🤖 **已由 `agent_01` 为议题 #{tid} 生成回复草稿（`{action}` · `{channel}`）**\n"
                    f"- Safe-by-Default 状态：{draft.get('beeper_push_status', '')}\n"
                    f"- 草稿预览：\n> {draft.get('content', '')}"
                )
            except Exception as exc:
                return f"🤖 生成草稿失败：{exc}"

        # /snooze <topic_id> [reason]
        snooze_match = re.match(r"^/snooze\s+#?(\d+)(?:\s+(.*))?$", cmd, flags=re.IGNORECASE)
        if snooze_match:
            tid = int(snooze_match.group(1))
            reason = (snooze_match.group(2) or "暂缓 / 下个版本再看").strip()
            try:
                res = await self.engine.snooze_topic(tid, reason=reason)
                return f"🤖 已休眠议题 #{tid}（原因：{reason}）。{res.get('beeper_reminder', '')}"
            except Exception as exc:
                return f"🤖 休眠失败：{exc}"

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
                return f"🤖 未找到议题 #{tid}。"
            return f"🤖 已将议题 **#{tid}** 标记为 `adopted`（已采纳/解决）。"

        # /clear
        if low in ("/clear", "/clear-history", "清空历史"):
            await self.clear_project_and_rooms(slug, clear_beeper=True, post_welcome=True)
            return ""  # Welcome message has already been posted cleanly

        # /ask <question> — explicit agent_01 contextual Q&A
        ask_match = re.match(r"^/ask\s+(.+)$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if ask_match:
            question = ask_match.group(1).strip()
            res = await self.command_room.handle_command(question, project_slug=slug)
            reply = res.get("reply") or "已收到提问。"
            return f"🤖 {reply}"

        # Unknown slash/backslash command -> show help instead of forwarding raw command token to LLM
        if cmd.startswith("/"):
            first_tok = cmd.split()[0]
            if len(first_tok) <= 24 and "/" not in first_tok[1:] and "\\" not in first_tok[1:]:
                display_tok = ("\\" + first_tok[1:]) if used_backslash else first_tok
                return f"🤖 Unknown command `{display_tok}`.\n" + self._build_help_text(group_name, prefix=prefix)

        # Fallback: route natural language directly to agent_01-powered CommandRoom scoped to this bot
        res = await self.command_room.handle_command(cmd, project_slug=slug)
        reply = res.get("reply") or "已收到指令。"
        ic = group.get("icon") or "🤖"
        return f"{BOT_ZERO_WIDTH_MARKER}{ic} {reply}"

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
