from __future__ import annotations

import asyncio
import difflib
import html
import json
import logging
import re
import sqlite3
from copy import deepcopy
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlencode, urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from .avatar_gen import generate_bot_avatar
from .command_catalog import (
    QUICK_COMMANDS, SLASH_COMMAND_HINT, SLASH_COMMANDS, UPDATE_PLATFORMS, VISIBLE_COMMANDS, is_retired_alias,
    normalize_leading_slash,
)
from .command_room import CommandRoom, platform_label
from .connectors.beeper import BeeperConnector, _is_matrix_native, classify_beeper_channel, is_wechat_account
from .connectors.discord_conn import extract_discord_invite_code
from .connectors.matrix_bot import MatrixBotConnector
from .connectors.x_conn import normalize_x_handle
from .db import Database, utcnow_iso
from .engine import SignalEngine
from .message_format import beeper_reply_text, starts_markdown_block
from .projects import ProjectNotFound, ProjectService, platform_for_source
from .reply_cards import reply_card_message, reply_card_token, reply_initial_view, reply_origin_view, save_reply_card
from .source_links import format_source_link, signal_source_url

logger = logging.getLogger(__name__)

COMPLETIONS_TTL = 10.0
CONNECTED_POLL_INTERVAL = 30.0
WS_SUBSCRIPTION_TIMEOUT = 5.0
TYPING_DELAY = 0.6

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


def _source_link_suffix(row: dict[str, Any] | sqlite3.Row, label: str = "查看原文") -> str:
    link = format_source_link(row, label=label)
    return f" · {link}" if link else ""


def _topic_link_suffix(rows: list[dict[str, Any]]) -> str:
    links = []
    for row in rows:
        source = row["source_type"]
        label = {"github_pr": "查看 PR", "github_issue": "查看 Issue"}.get(source)
        if not label:
            label = f"{platform_label(platform_for_source(source))} 原文"
        if link := format_source_link(row, label=label):
            links.append(link)
    return f" · {' · '.join(dict.fromkeys(links))}" if links else ""


class BeeperAgentDaemon:
    """Headless multi-bot autonomous agent plugged directly into local Beeper Desktop.

    1. Polls EVERY configured project group's Beeper Command Room concurrently
       (`hypit`, `agent-reach`, `vincentwei1021`, plus dynamically added bots).
    2. Scopes every slash command and agent_01-powered natural-language query to
       the specific bot room's `project_slug`.
    3. Periodically syncs monitored sources across all projects (GitHub repos/users,
       X public, Discord servers, Reddit, Beeper Discord/X — strictly ignoring WeChat)
       and pushes deduplicated updates to each bot's project conversation.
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
        self.projects = ProjectService(database, engine.discord)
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
        self._room_rotation_lock = asyncio.Lock()
        self._completions_cache: dict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = {}
        self._poll_lock = asyncio.Lock()
        self._room_locks: dict[str, asyncio.Lock] = {}
        self._room_roster_reader: sqlite3.Connection | None = None
        self._room_roster_cache: tuple[int, list[dict[str, Any]]] | None = None
        self._room_roster_retry_at = 0.0
        self._ws_connection: ClientConnection | None = None
        self._ws_requested_rooms: frozenset[str] | None = None
        self._ws_ack_deadline = 0.0
        self._ws_subscribed_rooms: frozenset[str] = frozenset()
        self._ws_connected = False
        self._ws_subscription_lock = asyncio.Lock()
        self._ws_rooms: dict[str, dict[str, Any]] = {}
        self._ws_pending_events: dict[str, dict[str, Any]] = {}
        self._ws_event_tasks: dict[str, asyncio.Task[None]] = {}

    def _get_polled_rooms(self) -> list[dict[str, Any]]:
        if not self._running:
            return self._read_polled_rooms()
        now = monotonic()
        if self._room_roster_reader is None and now < self._room_roster_retry_at:
            return self._read_polled_rooms()
        try:
            if self._room_roster_reader is None:
                uri = f"{self.db.db_path.resolve().as_uri()}?mode=ro"
                self._room_roster_reader = sqlite3.connect(uri, uri=True, timeout=0.1)
            # A dedicated read-only connection observes commits from all other connections.
            version = self._room_roster_reader.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error as exc:
            self._close_room_roster_reader()
            self._room_roster_retry_at = now + self.poll_interval_sec
            logger.debug("Beeper room roster cache unavailable: %s", exc)
            return self._read_polled_rooms()

        if self._room_roster_cache is None or self._room_roster_cache[0] != version:
            self._room_roster_cache = (version, self._read_polled_rooms())
        return [dict(room) for room in self._room_roster_cache[1]]

    def _close_room_roster_reader(self) -> None:
        if self._room_roster_reader is not None:
            self._room_roster_reader.close()
            self._room_roster_reader = None
        self._room_roster_cache = None

    def _read_polled_rooms(self) -> list[dict[str, Any]]:
        """Return unique (project_slug, group_name, chat_id) tuples across all project groups."""
        rooms: list[dict[str, Any]] = []
        seen: set[str] = set()
        groups = self.db.list_project_groups()
        for g in groups:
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
            active = next((group for group in groups if group.get("is_active")), groups[0] if groups else {})
            historical = any(group.get("github_feed_chat_id") == fallback_cid for group in groups)
            if not active.get("demo_chat_id") and not historical:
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
        return {user_id.lower() for user_id in self.db.list_matrix_bot_user_ids()}

    async def list_composer_rooms(self) -> list[dict[str, str]]:
        async def describe(room: dict[str, Any]) -> dict[str, str] | None:
            chat = await self.beeper.get_chat(room["chat_id"])
            if not chat or not chat.get("title") or not _is_matrix_native(chat) or is_wechat_account(chat):
                return None
            return {"chat_id": room["chat_id"], "project_slug": room["project_slug"], "title": chat["title"]}

        rooms = await asyncio.gather(*(describe(room) for room in self._get_polled_rooms()))
        return [room for room in rooms if room is not None]

    def set_composer_presence(self, chat_id: str, active: bool) -> bool:
        """Acknowledge presence from older composer helpers."""
        return not active or any(room["chat_id"] == chat_id for room in self._get_polled_rooms())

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
        bres = await self.beeper.send_message(chat_id, beeper_reply_text(markdown_text))
        return {**bres, "transport": "beeper"}

    async def send_reply_card(
        self, slug: str, chat_id: str, markdown: str, refresh_view: str | None = None, *, initial_view: str | None = None,
    ) -> dict[str, Any]:
        group = self.db.get_project_group(slug)
        if not group or group.get("demo_chat_id") != chat_id:
            return await self._send_room_message(slug, chat_id, markdown)
        token = reply_card_token()
        view = initial_view or refresh_view or "brief"
        text = reply_card_message(markdown, token, initial_view=view, slug=slug, icon=group.get("icon") or "")
        result = await self._send_room_message(slug, chat_id, text)
        if result.get("ok") and (message_id := result.get("message_id")):
            try:
                save_reply_card(
                    self.db, token, slug, chat_id, message_id, result["transport"], text,
                    refresh_view=refresh_view, initial_view=view,
                )
            except sqlite3.Error:
                logger.exception("Unable to save actions for the Beeper reply in %s", slug)
        return result

    async def _set_typing(self, project_slug: str, chat_id: str, typing: bool) -> None:
        try:
            await asyncio.wait_for(self.matrix_bot.set_typing(project_slug, chat_id, typing=typing), timeout=2.0)
        except Exception:
            logger.debug("Matrix typing update failed for %s", project_slug, exc_info=True)

    async def _show_typing_while_pending(self, project_slug: str, chat_id: str, finished: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(finished.wait(), timeout=TYPING_DELAY)
            return
        except asyncio.TimeoutError:
            if finished.is_set():
                return

        try:
            await self._set_typing(project_slug, chat_id, True)
            await finished.wait()
        finally:
            await self._set_typing(project_slug, chat_id, False)

    def get_completions(self, prefix: str = "", project_slug: str | None = None, *, catalog: bool = False) -> dict[str, Any]:
        """Return the requested catalogue or completions for the typed command."""
        raw = normalize_leading_slash((prefix or "").lstrip())
        if raw.rstrip() == "/":
            raw = "/"
        slug = (project_slug or self.db.get_active_project_group().get("slug") or "hypit").strip().lower()
        key = (raw, slug, catalog)
        now = monotonic()
        cached = self._completions_cache.get(key)
        if cached and cached[0] > now:
            return deepcopy(cached[1])
        result = self._build_completions(raw, slug, catalog=catalog)
        if len(self._completions_cache) >= 128:
            self.invalidate_completions()
        self._completions_cache[key] = (now + COMPLETIONS_TTL, deepcopy(result))
        return result

    def invalidate_completions(self) -> None:
        self._completions_cache.clear()

    def _build_completions(self, raw: str, slug: str, *, catalog: bool) -> dict[str, Any]:
        if not raw.startswith("/"):
            return {"prefix": "", "project_slug": slug, "commands": [], "subcommands": [], "bots": [], "repos": []}
        cleaned = raw.removeprefix("/")
        parts = cleaned.split(None, 1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        matches: list[str]
        if not cmd:
            matches = list(VISIBLE_COMMANDS if catalog else QUICK_COMMANDS)
        elif cmd in SLASH_COMMANDS and cmd not in VISIBLE_COMMANDS:
            matches = [cmd]
        else:
            matches = [name for name in VISIBLE_COMMANDS if name.startswith(cmd)]
            if not matches:
                matches = difflib.get_close_matches(cmd, VISIBLE_COMMANDS, n=6, cutoff=0.45)

        arguments = self._command_arguments(cmd, arg, slug) if cmd and cleaned != parts[0] else []
        repos = [
            source["identifier"] for source in self._list_monitored_sources(project_slug=slug)
            if source.get("source_type") in ("github_repo", "github_user")
        ]
        return {
            "prefix": raw.strip(),
            "project_slug": slug,
            "commands": [{"command": f"/{name}", "name": name, **SLASH_COMMANDS[name]} for name in matches],
            "subcommands": arguments,
            "bots": [group["slug"] for group in self.db.list_project_groups()],
            "repos": repos,
        }

    def _command_arguments(self, cmd: str, arg: str, slug: str) -> list[dict[str, Any]]:
        def options(values: tuple[tuple[str, str], ...]) -> list[dict[str, Any]]:
            return [
                {"value": f"/{cmd} {value}", "desc": desc}
                for value, desc in values if value.startswith(arg)
            ]

        if cmd == "updates":
            return options(tuple((platform, "全部平台" if platform == "all" else f"{platform} 动态")
                                 for platform in ("all", *UPDATE_PLATFORMS)))
        if cmd == "matrix":
            return options((
                ("status", "查看 Matrix 身份"), ("bind <homeserver> <@bot:domain> <token>", "绑定 Matrix 身份"),
                ("test", "验证 Matrix 令牌"), ("invite", "邀请机器人加入 Beeper 会话"), ("unbind", "移除 Matrix 绑定"),
            ))
        if cmd == "notify":
            return options((("status", "查看摘要通知状态"), ("on", "开启摘要通知"), ("off", "关闭摘要通知")))
        if cmd == "sync":
            return options((("all", "同步所有项目的数据源"),))
        if cmd == "topics":
            return options((("active", "待处理"), ("snoozed", "已暂缓"), ("all", "全部议题")))
        if cmd in ("prs", "issues"):
            return options((("5", "最多显示五条"), ("10", "最多显示十条"), ("20", "最多显示二十条")))
        if cmd == "help":
            return options((("all", "查看完整命令"), *((name, SLASH_COMMANDS[name]["desc"])
                            for name in (QUICK_COMMANDS if not arg else VISIBLE_COMMANDS) if name != "help")))
        if cmd == "group":
            return options(tuple((group["slug"], f"设为默认项目 · {group['name']}") for group in self.db.list_project_groups()))
        if cmd == "project":
            action, _, slug_prefix = arg.partition(" ")
            if action in ("open", "setup") and " " in arg:
                return options(tuple((f"{action} {group['slug']}", group["name"])
                                     for group in self.db.list_project_groups() if group["slug"].startswith(slug_prefix)))
            results = options((("list", "列出项目"), ("open", "打开项目会话"), ("create <slug> [名称]", "新建项目"),
                               ("setup", "检查或补齐 Beeper 会话")))
            for item in results:
                if item["value"] in ("/project open", "/project setup"):
                    item["submenu"] = True
            if action in ("open", "setup") and action == arg:
                results.extend({"value": f"/project {action} {group['slug']}", "desc": group["name"]}
                               for group in self.db.list_project_groups())
            return results
        if cmd == "watch":
            return options((
                ("github <owner/repo>", "监控 GitHub 仓库"), ("github_user <username>", "监控 GitHub 用户"),
                ("x <handle>", "监控 X 账号"), ("discord <invite_url>", "监控 Discord 社区"),
                ("reddit r/<社区> [关键词]", "监控 Reddit 社区，可按关键词筛选"),
            ))
        if cmd == "open" and (arg == "signal" or arg.startswith("signal ")):
            signal_arg = arg.removeprefix("signal").strip()
            signal_prefix = signal_arg.removeprefix("#")
            if signal_prefix and not (signal_prefix.isascii() and signal_prefix.isdecimal()):
                return []
            with self.db.connect() as conn:
                rows = conn.execute(
                    """SELECT id, title FROM raw_messages WHERE project_slug = ? AND is_sandbox = 0
                         AND triage_pool = 'signal' AND CAST(id AS TEXT) LIKE ?
                         ORDER BY created_at DESC, id DESC LIMIT 6""",
                    (slug, signal_prefix + "%"),
                ).fetchall()
            marker = "#" if signal_arg.startswith("#") else ""
            return [{"value": f"/open signal {marker}{row['id']}", "desc": row["title"][:100]} for row in rows]
        if cmd in ("open", "topic", "draft", "resolve", "adopt", "snooze") and " " not in arg:
            results = options((("github", "查看 GitHub 动态"),)) if cmd == "open" else []
            if cmd == "open" and "signal".startswith(arg):
                results.append({"value": f"/open signal", "desc": "按信号编号打开原文", "submenu": True})
            topic_prefix = arg.removeprefix("#")
            if not topic_prefix or (topic_prefix.isascii() and topic_prefix.isdecimal()):
                with self.db.connect() as conn:
                    rows = conn.execute(
                        """SELECT id, title FROM topics WHERE project_slug = ? AND status IN ('active', 'resurfaced')
                             AND CAST(id AS TEXT) LIKE ? ORDER BY last_activity_at DESC, id DESC LIMIT 6""",
                        (slug, topic_prefix + "%"),
                    ).fetchall()
                marker = "#" if arg.startswith("#") else ""
                results.extend({"value": f"/{cmd} {marker}{row['id']}", "desc": row["title"][:100]} for row in rows)
            return results
        return []

    def get_status(self) -> dict[str, Any]:
        polled = self._get_polled_rooms()
        return {
            "running": self._running,
            "ws_connected": self._ws_connected,
            "ws_subscribed_rooms": sorted(self._ws_subscribed_rooms),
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
            "BeeperAgentDaemon started (poll=%.1fs, sync=%.1fs)",
            self.poll_interval_sec,
            self.sync_interval_sec,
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
        self._close_room_roster_reader()
        logger.info("BeeperAgentDaemon stopped")

    async def sync_bot_avatar(self, project_slug: str, *, update_titles: bool = False) -> dict[str, Any]:
        """Update the active conversation avatar and the Bot's Matrix profile."""
        slug = project_slug.strip().lower()
        group = self.db.get_project_group(slug)
        if not group:
            return {"ok": False, "message": f"Unknown bot: {slug}"}
        icon = (group.get("icon") or "").strip()
        name = (group.get("name") or slug).strip()
        avatar_dir = self.db.db_path.parent / "avatars"
        main_png = generate_bot_avatar(slug, icon, avatar_dir, variant="main")

        demo_cid = (group.get("demo_chat_id") or "").strip()
        demo_res = await self.beeper.set_room_avatar(demo_cid, str(main_png)) if demo_cid else {"ok": False}
        if update_titles and demo_cid:
            await self.beeper.update_room_title(demo_cid, f"{icon} {name}".strip())

        matrix_res: dict[str, Any] = {"skipped": True}
        if self.matrix_bot.is_configured(slug):
            await self.matrix_bot.set_display_name(slug, f"{icon} {name}")
            matrix_res = await self.matrix_bot.set_avatar_from_file(slug, main_png)

        return {
            "ok": True,
            "project_slug": slug,
            "icon": icon,
            "main_avatar": str(main_png),
            "github_avatar": str(main_png),
            "room": demo_res,
            "demo_room": demo_res,
            "github_room": demo_res,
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

    async def setup_project_rooms(
        self, project_slug: str, *, demo_title: str | None = None, github_title: str | None = None
    ) -> dict[str, Any]:
        """Provision one project conversation. Retain the legacy GitHub binding for history."""
        async with self._room_rotation_lock:
            group = self.projects.require_project(project_slug)
            slug, name = group["slug"], group["name"]
            icon = group.get("icon") or ""
            tag = group.get("beeper_tag") or f"u.{slug}"
            _, _, model = self.engine.llm.get_config()
            llm_label = f"{self.engine.llm.get_provider_name()} / {model}"
            avatar_dir = self.db.db_path.parent / "avatars"
            title = f"{icon} {name} [{slug}]".strip()
            claimed = {
                room_id
                for other in self.db.list_project_groups()
                if other["slug"] != slug
                for room_id in (other.get("demo_chat_id"), other.get("github_feed_chat_id"))
                if room_id
            }
            legacy_id = group.get("github_feed_chat_id") or ""
            existing_id = group.get("demo_chat_id") or ""
            if not existing_id and group.get("is_active"):
                fallback = self.db.get_setting("beeper_demo_chat_id", "").strip()
                if fallback not in claimed and fallback != legacy_id:
                    existing_id = fallback
            if existing_id and existing_id in claimed:
                result = {"ok": False, "message": "This room is already bound to another project."}
            else:
                try:
                    existing = await self.beeper.get_chat(existing_id) if existing_id else None
                    if existing_id and not existing:
                        result = {"ok": False, "message": "无法验证当前 Beeper 会话。确认 Beeper 已打开后重试。"}
                    elif existing and not (_is_matrix_native(existing) and not is_wechat_account(existing)):
                        result = {"ok": False, "message": "This binding is outside the native Beeper rooms."}
                    elif existing:
                        room_title = existing.get("title")
                        if demo_title and demo_title != room_title:
                            renamed = await self.beeper.update_room_title(existing_id, demo_title)
                            if renamed.get("ok"):
                                room_title = demo_title
                        if not existing.get("imgURL"):
                            avatar = generate_bot_avatar(slug, icon, avatar_dir, variant="main")
                            await self.beeper.set_room_avatar(existing_id, str(avatar))
                            await self.beeper.tag_room(existing_id, tag)
                        result = {"ok": True, "created": False, "chat_id": existing_id, "title": room_title}
                    else:
                        avatar = generate_bot_avatar(slug, icon, avatar_dir, variant="main")
                        result = await self.beeper.ensure_dedicated_room(
                            title=demo_title or title,
                            topic=f"{name} · {tag} · {slug}",
                            tag=tag,
                            setting_key=f"beeper_demo_chat_id_{slug}",
                            existing_chat_id="",
                            save_setting=False,
                            reuse_named_room=False,
                            avatar_path=str(avatar),
                            welcome_message=self.build_welcome_guide(name, slug, tag, llm_label, icon=icon),
                        )
                    if result.get("ok"):
                        room_id = result.get("chat_id")
                        if not room_id or room_id in claimed or (room_id == legacy_id and room_id != existing_id):
                            result = {"ok": False, "message": "Beeper did not return a free room ID."}
                        elif room_id != group.get("demo_chat_id"):
                            self.db.update_project_group_rooms(slug, demo_chat_id=room_id)
                            await self._seed_room_watermark(room_id)
                except Exception:
                    logger.exception("Unable to set up the Beeper conversation for %s", slug)
                    result = {"ok": False, "message": "Beeper room setup was interrupted. Retry project setup to resume."}

            self.invalidate_completions()
            await self._refresh_ws_subscriptions()
            return {"ok": result["ok"], "group": self.projects.require_project(slug), "room": result,
                    "demo_room": result, "github_feed_room": result, "legacy_github_feed_chat_id": legacy_id}

    async def _loop(self) -> None:
        try:
            self._room_roster_retry_at = 0.0
            async with self.beeper.reuse_room_connections():
                await self._run_loop()
        except Exception as exc:
            self._last_error = f"daemon: {exc}"
            logger.exception("Beeper daemon stopped unexpectedly")
        finally:
            self._running = False
            self._close_room_roster_reader()

    async def _run_loop(self) -> None:
        try:
            await self._seed_watermarks_if_needed()
        except Exception as exc:
            logger.warning("Could not seed Beeper room watermarks: %s", exc)
        socket_task = asyncio.create_task(self._run_beeper_ws(), name="beeper-events")
        sync_job: asyncio.Task[None] | None = None
        subscription_job: asyncio.Task[None] | None = None
        room_jobs: dict[str, asyncio.Task[None]] = {}
        last_poll = float("-inf")
        self._last_sync_mono = monotonic()
        try:
            while self._running:
                if self._ws_connection is not None and (subscription_job is None or subscription_job.done()):
                    subscription_job = asyncio.create_task(self._run_background_job(
                        "subscriptions", self._refresh_ws_subscriptions,
                    ))
                now = monotonic()
                room_jobs = {key: job for key, job in room_jobs.items() if not job.done()}
                period = max(CONNECTED_POLL_INTERVAL, self.poll_interval_sec) if self._ws_connected else self.poll_interval_sec
                if now - last_poll >= period:
                    try:
                        rooms = self._get_polled_rooms()
                    except sqlite3.Error as exc:
                        self._last_error = f"room roster: {exc}"
                        logger.warning("Unable to read Beeper room roster: %s", exc)
                    else:
                        if self._last_error and self._last_error.startswith("room roster: "):
                            self._last_error = None
                        last_poll = now
                        self._last_poll_at = utcnow_iso()
                        for room in rooms:
                            chat_id = room["chat_id"]
                            room_lock = self._room_locks.get(chat_id)
                            if chat_id in room_jobs or (room_lock and room_lock.locked()):
                                continue
                            room_jobs[chat_id] = asyncio.create_task(self._run_background_job(
                                f"messages ({room['project_slug']})", partial(self._poll_room_messages, room),
                            ))
                if now - self._last_sync_mono >= self.sync_interval_sec and (sync_job is None or sync_job.done()):
                    sync_job = asyncio.create_task(self._run_background_job("sync", self.run_sync_cycle_once))
                await asyncio.sleep(self.poll_interval_sec)
        finally:
            pending = [socket_task, *room_jobs.values(), *self._ws_event_tasks.values()]
            pending.extend(job for job in (sync_job, subscription_job) if job is not None)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._ws_event_tasks.clear()
            self._ws_pending_events.clear()

    async def _run_background_job(self, kind: str, operation: Callable[[], Awaitable[Any]]) -> None:
        error_prefix = f"{kind}: "
        try:
            await operation()
        except Exception as exc:
            self._last_error = f"{error_prefix}{exc}"
            logger.warning("Beeper background job failed for %s: %s", kind, exc)
        else:
            if self._last_error and self._last_error.startswith(error_prefix):
                self._last_error = None
        finally:
            if kind == "sync":
                self._last_sync_mono = monotonic()

    async def _refresh_ws_subscriptions(self) -> None:
        async with self._ws_subscription_lock:
            socket = self._ws_connection
            if socket is None:
                return
            self._ws_rooms = {room["chat_id"]: room for room in self._get_polled_rooms()}
            rooms = frozenset(self._ws_rooms)
            if rooms == self._ws_requested_rooms:
                if not self._ws_connected and monotonic() >= self._ws_ack_deadline:
                    await socket.close(code=1011, reason="subscription acknowledgement timeout")
                return
            self._ws_requested_rooms = rooms
            self._ws_ack_deadline = monotonic() + WS_SUBSCRIPTION_TIMEOUT
            if rooms != self._ws_subscribed_rooms:
                self._ws_connected = False
            try:
                async with asyncio.timeout(WS_SUBSCRIPTION_TIMEOUT):
                    await socket.send(json.dumps({"type": "subscriptions.set", "chatIDs": sorted(rooms)}))
            except TimeoutError:
                self._ws_connected = False
                await socket.close(code=1011, reason="subscription send timeout")
            except ConnectionClosed:
                self._ws_requested_rooms = None
                self._ws_connected = False

    async def _run_beeper_ws(self) -> None:
        retry_delay = 1.0
        while self._running:
            try:
                headers = self.beeper._headers()
                if "Authorization" not in headers:
                    await asyncio.sleep(retry_delay)
                    continue
                address = urlsplit(self.beeper._base_url())
                uri = address._replace(
                    scheme="wss" if address.scheme == "https" else "ws",
                    path=f"{address.path.rstrip('/')}/v1/ws", query="", fragment="",
                ).geturl()
                async with connect(uri, additional_headers=headers, proxy=None, open_timeout=5, close_timeout=2) as socket:
                    self._ws_connection = socket
                    await self._refresh_ws_subscriptions()
                    async for frame in socket:
                        try:
                            event = json.loads(frame)
                        except (ValueError, UnicodeError):
                            continue
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "subscriptions.updated":
                            self._ws_subscribed_rooms = frozenset(event.get("chatIDs") or ())
                            self._ws_connected = self._ws_subscribed_rooms == self._ws_requested_rooms
                            if self._ws_connected:
                                retry_delay = 1.0
                        elif event.get("type") == "message.upserted":
                            self._queue_ws_event(event)
            except Exception as exc:
                logger.debug("Beeper WebSocket reconnecting: %s", exc)
            finally:
                self._ws_connection = None
                self._ws_requested_rooms = None
                self._ws_ack_deadline = 0.0
                self._ws_subscribed_rooms = frozenset()
                self._ws_connected = False
                self._ws_rooms = {}
            await asyncio.sleep(retry_delay)
            retry_delay = min(15.0, retry_delay * 2)

    def _queue_ws_event(self, event: dict[str, Any]) -> None:
        chat_id, kind = event.get("chatID"), event.get("type")
        if kind != "message.upserted" or not isinstance(chat_id, str) or chat_id not in self._ws_rooms:
            return
        batch = self._ws_pending_events.setdefault(
            chat_id, {"type": kind, "chatID": chat_id, "entries": {}, "ids": set(), "fetch_recent": False}
        )
        entries = [entry for entry in (event.get("entries") or ()) if isinstance(entry, dict)]
        if not entries:
            batch["fetch_recent"] = True
            batch["ids"].update(message_id for message_id in (event.get("ids") or ()) if isinstance(message_id, str))
        for entry in entries:
            if message_id := entry.get("id") or entry.get("sortKey"):
                batch["entries"][str(message_id)] = entry
        if chat_id not in self._ws_event_tasks:
            self._ws_event_tasks[chat_id] = asyncio.create_task(self._drain_ws_events(chat_id))

    async def _drain_ws_events(self, chat_id: str) -> None:
        try:
            while event := self._ws_pending_events.pop(chat_id, None):
                event["entries"] = list(event["entries"].values())
                await self._dispatch_ws_event(event)
        finally:
            self._ws_event_tasks.pop(chat_id, None)

    async def _dispatch_ws_event(self, event: dict[str, Any]) -> None:
        try:
            await self._handle_ws_event(event)
        except Exception as exc:
            logger.warning("Beeper WebSocket event %s failed: %s", event.get("type"), exc)

    async def _handle_ws_event(self, event: dict[str, Any]) -> None:
        chat_id = event.get("chatID")
        if event.get("type") != "message.upserted" or not isinstance(chat_id, str):
            return
        room = self._ws_rooms.get(chat_id)
        if room is None and self._ws_connection is None:
            room = next((room for room in self._get_polled_rooms() if room["chat_id"] == chat_id), None)
        if room is None:
            return
        entries = [entry for entry in (event.get("entries") or ()) if isinstance(entry, dict)]
        if not entries or event.get("fetch_recent"):
            limit = max(15, len(event.get("ids") or ()))
            recent = await self.beeper.fetch_chat_messages(chat_id, limit=limit)
            merged = {str(msg.get("id") or msg.get("sortKey")): msg for msg in (*entries, *recent)}
            entries = list(merged.values())
        await self._process_room_messages(room, entries)

    async def _poll_room_messages(self, room: dict[str, Any]) -> dict[str, Any]:
        messages = await self.beeper.fetch_chat_messages(room["chat_id"], limit=15)
        return await self._process_room_messages(room, messages, seed_if_bot_latest=True)

    async def _seed_watermarks_if_needed(self) -> None:
        for room in self._get_polled_rooms():
            await self._seed_room_watermark(room["chat_id"])

    async def _seed_room_watermark(self, chat_id: str, *, force: bool = False) -> str:
        if not chat_id:
            return ""
        wm_key = f"agent_watermark_{chat_id}"
        if not force and (existing := self.db.get_setting(wm_key, "").strip()):
            return existing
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
        """Publish only the completed answer to the room timeline."""
        is_matrix = self.matrix_bot.is_configured(pslug)
        finished = asyncio.Event()
        typing = asyncio.create_task(
            self._show_typing_while_pending(pslug, chat_id, finished), name="beeper-native-typing"
        ) if is_matrix else None
        handled = False
        final_reply = ""
        content_parts: list[str] = []
        try:
            try:
                async for event in self.stream_execute_chat_command(clean_cmd, project_slug=pslug, chat_id=chat_id):
                    event_type = event.get("type")
                    if event_type == "content_delta":
                        content_parts.append(str(event.get("text") or ""))
                    elif event_type == "done":
                        reply = event.get("reply")
                        final_reply = str(reply if reply is not None else "".join(content_parts)).strip()
                        handled = bool(event.get("handled", True))
                        break
            except Exception:
                logger.exception("Beeper command execution failed in project %s", pslug)
                final_reply = "本次操作暂时失败。请重试，或用 `/status` 查看连接状态。"

            final_reply = final_reply.removeprefix("🤖").lstrip(" ")
            if not final_reply:
                return handled
            delivery_error = f"reply ({pslug}): Beeper did not deliver the reply"
            try:
                parts = normalize_leading_slash(clean_cmd.strip()).lower().split(maxsplit=1)
                command, argument = (parts + ["", ""])[:2]
                if handled and (not command.startswith("/") or command in {
                    "/brief", "/briefing", "/breif", "/ask", "/inbox", "/updates", "/search", "/topic", "/prs", "/issues",
                }):
                    refresh_view = reply_origin_view(command, argument)
                    delivery = await self.send_reply_card(
                        pslug, chat_id, final_reply, refresh_view,
                        initial_view=reply_initial_view(command, argument, refresh_view),
                    )
                else:
                    delivery = await self._send_room_message(pslug, chat_id, final_reply)
            except Exception:
                # A reply transport failure must not replay an executed command on the next poll.
                self._last_error = delivery_error
                logger.warning("Beeper reply transport failed in project %s", pslug, exc_info=True)
            else:
                if not delivery.get("ok"):
                    self._last_error = delivery_error
                    logger.warning("Beeper did not deliver the reply in project %s", pslug)
                elif self._last_error == delivery_error:
                    self._last_error = None
            return True
        finally:
            if typing is not None:
                finished.set()
                await typing

    async def poll_command_room_once(self) -> dict[str, Any]:
        """Poll all configured bot Command Rooms in Beeper for new founder commands."""
        async with self._poll_lock:
            self._last_poll_at = utcnow_iso()
            rooms = self._get_polled_rooms()
            if not rooms:
                return {"ok": False, "handled": 0, "reason": "no_command_room"}

            polled = await asyncio.gather(*(self._poll_room_messages(room) for room in rooms), return_exceptions=True)
            results = {}
            for room, item in zip(rooms, polled):
                if isinstance(item, BaseException):
                    logger.warning("Beeper polling failed for %s: %s", room["project_slug"], item)
                    continue
                results[room["project_slug"]] = item
            return {"ok": True, "handled": sum(r["handled"] for r in results.values()), "rooms": results}

    async def _process_room_messages(
        self, room: dict[str, Any], messages: list[dict[str, Any]], *, seed_if_bot_latest: bool = False
    ) -> dict[str, Any]:
        chat_id, slug = room["chat_id"], room["project_slug"]
        wm_key = f"agent_watermark_{chat_id}"

        def sort_key(message: dict[str, Any]) -> str:
            return str(message.get("sortKey") or message.get("id") or "")

        async with self._room_locks.setdefault(chat_id, asyncio.Lock()):
            watermark = self.db.get_setting(wm_key, "").strip()
            if not messages or not any(r["chat_id"] == chat_id for r in self._get_polled_rooms()):
                return {"handled": 0, "watermark": watermark}

            bot_ids = self._get_bot_matrix_user_ids()

            def bot_message(message: dict[str, Any]) -> bool:
                sender = str(message.get("senderID") or "").strip().lower()
                return sender in bot_ids or is_bot_generated_message(str(message.get("text") or ""))

            handled = 0
            ordered = sorted(messages, key=sort_key)
            if seed_if_bot_latest and not watermark and bot_message(ordered[-1]):
                ordered = ordered[-1:]
            for message in ordered:
                key = sort_key(message)
                if not key or key <= watermark or message.get("isPending"):
                    continue
                is_owner = message.get("isSender", message.get("isSelf")) is True
                if is_owner and not message.get("isDeleted") and not bot_message(message):
                    text = normalize_leading_slash(_strip_html(str(message.get("text") or "")))
                    message_id = str(message.get("id") or "")
                    if text and text not in ("/", "\\"):
                        if await self._handle_room_message_streaming(slug, chat_id, message_id, text):
                            self._commands_handled += 1
                            handled += 1
                        if not any(r["chat_id"] == chat_id for r in self._get_polled_rooms()):
                            break  # The command may have rotated the room.
                watermark = key
                self.db.set_setting(wm_key, watermark)
            return {"handled": handled, "watermark": watermark}

    async def run_sync_cycle_once(self, project_slug: str | None = None) -> dict[str, Any]:
        """Run an autonomous source sync and publish enabled project updates in Beeper."""
        self._last_sync_at = utcnow_iso()
        sync_res = await self.engine.sync_monitored_sources(project_slug=project_slug)
        if sync_res.get("inserted"):
            self.invalidate_completions()
            self.command_room.invalidate_context_cache(project_slug)
        gh_push = sync_res.get("beeper_github_feed") or sync_res.get("beeper_github_feeds")
        project_push = sync_res.get("beeper_project_feed") or sync_res.get("beeper_project_feeds")
        self._sync_cycles += 1
        return {"ok": True, "sync": sync_res, "github_push": gh_push, "project_push": project_push}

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
        icon: str = "",
    ) -> str:
        title = f"{icon} **{group_name}**".strip()
        return (f"{BOT_ZERO_WIDTH_MARKER}{title} 已就绪\n"
                "`/inbox` 看待处理议题 · `/link <URL>` 添加来源 · `/help` 查看指令")

    def _build_help_text(self, group_name: str, *, topic: str = "") -> str:
        sub = topic.strip().removeprefix("/").lower()
        if not sub:
            quick_lines = [f"- `/{SLASH_COMMANDS[name]['usage']}` · {SLASH_COMMANDS[name]['desc']}"
                           for name in QUICK_COMMANDS if name != "help"]
            return "\n".join((
                f"**{group_name} · 常用命令**", *quick_lines, "",
                "`/status` `/sources` `/repos` `/watch` `/notify` `/clear`",
                "用 `/help <命令>` 查看用法，或 `/help all` 查看完整列表。",
            ))
        if sub == "all":
            categories: dict[str, list[str]] = {}
            for name in VISIBLE_COMMANDS:
                category = SLASH_COMMANDS[name]["category"]
                categories.setdefault(category, []).append(f"`/{name}`")
            groups = [f"- **{category}** {' · '.join(names)}" for category, names in categories.items()]
            return "\n".join((f"**{group_name} · 全部命令**", *groups, "用 `/help <命令>` 查看参数与执行方式。"))
        if meta := SLASH_COMMANDS.get(sub):
            timing = {
                "local": "本地执行。",
                "beeper": "涉及会话时需等待 Beeper 完成操作。",
                "sync": "需要连接数据源时，用时取决于来源响应。",
                "model": "用时取决于问题与模型响应。",
            }[meta["latency"]]
            if meta["freeform"] and meta["latency"] != "model":
                timing += "追加问题时调用模型。"
            hints = {
                "brief": "用 `/updates github` 或 `/updates x` 看各平台的用户报告。用 `/brief 下一步该关注什么？` 分析后续行动。",
                "updates": "可选平台 " + "、".join(UPDATE_PLATFORMS) + "，默认汇总全部。",
                "project": "`/project list` · `/project open <slug>` · `/project create <slug> [名称]` · `/project setup [slug]`",
                "matrix": "`/matrix bind <homeserver> <@bot:domain> <token>` 可配置独立身份。",
                "topics": "可选状态 `active`、`snoozed`、`all`。",
            }
            return "\n".join(part for part in (f"**`/{meta['usage']}`**", meta["desc"], hints.get(sub), timing) if part)
        close = difflib.get_close_matches(sub, VISIBLE_COMMANDS, n=3, cutoff=0.45)
        hint = " Did you mean: " + ", ".join(f"`/{name}`" for name in close) + "?" if close else ""
        return f"未找到 `/{sub}` 的用法。{hint}\n用 `/help all` 查看完整列表。"

    async def clear_project_and_rooms(
        self, project_slug: str, *, clear_beeper: bool = True, post_welcome: bool = True
    ) -> dict[str, Any]:
        return await self._clear_scoped_history(project_slug, clear_beeper=clear_beeper, post_welcome=post_welcome)

    async def _clear_scoped_history(
        self, project_slug: str, *, clear_beeper: bool, post_welcome: bool, conversation_room: str | None = None,
    ) -> dict[str, Any]:
        slug = project_slug.strip().lower()
        async with self._room_rotation_lock:
            group = self.db.get_project_group(slug)
            if not group:
                raise ValueError(f"未找到项目组: {slug}")

            room_results: dict[str, Any] = {}
            replacement_ids: dict[str, str] = {}
            demo_id = (group.get("demo_chat_id") or "").strip()
            if conversation_room is not None and conversation_room != demo_id:
                return {"ok": False, "rotation_committed": False, "message": "这个 Beeper 会话不是当前项目的指令房间。"}
            github_id = (group.get("github_feed_chat_id") or "").strip()
            tag = group.get("beeper_tag") or f"u.{slug}"
            icon = group.get("icon") or ""
            stages = (("command_room", demo_id),) if clear_beeper and demo_id else ()
            claimed = {room_id for other in self.db.list_project_groups() if other["slug"] != slug
                       for room_id in (other.get("demo_chat_id"), other.get("github_feed_chat_id")) if room_id}
            claimed.update((demo_id, github_id))
            try:
                for key, old_id in stages:
                    old_room = await self.beeper.get_chat(old_id)
                    if not old_room or not _is_matrix_native(old_room) or is_wechat_account(old_room):
                        raise RuntimeError(f"{key}: 无法读取 Beeper 专属房间 {old_id}")
                    title = old_room.get("title") or ""
                    if not title.strip():
                        raise RuntimeError(f"{key}: 无法读取旧房间标题")
                    avatar = Path(old_room.get("imgURL") or "")
                    old_png = False
                    if avatar.is_absolute() and avatar.is_file():
                        with avatar.open("rb") as image:
                            old_png = image.read(8) == b"\x89PNG\r\n\x1a\n"
                    if not old_png:
                        avatar = generate_bot_avatar(slug, icon, self.db.db_path.parent / "avatars", variant="main")
                    room = await self.beeper.recreate_clean_room(
                        old_chat_id=old_id,
                        title=title,
                        topic=old_room.get("description") or "",
                        tag=tag,
                        avatar_path=str(avatar),
                        retire_old=False,
                    )
                    room_results[key] = room
                    new_id = room.get("chat_id")
                    if new_id and new_id not in claimed:
                        replacement_ids[old_id] = new_id
                    if not room.get("ok") or old_id not in replacement_ids:
                        raise RuntimeError(f"{key}: {room.get('message') or 'Beeper did not create a new room'}")
                    if self.matrix_bot.is_configured(slug):
                        invite = await self.beeper.invite_matrix_user(new_id, self.matrix_bot.get_bot_user_id(slug))
                        if not invite.get("ok"):
                            raise RuntimeError(f"{key}: {invite.get('message') or 'Matrix invite failed'}")
                        joined = await self.matrix_bot.join_room(slug, new_id)
                        if not joined.get("ok"):
                            raise RuntimeError(f"{key}: {joined.get('message') or 'Matrix join failed'}")
                        room.update(matrix_invited=True, matrix_joined=True)

                clear_history = self.db.clear_command_history if conversation_room else self.db.clear_project_history
                if replacement_ids:
                    # A delivery that already started in the old room must record its receipt before the swap.
                    async with self.engine._beeper_delivery_lock:
                        db_result = clear_history(slug, replacement_room_ids=replacement_ids)
                else:
                    db_result = clear_history(slug)
            except (Exception, asyncio.CancelledError) as exc:
                for new_id in replacement_ids.values():
                    await self.beeper.archive_chat(new_id, archived=True)
                    await self.beeper.leave_room(new_id)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return {
                    "ok": False,
                    "project_slug": slug,
                    "message": str(exc),
                    "beeper_rooms_cleared": room_results,
                    "rotation_committed": False,
                }

            self.command_room.invalidate_context_cache(slug)
            active_demo_id = replacement_ids.get(demo_id, demo_id)
            if conversation_room and active_demo_id != demo_id:
                try:
                    room_results["command_room"]["focused"] = bool((await self.beeper.focus_chat(active_demo_id)).get("ok"))
                except Exception:
                    room_results["command_room"]["focused"] = False
                    logger.warning("Unable to focus the new Beeper room for project %s", slug, exc_info=True)
            if replacement_ids:
                try:
                    await self._refresh_ws_subscriptions()
                except Exception:
                    logger.warning("Unable to refresh room subscriptions for project %s", slug, exc_info=True)

            for key, old_id in stages:
                if old_id not in replacement_ids:
                    continue
                for field, operation in (
                    ("archived_old", partial(self.beeper.archive_chat, old_id, archived=True)),
                    ("left_old", partial(self.beeper.leave_room, old_id)),
                ):
                    try:
                        room_results[key][field] = bool((await operation()).get("ok"))
                    except Exception:
                        room_results[key][field] = False
                        logger.warning("Unable to retire the previous Beeper room for project %s", slug, exc_info=True)

            retired = all(room.get("archived_old") and room.get("left_old") for room in room_results.values())
            retirement_note = "" if retired else "新房间已启用，旧房间归档或退出失败。"
            welcome_posted = False
            if post_welcome and active_demo_id:
                welcome_msg = f"{icon} **{group['name']}** 已清空项目历史。{retirement_note}"
                try:
                    welcome = await self._send_room_message(slug, active_demo_id, welcome_msg)
                    welcome_posted = bool(welcome.get("ok"))
                    await self._seed_room_watermark(active_demo_id, force=True)
                except Exception:
                    logger.warning("Unable to finish the clear confirmation in project %s", slug, exc_info=True)

            return {
                "ok": retired,
                "project_slug": slug,
                "db_cleared": db_result,
                "beeper_rooms_cleared": room_results,
                "rotation_committed": bool(replacement_ids),
                "welcome_posted": welcome_posted,
                "message": retirement_note,
            }

    def _build_sources_text(self, slug: str, group_name: str) -> str:
        sources = self._list_monitored_sources(project_slug=slug)
        if not sources:
            return f"`[{group_name}]` 当前暂无启用的监控源，使用 `/watch github owner/repo` 或 `/watch github_user username` 添加。"
        lines = [f"**`[{group_name}]` 已启用的监控源（共 {len(sources)} 个）：**"]
        reddit_configured = self.engine.reddit.get_status()["oauth_configured"]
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
            if s["source_type"] == "discord_server" and meta.get("sync_mode") == "metadata_and_beeper":
                extra_parts.append("此来源仅同步服务器资料")
            if s["source_type"] in ("reddit_subreddit", "reddit_keyword") and not reddit_configured:
                extra_parts.append("实时读取需要 Reddit OAuth 授权")
            elif s.get("last_synced_at"):
                extra_parts.append(f"最近同步 {s['last_synced_at']}")
            extra = f"（{' · '.join(extra_parts)}）" if extra_parts else ""
            lines.append(
                f"- **#{s['id']}** `{s['source_type']}` `{s['identifier']}` — {s['display_name']}{extra}"
            )
        return "\n".join(lines)

    def _build_links_text(self, slug: str, group_name: str) -> str:
        links = self.projects.list_links(slug)
        if not links:
            return f"**{group_name}** 暂无资源。用 `/link <URL> [名称]` 添加仓库、社区或文档。"
        lines = [f"**{group_name} · 资源链接**（{len(links)} 项）"]
        for link in links[:30]:
            label = _strip_html(str(link.get("label") or "")).replace("`", "").replace("\n", " ")
            mode = "监控来源" if link.get("monitoring") else "参考资料"
            lines.append(f"- **#{link['id']}** · {link['platform']} · {mode} · {label} · {link['url']}")
        if len(links) > 30:
            lines.append(f"另有 {len(links) - 30} 项，可从项目 API 查看。")
        return "\n".join(lines)

    def _build_inbox_text(self, slug: str, group_name: str) -> str:
        briefing = self.engine.get_daily_briefing(project_slug=slug, include_details=False, include_quotes=False)
        with self.db.connect() as conn:
            sources, synced = conn.execute(
                "SELECT COUNT(*), MAX(last_synced_at) FROM monitored_sources WHERE project_slug = ? AND enabled = 1",
                (slug,),
            ).fetchone()
            drafts = conn.execute("SELECT COUNT(*) FROM drafts WHERE project_slug = ?", (slug,)).fetchone()[0]

        lines = [f"**{group_name} · 收件箱**"]
        counts = [f"{briefing['active_topics_count']} 个待看议题", f"{sources} 个监控来源"]
        if drafts:
            counts.append(f"已生成 {drafts} 份草稿")
        lines.append(" · ".join(counts))
        if synced:
            lines.append(f"最近同步 `{synced.replace('T', ' ')}`")
        platform_counts = self.command_room.live_platform_counts(slug)
        observed = [f"{platform_label(platform)} {count} 条" for platform, count in platform_counts.items() if count]
        missing = [platform_label(platform) for platform, count in platform_counts.items() if not count]
        if observed:
            lines.append("已收录 " + " · ".join(observed))
        if missing:
            lines.append("已启用但暂无消息 · " + "、".join(missing))

        topics = briefing["top_topics"][:5]
        evidence = self.engine.topic_source_rows(slug, [topic["id"] for topic in topics])
        for topic in topics:
            label = "再次活跃 · " if topic["status"] == "resurfaced" else ""
            title = " ".join(_strip_html(topic["title"]).split())[:100]
            lines.append(f"- **#{topic['id']}** {label}{title}{_topic_link_suffix(evidence.get(topic['id'], []))}")
        if topics:
            tid = topics[0]["id"]
            lines.append(f"\n`/topic {tid}` 看详情 · `/open {tid}` 看原文 · `/draft {tid}` 拟稿")
        else:
            lines.append("\n用 `/sync` 拉取最新信号。" if sources else "用 `/link <URL>` 添加第一个来源。")
        if len(platform_counts) > 1:
            lines.append("`/updates` 查看各平台的用户报告。")
        return "\n".join(lines)

    async def _open_project_source(self, slug: str, item_id: int, *, is_signal: bool) -> str:
        result = await self.open_project_source(slug, item_id, is_signal=is_signal)
        return f"{result['message']}\n{result['url']}" if result.get("url") else result["message"]

    async def open_project_source(self, slug: str, item_id: int, *, is_signal: bool) -> dict[str, Any]:
        column = "id" if is_signal else "topic_id"
        with self.db.connect() as conn:
            native = conn.execute(
                f"""SELECT chat_id, external_id, source_type FROM raw_messages
                    WHERE project_slug = ? AND {column} = ? AND chat_id != ''
                      AND source_type IN ('discord', 'x')
                    ORDER BY created_at DESC, id DESC LIMIT 1""",
                (slug, item_id),
            ).fetchone()
            links = conn.execute(
                f"""SELECT url FROM raw_messages
                    WHERE project_slug = ? AND {column} = ? AND (url LIKE 'https://%' OR url LIKE 'http://%')
                    ORDER BY created_at DESC, id DESC LIMIT 8""",
                (slug, item_id),
            ).fetchall()
        if native:
            chat_id, external_id, source_type = native
            prefix = f"beeper_{chat_id}_"
            if external_id.startswith(prefix) and (message_id := external_id.removeprefix(prefix)):
                chat = await self.beeper.get_chat(chat_id)
                if chat and classify_beeper_channel(chat) == source_type:
                    opened = await self.beeper.focus_chat(chat_id, message_id=message_id)
                    if opened.get("ok"):
                        return {"message": "已在 Beeper 打开原消息。", "focused": True}
        for (url,) in links:
            if any(char.isspace() or char in "<>" for char in url):
                continue
            try:
                parts = urlsplit(url)
                if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
                    return {"message": "查看原文", "url": url}
            except ValueError:
                continue
        if native or links:
            return {"message": "暂时无法定位原消息。可用 `/topic <议题 ID>` 查看已保存的上下文。"}
        return {"message": "当前项目没有这条记录的原文。用 `/inbox` 或 `/search <关键词>` 选择其他记录。"}

    async def _handle_project_command(self, args: str, slug: str) -> str:
        parts = args.split(maxsplit=2)
        action = parts[0].lower() if parts else ""
        if action == "list" and len(parts) == 1:
            return self._build_bots_text(slug)
        if not action:
            project = self.projects.overview(slug)
            platforms = "、".join(project["platforms"]) or "待连接"
            return (f"**{project['name']}** · Bot `{project['bot_id']}`\n"
                    f"{len(project['sources'])} 个监控来源 · {len(project['links'])} 个资源链接 · {platforms}\n"
                    "用 `/link <URL>` 添加内容，`/links` 查看项目资料，`/project create <slug>` 新建项目。")
        if action == "create" and len(parts) >= 2:
            name = parts[2] if len(parts) == 3 else None
            project = self.projects.create_project(parts[1], name)
            target = project["slug"]
            rooms = await self.setup_project_rooms(target)
            readiness = "Beeper 房间已就绪。" if rooms["ok"] else f"项目已保存。Beeper 授权后可用 `/project setup {target}` 补齐房间。"
            return (f"**{project['name']}** · Bot `{target}`。{readiness}\n"
                    f"用 `/project open {target}` 打开指令房间，再用 `/link <URL>` 添加资料。")
        if action == "setup" and len(parts) <= 2:
            target = parts[1] if len(parts) == 2 else slug
            rooms = await self.setup_project_rooms(target)
            if rooms["ok"]:
                return f"项目 `{rooms['group']['slug']}` 的 Beeper 会话已就绪。"
            return "Beeper 会话设置待完成。" + rooms["room"].get("message", "")
        if action == "open" and len(parts) == 2:
            project = self.projects.require_project(parts[1])
            room_id = project.get("demo_chat_id")
            if not room_id:
                return f"先用 `/project setup {project['slug']}` 建立 Beeper 指令房间。"
            chat = await self.beeper.get_chat(room_id)
            if not chat or not _is_matrix_native(chat) or is_wechat_account(chat):
                return "暂时无法打开该项目的 Beeper 房间。"
            focused = await self.beeper.focus_chat(room_id)
            return f"已打开 **{project['name']}**。" if focused.get("ok") else "Beeper 当前无法聚焦该房间。"
        return "用法 `/project` · `/projects` · `/project create <slug> [名称]` · `/project setup [slug]` · `/project open <slug>`"

    def _build_repos_text(self, slug: str, group_name: str) -> str:
        sources = self._list_monitored_sources(project_slug=slug)
        gh_users = [s for s in sources if s["source_type"] == "github_user"]
        gh_repos = [s for s in sources if s["source_type"] == "github_repo"]
        if not gh_users and not gh_repos:
            return f"`[{group_name}]` no GitHub sources yet. Try `/watch github_user <username>`."
        lines = [f"**{group_name} · GitHub 仓库**"]
        for us in gh_users:
            ov = us.get("metadata") or {}
            username = ov.get("username") or us["identifier"]
            if "total_repos" not in ov:
                lines.append(f"- **@{username}** · 用 `/sync` 获取该账号的仓库概况。")
                continue
            lines.append(
                f"- **@{username}** · {ov['total_repos']} 个仓库 · {ov.get('total_stars', 0):,}★ · {ov.get('open_issues_sum', 0)} 个待处理 Issue"
            )
            for r in (ov.get("top_repos") or [])[:5]:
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
        if self._ws_connected:
            beeper_state = "WebSocket 已连接"
        else:
            bp = await self.beeper.get_status()
            if bp.get("authenticated"):
                beeper_state = "HTTP 已连接 · 等待 WebSocket"
            else:
                beeper_state = "待连接"
        sources = self._list_monitored_sources(project_slug=slug)
        briefing = self.engine.get_daily_briefing(project_slug=slug, include_details=False, include_quotes=False)
        bot_count = len(self._get_polled_rooms())
        api_key, _base_url, model = self.engine.llm.get_config()
        provider = self.engine.llm.get_provider_name()
        notify_state = "ON" if self.engine.project_notifications_enabled(slug) else "OFF"
        creds = self.matrix_bot.get_credentials(slug)
        if self.matrix_bot.is_configured(slug):
            transport_txt = f"Matrix (`{creds['user_id']}`) · **LEFT-side replies**"
        else:
            transport_txt = "Beeper local (use `/matrix bind` for separate LEFT-side identity)"
        return (
            f"**[{group_name}]** (`{group['beeper_tag']}`)\n"
            f"- LLM: `{provider}` / `{model}` ({'live' if api_key else 'fallback'}) · Notify: **{notify_state}**\n"
            f"- Identity: {transport_txt}\n"
            f"- Beeper · {beeper_state} · {bot_count} 个 Bot\n"
            f"- Signals: {briefing['scanned_total']} scanned · {briefing['active_topics_count']} topics · {briefing['noise_blocked']} noise · {len(sources)} sources"
        )

    def _build_briefing_context(self, slug: str, group_name: str) -> str:
        briefing = self.engine.get_daily_briefing(project_slug=slug, include_details=False, include_quotes=False)
        lines = [
            f"[{group_name}] Daily Briefing Snapshot",
            f"- Scanned: {briefing['scanned_total']} | Active Topics: {briefing['active_topics_count']} | Noise Blocked: {briefing['noise_blocked']} | FAQ: {briefing['support_faq_count']}",
            "Group evidence by platform. For advice, propose product changes that remove the reported barriers. "
            "Cite each report and suggest how to measure whether the change helps users.",
        ]
        topics = self.engine.list_topics(
            status="active", project_slug=slug, limit=8, include_quotes=False, feedback_only=True, evidence_kind="report",
        )
        evidence = self.engine.topic_source_rows(
            slug, [topic["id"] for topic in topics], feedback_only=True, evidence_kind="report",
        )
        for t in topics:
            dims = t.get("dimensions") or {}
            reach = (dims.get("independent_reach") or {}).get("value", "")
            citations = " ".join(f"[{platform_label(platform_for_source(row['source_type']))}] [[source:{row['id']}]]"
                                 for row in evidence.get(t["id"], []))
            lines.append(
                f"- Topic #{t['id']} [{t['module']}] {t['title']} ({reach}): {t.get('summary', '')[:160]}"
                f" {citations}".rstrip()
            )
        return "\n".join(lines)

    def _build_topics_text(
        self, slug: str, group_name: str, st_filter: str = "active", *, feedback_only: bool = False,
    ) -> str:
        topics = self.engine.list_topics(
            status=st_filter, sort_by="recent", project_slug=slug, limit=10, include_quotes=False, feedback_only=feedback_only,
        )
        if not topics:
            return f"`[{group_name}]` 当前暂无 `{st_filter}` 议题，发送 `/sync` 拉取最新信号。"
        label = "产品问题与反馈" if feedback_only else "客观 7 维，无黑盒打分"
        lines = [f"**`[{group_name}]` 议题列表（`{st_filter}` · {label}）：**"]
        evidence = self.engine.topic_source_rows(slug, [topic["id"] for topic in topics], feedback_only=feedback_only)
        for t in topics:
            dims = t.get("dimensions") or {}
            reach = (dims.get("independent_reach") or {}).get("value", "")
            lines.append(
                f"- **#{t['id']}** `{t['module']}` [{t['status']}] {t['title']} — {reach}"
                f"{_topic_link_suffix(evidence.get(t['id'], []))}"
            )
        lines.append("\n> `/topic <id>` 看详情 · `/draft <id>` 拟稿")
        return "\n".join(lines)

    def _build_topic_detail_text(self, slug: str, tid: int, *, feedback_only: bool = False) -> tuple[bool, str]:
        topics = self.engine.list_topics(status="all", project_slug=slug, topic_id=tid, limit=1, feedback_only=feedback_only)
        found = topics[0] if topics else None
        if not found:
            return False, f"未找到议题 #{tid}，发送 `/topics` 查看当前议题列表。"
        dims = found.get("dimensions") or {}
        lines = [
            f"**议题 #{found['id']}｜{found['title']}**（`{found['module']}` · 状态 `{found['status']}`）",
            f"- 摘要：{found['summary'][:220]}",
            "**反馈来源与影响**" if feedback_only else "**7 项客观维度（零黑盒打分）：**",
        ]
        for _k, dim in dims.items():
            if isinstance(dim, dict):
                lines.append(f"- **{dim.get('label', _k)}**：{dim.get('value', '')}")
        msgs = found.get("quotes") or []
        if msgs:
            lines.append("**关联原话与链接：**")
            for m in msgs[:4]:
                lines.append(
                    f"- [{m['source_type']}] **{m['author_display']}**：{(m.get('title') or m.get('content', ''))[:90]}"
                    f"{_source_link_suffix(m)}"
                )
        lines.append(f"\n`/open {tid}` 看原文 · `/draft {tid}` 拟稿 · `/snooze {tid}` 暂缓 · `/resolve {tid}` 完成")
        return True, "\n".join(lines)

    def _build_prs_or_issues_text(self, slug: str, group_name: str, kind: str, lim: int = 8) -> str:
        stype = "github_pr" if kind == "prs" else "github_issue"
        label = "Open PR" if kind == "prs" else "Open Issue"
        link_label = "查看 PR" if kind == "prs" else "查看 Issue"
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, project_slug, source_type, external_id, title, author_display, chat_id, url,
                       metadata_json, is_sandbox
                FROM raw_messages
                WHERE project_slug = ? AND source_type = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (slug, stype, lim),
            ).fetchall()
        if not rows:
            return f"`[{group_name}]` no {label}s yet — run `/sync`."
        lines = [f"**[{group_name}] {label}s ({len(rows)})**"]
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
            lines.append(
                f"- **#{r['id']}** {r['title']}{extra} — @{r['author_display']}{_source_link_suffix(r, link_label)}"
            )
        return "\n".join(lines)

    def _build_rules_text(self, slug: str) -> str:
        rules = self.engine.memory.list_rules(include_history=False, project_slug=slug)
        if not rules:
            return "当前项目暂无生效的 Procedural Memory 规则，使用 `/rule <规则描述>` 添加。"
        lines = ["**当前生效的 Procedural Memory 过滤规则（支持随时回滚）：**"]
        for r in rules[:12]:
            kws = ", ".join(r.get("pattern_keywords") or [])
            lines.append(f"- **#{r['id']} v{r['version']}** `[{r['rule_type']}]` {r['title']}（词: `{kws}`）")
        return "\n".join(lines)

    def _build_bots_text(self, slug: str) -> str:
        groups = self.db.list_project_groups()
        lines = ["**当前运行中的 Beeper Multi-Bot 集群：**"]
        for g in groups:
            srcs = self._list_monitored_sources(project_slug=g["slug"])
            room_ok = "✅ 房间已连" if g.get("demo_chat_id") else "⏳ 未建房间"
            if g.get("matrix_configured"):
                id_txt = f"Matrix `{g.get('matrix_user_id')}` · left"
            else:
                id_txt = "Beeper local"
            here = " 👈 当前房间" if g["slug"] == slug else ""
            lines.append(
                f"- **`{g['slug']}`**（{g['name']} · 标签 `{g['beeper_tag']}` · {len(srcs)} 源 · {room_ok} · {id_txt}）{here}"
            )
        lines.append("\n> 💡 发送 `/newbot <slug> <github|github_user|x|discord> <目标>` 可随时孵化新 Bot；`/matrix bind` 可为单个 Bot 绑定独立 Matrix 左侧身份。")
        return "\n".join(lines)

    async def _handle_matrix_command(self, slug: str, group_name: str, group: dict[str, Any], args: str) -> str:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else "status"
        target_room = (group.get("demo_chat_id") or "").strip()
        usage = "Usage: `/matrix [status|bind <homeserver> <@bot:domain> <token>|test|invite|unbind]`"
        if sub != "bind" and len(parts) > 1:
            return usage

        if sub == "status":
            creds = self.matrix_bot.get_credentials(slug)
            if self.matrix_bot.is_configured(slug):
                return (
                    f"**[{group_name}] Matrix Identity: ACTIVE (LEFT-side replies)**\n"
                    f"- Homeserver: `{creds['homeserver']}`\n"
                    f"- Bot User ID: `{creds['user_id']}`\n"
                    f"- Access Token: configured (masked)\n"
                    f"- Actions: `/matrix test` · `/matrix invite` · `/matrix unbind`"
                )
            return (
                f"**[{group_name}] Matrix Identity: NOT CONFIGURED** (currently replying via Beeper Local API).\n"
                f"- Bind a dedicated Matrix bot account so `{group_name}` replies on the **LEFT** with its own name & avatar:\n"
                f"  `/matrix bind https://matrix.org @my_{slug.replace('-', '_')}_bot:matrix.org <access_token>`\n"
                f"- Or set `MATRIX_HOMESERVER`, `MATRIX_BOT_{slug.upper().replace('-', '_')}_USER_ID`, and `MATRIX_BOT_{slug.upper().replace('-', '_')}_ACCESS_TOKEN` in `.env`."
            )

        if sub in ("unbind", "clear", "reset"):
            self.db.update_project_group(slug, matrix_homeserver="", matrix_user_id="", matrix_access_token="")
            return f"Cleared Matrix bot identity for **[{group_name}]**. Reverted to Beeper Local API."

        if sub == "bind":
            if len(parts) != 4:
                return "Usage: `/matrix bind <homeserver_url> <@bot:domain> <access_token>` (e.g. `/matrix bind https://matrix.org @hypit_bot:matrix.org syt_...`)"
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
                    f"Saved Matrix credentials for **[{group_name}]** (`{user_id}` on `{homeserver}`), "
                    f"but verification failed: {verify.get('message', 'unknown error')}. "
                    f"Check token/homeserver or run `/matrix unbind`."
                )
            # Best-effort display name, avatar & join sync
            ic = (group.get("icon") or "").strip()
            await self.matrix_bot.set_display_name(slug, f"{ic} {group_name}".strip())
            try:
                main_png = generate_bot_avatar(slug, ic, self.db.db_path.parent / "avatars", variant="main")
                await self.matrix_bot.set_avatar_from_file(slug, main_png)
            except Exception:
                pass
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
                f"**[{group_name}] Matrix identity bound & verified!**\n"
                f"- User ID: `{verify.get('user_id', user_id)}`\n"
                f"- Homeserver: `{homeserver}`{join_note}"
            )

        if sub == "test":
            if not self.matrix_bot.is_configured(slug):
                return "Matrix bot identity not configured yet. Run `/matrix bind <homeserver> <@bot:domain> <token>` first."
            verify = await self.matrix_bot.verify_identity(slug)
            if not verify.get("ok"):
                return f"Matrix verification failed: {verify.get('message', 'unknown error')}"
            if target_room:
                sres = await self.matrix_bot.send_message(
                    slug, target_room, f"**{group_name}** Matrix identity test passed for `{verify.get('user_id')}`."
                )
                if sres.get("ok"):
                    return ""
                return f"Verified `{verify.get('user_id')}`, but sending into room failed: {sres.get('message', '')}. Invite the bot in Beeper Desktop first."
            return f"Matrix identity verified: `{verify.get('user_id')}` on `{verify.get('homeserver')}`."

        if sub == "invite":
            if not self.matrix_bot.is_configured(slug):
                return "Matrix bot identity not configured yet. Run `/matrix bind <homeserver> <@bot:domain> <token>` first."
            if not target_room:
                return "先用 `/project setup` 建立 Beeper 会话。"
            creds = self.matrix_bot.get_credentials(slug)
            uid = creds["user_id"]
            invite = await self.beeper.invite_matrix_user(target_room, uid)
            joined = await self.matrix_bot.join_room(slug, target_room)
            result = "已加入 Beeper 会话。" if joined.get("ok") else (invite.get("message") or joined.get("message", "加入失败。"))
            return f"**[{group_name}] Matrix (`{uid}`)** · {result}"

        return usage

    async def stream_execute_chat_command(
        self, text: str, *, project_slug: str | None = None, chat_id: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a slash command or freeform query, yielding Codex-style step/CoT/content_delta/done events."""
        cmd = normalize_leading_slash(text.strip())
        low = cmd.lower()
        group = (
            self.db.get_project_group(project_slug)
            if project_slug
            else (self.db.get_project_group_by_chat_id(chat_id) if chat_id else None)
        )
        if project_slug and not group:
            yield {"type": "done", "reply": f"项目 `{project_slug}` 不存在。", "thought": ""}
            return
        if chat_id and not group:
            yield {"type": "done", "reply": "这条 Beeper 会话尚未绑定项目。", "thought": ""}
            return
        group = group or self.db.get_active_project_group()
        slug = group["slug"]
        group_name = group["name"]
        ic = group.get("icon") or ""

        if is_retired_alias(cmd):
            yield {"type": "done", "reply": SLASH_COMMAND_HINT, "thought": ""}
            return

        clear_commands = ("/clear", "/clear-history")
        if low == "/clear":
            if chat_id:
                result = await self._clear_scoped_history(
                    slug, clear_beeper=True, post_welcome=False, conversation_room=chat_id,
                )
                committed = bool(result.get("rotation_committed"))
                reply = "" if committed else f"清空对话失败。{result['message']}"
            else:
                self.db.clear_command_history(slug)
                committed = True
                reply = "已清空当前对话。"
            event = {"type": "done", "reply": reply, "thought": "", "handled": True}
            if committed:
                event["conversation_cleared"] = True
            yield event
            return
        if low in ("/clear-history", "清空历史"):
            result = await self.clear_project_and_rooms(slug, clear_beeper=True, post_welcome=True)
            if result.get("rotation_committed") and chat_id:
                reply = ""  # The replacement room owns the welcome.
            elif result["ok"]:
                reply = "已清空当前项目历史。"
                if result.get("rotation_committed"):
                    reply += "已切换到新的 Beeper 会话。"
            elif result.get("rotation_committed"):
                reply = f"已清空当前项目历史。{result['message']}"
            else:
                reply = f"清空历史失败：{result['message']}"
            yield {"type": "done", "reply": reply, "thought": "", "handled": True}
            return
        if low and (name := low.split(maxsplit=1)[0].lstrip("/")) in ("clear", "clear-history"):
            if low.startswith("/") or low == name:
                yield {"type": "done", "reply": self._clear_usage(name), "thought": ""}
                return

        matches: list[str] = []
        command_with_args = re.fullmatch(r"/([a-z][a-z0-9-]{0,23})(\s+\S.*)", cmd, flags=re.IGNORECASE | re.DOTALL)
        if command_with_args and (name := command_with_args[1].lower()) not in SLASH_COMMANDS:
            matches = difflib.get_close_matches(name, SLASH_COMMANDS, n=2, cutoff=0.75)
            if len(matches) == 1 and f"/{matches[0]}" in clear_commands:
                yield {"type": "done", "reply": self._clear_usage(matches[0]), "thought": ""}
                return
            if len(matches) == 1 and matches[0] in {
                "ask", "bots", "brief", "briefing", "help", "inbox", "issues", "links", "projects", "prs",
                "repos", "rules", "search", "sources", "status", "topic", "topics", "updates",
            }:
                cmd = f"/{matches[0]}{command_with_args[2]}"
                low = cmd.lower()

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

        # /, /?, or /help [command]
        if low in ("/", "/?", "/help", "help", "帮助", "命令", "指令"):
            yield {"type": "done", "reply": self._build_help_text(group_name), "thought": ""}
            return
        help_topic_match = re.match(r"^/(?:help|\?)\s+(\S+)$", cmd, flags=re.IGNORECASE)
        if help_topic_match:
            topic = help_topic_match.group(1)
            name = topic.removeprefix("/").lower()
            if f"/{name}" in clear_commands:
                reply = self._clear_usage(name)
            else:
                reply = self._build_help_text(group_name, topic=topic)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /matrix [status|bind|test|invite|unbind]
        matrix_match = re.match(r"^/matrix(?:\s+(.*))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if matrix_match:
            args = (matrix_match.group(1) or "").strip()
            parts = args.split()
            if (len(parts) == 4 and parts[0].lower() == "bind") or args.lower() in ("test", "invite"):
                yield {"type": "step", "text": "Contacting Matrix homeserver…"}
            reply = await self._handle_matrix_command(slug, group_name, group, args)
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
            if mode in ("on", "off"):
                self.engine.set_project_notifications_enabled(slug, enabled=(mode == "on"))
                reply = f"`[{group_name}]` auto-push notifications: **{mode.upper()}**."
            else:
                state = "ON" if self.engine.project_notifications_enabled(slug) else "OFF"
                reply = f"`[{group_name}]` auto-push notifications: **{state}** (use `/notify on` or `/notify off`)."
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        project_match = re.fullmatch(r"/project(?:\s+(.*))?", cmd, flags=re.IGNORECASE)
        if project_match or low == "/projects":
            args = (project_match[1] or "") if project_match else "list"
            if args.lower().startswith(("create ", "setup")):
                yield {"type": "step", "text": "Preparing project and Beeper rooms…"}
            try:
                reply = await self._handle_project_command(args, slug)
            except (ProjectNotFound, ValueError) as exc:
                reply = str(exc)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        if low in ("/links", "links", "资源链接"):
            yield {"type": "done", "reply": self._build_links_text(slug, group_name), "thought": ""}
            return

        link_match = re.fullmatch(r"/link\s+(\S+)(?:\s+(.+))?", cmd, flags=re.IGNORECASE)
        if link_match:
            try:
                link = await self.projects.add_link(slug, link_match[1], label=link_match[2] or "")
                self.invalidate_completions()
                self.command_room.invalidate_context_cache(slug)
                detail = "已启用监控，可用 `/sync` 拉取。" if link.get("monitoring") else "已保存为项目参考资料。"
                reply = f"**{group_name}** · 链接 #{link['id']} · {link['platform']}\n{link['url']}\n{detail}"
            except ValueError as exc:
                reply = str(exc)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        inbox_match = re.fullmatch(r"/inbox(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if inbox_match or low in ("inbox", "收件箱"):
            inbox = self._build_inbox_text(slug, group_name)
            if inbox_match and (question := inbox_match[1]):
                async for event in _stream_with_context(question, inbox, "正在查看项目收件箱…"):
                    yield event
                return
            yield {"type": "done", "reply": inbox, "thought": ""}
            return

        updates_match = re.fullmatch(r"/updates(?:\s+(\S+))?", cmd, flags=re.IGNORECASE)
        if updates_match:
            platform = (updates_match[1] or "all").lower()
            reply = self._build_updates_text(slug, group_name, platform)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        github_match = re.fullmatch(r"/open\s+github(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if github_match:
            reply = "\n\n".join(self._build_prs_or_issues_text(slug, group_name, kind, lim=4) for kind in ("prs", "issues"))
            if question := github_match[1]:
                async for event in _stream_with_context(question, reply, "正在查看项目的 GitHub 动态…"):
                    yield event
                return
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        open_match = re.fullmatch(r"/open\s+(?:(signal)\s+)?#?([0-9]{1,19})", cmd, flags=re.IGNORECASE)
        if open_match or low == "/open":
            item_id = self._parse_command_id(open_match[2]) if open_match else None
            if item_id is None:
                reply = self._build_help_text(group_name, topic="open")
            else:
                reply = await self._open_project_source(slug, item_id, is_signal=bool(open_match[1]))
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        unlink_match = re.fullmatch(r"/unlink\s+#?(\d{1,19})", cmd, flags=re.IGNORECASE)
        if unlink_match and (link_id := self._parse_command_id(unlink_match[1])):
            removed = self.projects.remove_link(slug, link_id)
            if removed:
                self.command_room.invalidate_context_cache(slug)
            reply = f"已从 **{group_name}** 移除链接 #{link_id}。" if removed else "当前项目没有这项链接。"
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
                    reply = f"已将默认活跃项目组切换为 `{g['name']}`（标签 `{g['beeper_tag']}`）。提示：每个 Bot 房间都可独立并发交互。"
                except Exception as exc:
                    reply = f"切换项目组失败：{exc}"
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

        # Existing /newbot aliases the project creation flow.
        newbot_match = re.fullmatch(r"/newbot\s+([a-zA-Z0-9_-]+)(?:\s+(\S+)\s+(.+))?", cmd, flags=re.IGNORECASE)
        if newbot_match:
            yield {"type": "step", "text": "Preparing project and Beeper rooms…"}
            try:
                target = newbot_match[1].lower()
                reply = await self._handle_project_command(f"create {target}", slug)
                if newbot_match[2]:
                    reply += "\n" + await self._add_monitored_source(target, newbot_match[2].lower(), newbot_match[3])
            except (ProjectNotFound, ValueError) as exc:
                reply = str(exc)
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
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", trailing_q):
                reply = self._build_one_repo_text(slug, group_name, trailing_q)
                yield {"type": "done", "reply": reply, "thought": ""}
                return
            repos_txt = self._build_repos_text(slug, group_name)
            if trailing_q:
                async for ev in _stream_with_context(trailing_q, repos_txt, "Analyzing the last synced GitHub repositories…"):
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
        unwatch_match = re.fullmatch(r"/unwatch\s+(#?)(\S+)", cmd, flags=re.IGNORECASE)
        if unwatch_match:
            id_only, token = unwatch_match.groups()
            source_id = self._parse_command_id(token)
            with self.db.connect() as conn:
                row = None
                if source_id is not None:
                    row = conn.execute(
                        "SELECT id, source_type, identifier FROM monitored_sources WHERE project_slug = ? AND id = ?",
                        (slug, source_id),
                    ).fetchone()
                candidates = []
                if row is None and not id_only:
                    clean = normalize_x_handle(token)
                    candidates = conn.execute(
                        """SELECT id, source_type, identifier FROM monitored_sources
                           WHERE project_slug = ? AND identifier COLLATE NOCASE IN (?, ?) ORDER BY id LIMIT 2""",
                        (slug, token, clean),
                    ).fetchall()
                    if len(candidates) == 1:
                        row = candidates[0]
                if row:
                    conn.execute("DELETE FROM monitored_sources WHERE id = ?", (row["id"],))
                    reply = f"已移除监控源 **#{row['id']}**（`{row['source_type']}` `{row['identifier']}`）。"
                elif candidates:
                    reply = "有多个监控源使用同一标识。用 `/sources` 查看编号，再用 `/unwatch #编号`。"
                else:
                    reply = f"未找到监控源 `{token}`，发送 `/sources` 查看编号。"
            if row:
                self.invalidate_completions()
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
        sync_match = re.fullmatch(r"/sync(?:\s+(all))?", cmd, flags=re.IGNORECASE)
        if sync_match or low in ("sync", "同步"):
            sync_all = bool(sync_match and sync_match[1])
            yield {"type": "step", "text": f"Syncing {'all bots' if sync_all else group_name}…"}
            res = await self.run_sync_cycle_once(project_slug=None if sync_all else slug)
            sync_info = res.get("sync") or {}
            synced = sync_info.get("synced_sources") or []
            errs = sync_info.get("errors") or []
            lines = [
                f"**[{'all' if sync_all else group_name}]** synced {len(synced)} source(s) · +{sync_info.get('inserted', 0)} new."
            ]
            for item in synced:
                note = f" ({item['note']})" if item.get("note") else ""
                p_label = f"[{item.get('project_slug', slug)}] " if sync_all else ""
                lines.append(f"- {p_label}`{item['identifier']}`: {item['fetched']} fetched / +{item['inserted']} new{note}")
            for err in errs:
                lines.append(f"- ⚠️ `{err.get('source')}`: {err.get('error')}")
            lines.append("Use `/prs`, `/issues`, `/topics`, or `/brief` to view.")
            yield {"type": "done", "reply": "\n".join(lines), "thought": ""}
            return

        # /brief [question], including the previous name and common typo.
        brief_match = re.fullmatch(r"/(?:brief(?:ing)?|breif)(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if brief_match or low in ("briefing", "简报"):
            trailing_q = (brief_match.group(1) or "").strip() if brief_match else ""
            if trailing_q:
                yield {"type": "step", "text": "Loading Signal-First daily briefing…"}
                brief_ctx = self._build_briefing_context(slug, group_name)
                async for ev in _stream_with_context(trailing_q, brief_ctx, "Reasoning over daily briefing…"):
                    yield ev
                return
            yield {"type": "done", "reply": self.engine.format_briefing(slug, group_name), "thought": ""}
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
        topic_detail_match = re.fullmatch(r"/topic\s+#?(\d{1,19})(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if topic_detail_match and (tid := self._parse_command_id(topic_detail_match[1])):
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
                if toks[0].isdigit() or re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", toks[0]):
                    count = self._parse_command_id(toks[0])
                    if count is None:
                        reply = f"用 `/{kind} <正整数>` 查看最近记录，或在命令后输入问题。"
                        yield {"type": "done", "reply": reply, "thought": ""}
                        return
                    lim = min(count, 20)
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
        if low == "/search":
            yield {"type": "done", "reply": "输入 `/search <关键词>`，在这个项目的消息与议题中搜索。", "thought": ""}
            return
        search_match = re.match(r"^/search\s+(.+)$", cmd, flags=re.IGNORECASE)
        if search_match:
            kw = search_match.group(1).strip()
            escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            with self.db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, project_slug, source_type, external_id, author_display, title, url, chat_id,
                           metadata_json, is_sandbox
                    FROM raw_messages
                    WHERE project_slug = ? AND (title LIKE ? ESCAPE '\\' OR original_content LIKE ? ESCAPE '\\'
                      OR channel_name LIKE ? ESCAPE '\\' OR author_display LIKE ? ESCAPE '\\')
                    ORDER BY created_at DESC, id DESC LIMIT 10
                    """,
                    (slug, like, like, like, like),
                ).fetchall()
            if not rows:
                reply = f"在 `[{group_name}]` 中未搜索到包含 `{kw}` 的记录。"
            else:
                lines = [f"**`[{group_name}]` 搜索 `{kw}` 命中 {len(rows)} 条：**"]
                for r in rows:
                    lines.append(
                        f"- **#{r['id']}** `{r['source_type']}` {r['title'][:70]} · {r['author_display']}"
                        f"{_source_link_suffix(r)}"
                    )
                original = next((row for row in rows if signal_source_url(row)), None)
                if original:
                    lines.append(f"\n`/open signal {original['id']}` 看原文")
                reply = "\n".join(lines)
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /rules [question]
        rules_match = re.match(r"^/rules(?:\s+(.+))?$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if rules_match or low in ("rules", "规则"):
            rules_txt = self._build_rules_text(slug)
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
                project_slug=slug,
            )
            r = res["rule"]
            reply = (
                f"已将规则写入 Procedural Memory **v{r['version']}**（`{r['rule_type']}`）：\n"
                f"- 标题：{r['title']}\n- 关键词：{', '.join(r['pattern_keywords'])}"
            )
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        if low == "/draft":
            yield {"type": "done", "reply": "用 `/draft <议题 ID> <拟稿要求>` 生成草稿。用 `/inbox` 查找议题。", "thought": ""}
            return

        # An exact action on its own or before a channel is explicit. Prose stays a draft note.
        draft_match = re.fullmatch(r"/draft\s+#?([0-9]{1,19})(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if draft_match and (tid := self._parse_command_id(draft_match[1])):
            reason = draft_match[2] or ""
            action, channel = "reply", "auto"
            actions = ("reply", "adopt", "snooze", "decline", "clarify")
            channels = ("auto", "discord", "x", "github", "reddit")
            words = reason.split(maxsplit=2)
            if words:
                first = words[0].lower()
                second = words[1].lower() if len(words) > 1 else ""
                if first in actions and (not second or second in channels):
                    action, channel = first, second or "auto"
                    reason = words[2] if len(words) == 3 else ""
                elif first in channels:
                    channel = first
                    reason = reason.split(maxsplit=1)[1] if len(words) > 1 else ""
                elif len(words) == 1 and difflib.get_close_matches(first, actions, n=1, cutoff=0.82):
                    yield {"type": "done", "reply": f"`/draft {tid}` 生成草稿。可以加上 `adopt`、`snooze`、`decline` 或 `clarify`。", "thought": ""}
                    return
            yield {"type": "step", "text": "正在拟稿…"}
            try:
                res = await self.engine.act_and_draft(
                    topic_id=tid,
                    action_type=action,
                    channel=channel,
                    reason=reason,
                    push_to_beeper=True,
                    project_slug=slug,
                )
                draft = res.get("draft") or {}
                quoted = "\n".join(f"> {line}" for line in draft.get("content", "").splitlines())
                reply = (
                    f"**议题 #{tid} · {draft.get('channel', channel)} 草稿**\n"
                    f"{draft.get('beeper_push_status', '')}\n\n{quoted}"
                )
            except Exception as exc:
                reply = f"生成草稿失败：{exc}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /snooze <topic_id> [reason]
        snooze_match = re.fullmatch(r"/snooze\s+#?(\d{1,19})(?:\s+(.+))?", cmd, flags=re.IGNORECASE | re.DOTALL)
        if snooze_match and (tid := self._parse_command_id(snooze_match[1])):
            reason = (snooze_match.group(2) or "暂缓 / 下个版本再看").strip()
            try:
                res = await self.engine.snooze_topic(tid, reason=reason, project_slug=slug)
                reply = f"已休眠议题 #{tid}（原因：{reason}）。{res.get('beeper_reminder', '')}"
            except Exception as exc:
                reply = f"休眠失败：{exc}"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /resolve or /adopt <topic_id>
        resolve_match = re.fullmatch(r"/(?:resolve|adopt)\s+#?(\d{1,19})", cmd, flags=re.IGNORECASE)
        if resolve_match and (tid := self._parse_command_id(resolve_match[1])):
            with self.db.connect() as conn:
                cur = conn.execute(
                    "UPDATE topics SET status = 'adopted', updated_at = ? WHERE id = ? AND project_slug = ?",
                    (utcnow_iso(), tid, slug),
                )
            if cur.rowcount == 0:
                reply = f"未找到议题 #{tid}。"
            else:
                reply = f"已将议题 **#{tid}** 标记为 `adopted`（已采纳/解决）。"
            yield {"type": "done", "reply": reply, "thought": ""}
            return

        # /ask <question> — explicit agent_01 contextual Q&A with CoT streaming
        ask_match = re.match(r"^/ask\s+(.+)$", cmd, flags=re.IGNORECASE | re.DOTALL)
        if ask_match:
            question = ask_match.group(1).strip()
            async for ev in self.command_room.stream_handle_command(question, project_slug=slug):
                yield ev
            return

        # Unknown slash command -> suggest close matches + help
        if cmd.startswith("/"):
            token = cmd.split(maxsplit=1)[0][1:]
            name = token.lower()
            if name in SLASH_COMMANDS:
                reply = self._build_help_text(group_name, topic=name)
            elif re.fullmatch(r"[a-z][a-z0-9-]{0,23}", name):
                close = matches or difflib.get_close_matches(name, SLASH_COMMANDS, n=3, cutoff=0.45)
                hint = (" Did you mean: " + ", ".join(f"`/{c}`" for c in close) + "?") if close else ""
                reply = f"Unknown command `/{token}`.{hint}\n用 `/help` 查看常用命令。"
            else:
                reply = "无法识别这条指令。用 `/help` 查看命令，或用 `/ask <问题>` 提问。"
            yield {"type": "done", "reply": reply, "thought": ""}
            return
        if not cmd:
            yield {"type": "done", "reply": "输入 `/help` 查看命令，或直接提出问题。", "thought": ""}
            return

        # Fallback: stream natural language directly to agent_01-powered CommandRoom scoped to this bot
        async for ev in self.command_room.stream_handle_command(cmd, project_slug=slug):
            yield ev

    @staticmethod
    def _clear_usage(command: str) -> str:
        if command == "clear-history":
            return (
                "发送 `/clear-history` 清空当前项目已收集的消息、议题、草稿和对话历史。"
                "已绑定的 Beeper 会话会轮换。项目配置和监控来源保留。只清空对话请用 `/clear`。"
            )
        return (
            "发送 `/clear` 清空当前项目的对话。网页和终端只清理对话记录。"
            "在项目的 Beeper 指令会话中执行时，会打开新的空会话。消息来源、议题、草稿和项目配置保留。"
            "清理项目数据请用 `/clear-history`。"
        )

    @staticmethod
    def _parse_command_id(value: str) -> int | None:
        if not re.fullmatch(r"\d{1,19}", value):
            return None
        number = int(value)
        return number if 0 < number <= 2**63 - 1 else None

    def _build_updates_text(
        self, slug: str, group_name: str, platform: str, *, include_comments: bool = True,
    ) -> str:
        if platform != "all" and platform not in UPDATE_PLATFORMS:
            choices = "|".join(("all", *UPDATE_PLATFORMS))
            return f"当前不支持这个平台。用 `/updates [{choices}]` 查看用户报告。"
        mixed = platform == "all"
        community_view = platform not in ("all", "github")
        feedback = self.engine.list_product_feedback(
            slug, platform=platform, report_limit=0 if community_view else 5,
            comment_limit=5 if community_view else 3 if mixed and include_comments else 0,
        )
        signals = feedback["comments"] if community_view else feedback["reports"]
        x_coverage = self._x_replies_coverage(slug) if platform == "x" else ""
        if not signals and not mixed:
            if platform == "reddit" and not self.engine.reddit.get_status()["oauth_configured"]:
                sources = self._list_monitored_sources(project_slug=slug)
                if any(s["source_type"] in ("reddit_subreddit", "reddit_keyword") for s in sources):
                    return "连接 Reddit 后即可读取讨论串中的用户评论。用 `/sources` 查看连接状态。"
            scope = platform_label(platform)
            label = "相关评论" if community_view else "产品问题"
            return f"{scope} 暂无已收录的{label}。{x_coverage or '用 `/sources` 查看已连接的来源。'}"
        heading = "近期产品问题" if mixed else f"{platform_label(platform)} {'评论' if community_view else '问题'}"
        lines = [f"**{group_name} · {heading}**"]
        lines.extend(self._update_rows(signals) if signals else ["暂无已收录的产品问题。"])
        comments = feedback["comments"] if mixed else []
        if comments:
            lines.extend(("", "**社区评论**", *self._update_rows(comments)))
        if mixed:
            counts = self.engine.feedback_platform_counts(slug)
            missing = [platform_label(source) for source in self.command_room.live_platform_counts(slug) if not counts.get(source)]
            if missing:
                lines.append("暂无已收录的用户报告 · " + "、".join(missing))
        if x_coverage:
            lines.append(x_coverage)
        first = next((signal["id"] for signal in (*signals, *comments) if signal["can_open"]), None)
        if first is not None:
            lines.append(f"\n`/open signal {first}` 看原文")
        return "\n".join(lines)

    def _build_community_comments_text(self, slug: str) -> str:
        comments = self.engine.list_product_feedback(slug, report_limit=0, comment_limit=4)["comments"]
        return "\n".join(self._update_rows(comments))

    @staticmethod
    def _update_rows(signals: list[dict[str, Any]]) -> list[str]:
        rows = []
        for signal in signals:
            source = platform_label(signal["platform"])
            date = signal["created_at"][:10]
            title = signal["title"]
            short_title = title if len(title) <= 95 else title[:94] + "…"
            rows.append(f"- **#{signal['id']}** · {source} · {date} · {short_title}{_source_link_suffix(signal)}")
        return rows

    def _x_replies_coverage(self, slug: str) -> str:
        sources = [source for source in self._list_monitored_sources(slug) if source["source_type"] == "x_handle"]
        if not sources:
            return ""
        statuses = {source["metadata"].get("reply_fetch_status") for source in sources}
        if not self.db.get_setting("x_bearer_token", "").strip() and statuses <= {None, "needs_credentials"}:
            return "读取帖子的回复需要连接 X API。"
        if statuses & {"unavailable", "needs_credentials"}:
            return "部分 X 帖子的回复暂时无法读取。"
        if "partial" in statuses:
            return "X 仅显示可读取的公开回复。"
        return ""

    def _build_one_repo_text(self, slug: str, group_name: str, repository: str) -> str:
        owner = repository.partition("/")[0].lower()
        monitored_owner = False
        found = None
        for source in self._list_monitored_sources(project_slug=slug):
            identifier = source["identifier"].lower()
            metadata = source.get("metadata") or {}
            if source["source_type"] == "github_repo" and identifier == repository.lower():
                found = metadata
                break
            if source["source_type"] == "github_user" and identifier == owner:
                monitored_owner = True
                for repo in metadata.get("top_repos") or []:
                    full_name = repo.get("full_name") or f"{owner}/{repo.get('name', '')}"
                    if full_name.lower() == repository.lower():
                        found = repo
                        break
        if found is None:
            if monitored_owner:
                return f"当前项目已监控 @{owner}，暂未保存 `{repository}` 的仓库概况。用 `/sync` 更新。"
            return f"当前项目未监控 `{repository}`。用 `/repos` 查看已有仓库，或用 `/watch github {repository}` 添加。"
        lines = [f"**{group_name} · {repository}**", f"https://github.com/{repository}"]
        stars = found.get("stars")
        issues = found.get("open_issues")
        facts = []
        if isinstance(stars, int):
            facts.append(f"{stars:,}★")
        if isinstance(issues, int):
            facts.append(f"{issues:,} 个待处理 Issue")
        if facts:
            lines.append(" · ".join(facts))
        return "\n".join(lines)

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
                final_reply = str(ev.get("reply") or "".join(content_parts)).removeprefix("🤖").lstrip(" ")
                if ev.get("conversation_cleared"):
                    return final_reply
                break
        if not final_reply:
            return ""
        if final_reply.startswith(BOT_MESSAGE_PREFIXES) or starts_markdown_block(final_reply):
            return final_reply
        return f"{BOT_ZERO_WIDTH_MARKER}{final_reply}"

    async def _add_monitored_source(self, project_slug: str, kind: str, target: str) -> str:
        source_type = ""
        identifier = ""
        display_name = ""
        description = ""
        url = ""
        meta: dict[str, Any] = {}

        if kind in ("x", "twitter", "x_handle"):
            handle = normalize_x_handle(target)
            if not handle:
                return "请提供有效的 X handle，例如 `/watch x @hypitai`"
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
                    return f"无法解析 Discord 邀请链接 `{target}`，请确认邀请码有效。"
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
                return "请提供有效的 GitHub 用户名，例如 `/watch github_user Vincentwei1021`"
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
            subreddit = re.fullmatch(r"r/([a-z0-9_]{2,21})(?:\s+(.+))?", target, flags=re.IGNORECASE)
            if subreddit:
                name, query = subreddit.groups()
                name = name.lower()
                url = f"https://www.reddit.com/r/{name}"
                if query:
                    source_type = "reddit_keyword"
                    identifier = f"subreddit:{name} {query}"
                    display_name = f"r/{name} · {query}"
                    url += "/search/?" + urlencode({"q": query, "restrict_sr": "on"})
                else:
                    source_type = "reddit_subreddit"
                    identifier = display_name = f"r/{name}"
            elif target.lower().startswith("r/"):
                return "请提供有效的 Reddit 社区名称，例如 `/watch reddit r/claudeskills video-shotcraft`。"
            else:
                source_type = "reddit_keyword"
                identifier = target
                display_name = f"Reddit · {target}"
            description = "Reddit 信号监控"
        else:
            return "不支持的来源类型，请使用：`github`、`github_user`、`x`、`discord` 或 `reddit`。"

        row = self.db.upsert_monitored_source(
            project_slug, source_type, identifier, display_name,
            description=description, url=url, metadata=meta,
        )
        self.invalidate_completions()
        tip = "发送 `/sync` 更新。"
        if source_type in ("reddit_subreddit", "reddit_keyword") and not self.engine.reddit.get_status()["oauth_configured"]:
            tip = "实时读取需要 Reddit OAuth 授权。"
        return f"已为 `[{project_slug}]` 添加监控源 **#{row['id']}**：`{source_type}` `{row['identifier']}`（{display_name}）。{tip}"
