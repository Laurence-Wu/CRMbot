from __future__ import annotations

import json
import re
from typing import Any

import httpx

from ..db import Database, utcnow_iso

DISCORD_API_BASE = "https://discord.com/api/v10"


def extract_discord_invite_code(raw: str) -> str:
    val = (raw or "").strip()
    m = re.search(r"(?:discord\.gg|discord\.com/invite)/([A-Za-z0-9\-]+)", val, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9\-]{4,32}", val) and not val.isdigit():
        return val
    return ""


class DiscordConnector:
    """Discord Guild / Community Server connector.

    1. Resolves public Discord server metadata (guild ID, name, member/online counts) via
       GET /api/v10/invites/{code}?with_counts=true (no token needed).
    2. When `discord_bot_token` is configured, reads recent messages from guild text/announcement
       channels directly via Discord REST API v10.
    3. Works alongside BeeperConnector (which handles Discord DMs / bridged channels via Beeper Desktop).
    """

    def __init__(self, database: Database):
        self.db = database

    def _bot_token(self) -> str:
        return self.db.get_setting("discord_bot_token", "").strip()

    async def fetch_invite_info(self, invite_code: str) -> dict[str, Any] | None:
        code = extract_discord_invite_code(invite_code)
        if not code:
            return None
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{DISCORD_API_BASE}/invites/{code}",
                    params={"with_counts": "true"},
                    headers={"User-Agent": "SignalFirstCRMbot/1.0"},
                )
                if resp.status_code != 200:
                    return None
                data = resp.json()
                guild = data.get("guild") or {}
                channel = data.get("channel") or {}
                return {
                    "invite_code": code,
                    "guild_id": str(guild.get("id") or ""),
                    "guild_name": guild.get("name") or "",
                    "description": guild.get("description") or "",
                    "member_count": data.get("approximate_member_count"),
                    "online_count": data.get("approximate_presence_count"),
                    "welcome_channel": channel.get("name") or "",
                    "welcome_channel_id": str(channel.get("id") or ""),
                    "url": f"https://discord.gg/{code}",
                }
        except Exception:
            return None

    async def fetch_server_bundle(
        self,
        guild_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        max_channels: int = 8,
        messages_per_channel: int = 12,
    ) -> dict[str, Any]:
        """Fetch live guild metadata (via invite) and channel messages (if DISCORD_BOT_TOKEN is configured)."""
        meta = dict(metadata or {})
        invite_code = str(meta.get("invite_code") or "").strip()
        if invite_code:
            invite_info = await self.fetch_invite_info(invite_code)
            if invite_info:
                meta["guild_name"] = invite_info.get("guild_name") or meta.get("guild_name") or ""
                meta["member_count"] = invite_info.get("member_count")
                meta["online_count"] = invite_info.get("online_count")
                meta["welcome_channel"] = invite_info.get("welcome_channel") or ""
                meta["welcome_channel_id"] = str(invite_info.get("welcome_channel_id") or "")
                if not guild_id and invite_info.get("guild_id"):
                    guild_id = invite_info["guild_id"]

        guild_name = str(meta.get("guild_name") or f"Guild {guild_id}")
        readable_channels: list[dict[str, str]] = []
        meta["readable_channels"] = readable_channels
        meta["scanned_channels"] = 0
        token = self._bot_token()
        if not token:
            return {
                "ok": True,
                "mode": "metadata_and_beeper",
                "guild_id": guild_id,
                "guild_name": guild_name,
                "metadata": meta,
                "messages": [],
                "note": "只同步服务器资料。配置有频道读取权限的 Discord Bot，或绑定本项目的 Beeper Discord 会话，才能读取聊天。",
            }

        headers = {"Authorization": f"Bot {token}", "User-Agent": "SignalFirstCRMbot/1.0"}
        items: list[dict[str, Any]] = []
        scanned_channels = 0
        async with httpx.AsyncClient(timeout=12.0) as client:
            ch_resp = await client.get(f"{DISCORD_API_BASE}/guilds/{guild_id}/channels", headers=headers)
            if ch_resp.status_code != 200:
                return {
                    "ok": False,
                    "mode": "bot_api",
                    "guild_id": guild_id,
                    "guild_name": guild_name,
                    "metadata": meta,
                    "messages": [],
                    "note": f"Discord Bot API 读取频道失败: HTTP {ch_resp.status_code}",
                }
            channels = ch_resp.json() if isinstance(ch_resp.json(), list) else []
            text_channels = [c for c in channels if c.get("type") in (0, 5)][:max_channels]
            for ch in text_channels:
                cid = str(ch.get("id") or "")
                cname = str(ch.get("name") or cid)
                if not cid:
                    continue
                scanned_channels += 1
                try:
                    m_resp = await client.get(
                        f"{DISCORD_API_BASE}/channels/{cid}/messages",
                        headers=headers,
                        params={"limit": messages_per_channel},
                    )
                    if m_resp.status_code != 200:
                        continue
                    raw_msgs = m_resp.json()
                except (httpx.RequestError, ValueError):
                    continue
                if not isinstance(raw_msgs, list) or any(not isinstance(msg, dict) for msg in raw_msgs):
                    continue
                readable_channels.append({"id": cid, "name": cname})
                for msg in raw_msgs:
                    author = msg.get("author") or {}
                    if author.get("bot"):
                        continue
                    content = (msg.get("content") or "").strip()
                    if not content:
                        continue
                    mid = str(msg.get("id") or "")
                    uname = author.get("username") or "unknown"
                    dname = author.get("global_name") or uname
                    items.append(
                        {
                            "source_type": "discord",
                            "external_id": f"discord_guild_{guild_id}_{mid}",
                            "channel_name": f"Discord #{cname} ({guild_name})",
                            "chat_id": "",
                            "url": f"https://discord.com/channels/{guild_id}/{cid}/{mid}",
                            "author_handle": f"@{uname}",
                            "author_display": dname,
                            "title": f"[#{cname}] {content.splitlines()[0][:72]}",
                            "content": content,
                            "created_at": msg.get("timestamp") or utcnow_iso(),
                            "metadata": {
                                "guild_id": guild_id,
                                "guild_name": guild_name,
                                "discord_channel_id": cid,
                                "discord_channel_name": cname,
                                "via": "discord_bot_api",
                            },
                        }
                    )

        meta["scanned_channels"] = scanned_channels
        return {
            "ok": True,
            "mode": "bot_api",
            "guild_id": guild_id,
            "guild_name": guild_name,
            "metadata": meta,
            "messages": items,
            "note": f"Discord Bot API 已读取 {len(readable_channels)}/{scanned_channels} 个文字频道，拉取 {len(items)} 条消息。",
        }

    def get_status(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, identifier, display_name, url, metadata_json, last_synced_at FROM monitored_sources WHERE source_type = 'discord_server' AND enabled = 1"
            ).fetchall()
        servers = []
        for r in rows:
            meta = json.loads(r["metadata_json"] or "{}")
            servers.append(
                {
                    "id": r["id"],
                    "guild_id": r["identifier"],
                    "display_name": r["display_name"],
                    "url": r["url"],
                    "invite_code": meta.get("invite_code", ""),
                    "member_count": meta.get("member_count"),
                    "online_count": meta.get("online_count"),
                    "last_synced_at": r["last_synced_at"],
                }
            )
        return {
            "bot_token_configured": bool(self._bot_token()),
            "monitored_servers": servers,
            "count": len(servers),
        }
