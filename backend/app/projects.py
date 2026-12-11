from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from .connectors.discord_conn import DiscordConnector
from .db import Database, utcnow_iso


class ProjectNotFound(LookupError):
    pass


_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?\Z")
_GITHUB_OWNER = re.compile(r"[a-z0-9][a-z0-9-]{0,38}\Z", re.IGNORECASE)
_GITHUB_REPO = re.compile(r"[a-z0-9_.-]{1,100}\Z", re.IGNORECASE)
_X_HANDLE = re.compile(r"[a-z0-9_]{1,15}\Z", re.IGNORECASE)
_REDDIT_SUB = re.compile(r"[a-z0-9_]{2,21}\Z", re.IGNORECASE)
_DISCORD_ID = re.compile(r"[0-9]{16,22}\Z")
_DISCORD_INVITE = re.compile(r"[a-z0-9-]{1,32}\Z", re.IGNORECASE)
_DISCORD_CHANNEL_LINK = re.compile(r"https?://(?:www\.)?discord\.com/channels/(\d{16,22})/(\d{16,22})(?:[/?#].*)?\Z")
_ACCESS_RANK = {"reference": 0, "pending": 1, "readable": 2}
_GITHUB_PAGES = {
    "about", "apps", "business", "codespaces", "collections", "enterprise", "explore", "features",
    "issues", "join", "login", "logout", "marketplace", "new", "notifications", "orgs", "pulls",
    "search", "security", "settings", "sponsors", "stars", "topics", "trending", "users",
}
_X_PAGES = {"compose", "explore", "home", "i", "intent", "messages", "notifications", "search", "settings", "share"}
_CREDENTIAL_FIELDS = {"access_token", "api_key", "apikey", "auth_token", "password", "private_token", "secret", "token"}
_SOURCE_PLATFORMS = {
    "github_repo": "github", "github_user": "github", "github_issue": "github", "github_pr": "github",
    "x_handle": "x", "x_post": "x", "beeper_x": "x", "discord_server": "discord", "beeper_discord": "discord",
    "discord_message": "discord", "reddit_subreddit": "reddit", "reddit_keyword": "reddit", "reddit_post": "reddit",
    "slack_message": "slack", "telegram_message": "telegram",
}
_LINK_SELECT = """
    SELECT link.id, link.project_slug, link.url, link.label, link.platform, link.source_id, link.created_at,
           source.source_type, source.identifier AS source_identifier, COALESCE(source.enabled, 0) AS monitoring
    FROM project_links AS link
    LEFT JOIN monitored_sources AS source ON source.id = link.source_id AND source.project_slug = link.project_slug
"""


def normalize_project_slug(raw: str) -> str:
    slug = raw.strip().lower()
    if not _SLUG.fullmatch(slug):
        raise ValueError("项目 ID 须为 1–63 个英文字母、数字、连字符或下划线，并以字母或数字起止。")
    return slug


def platform_for_source(source_type: str) -> str:
    return _SOURCE_PLATFORMS.get(source_type, source_type)


def source_types_for_platform(platform: str) -> tuple[str, ...]:
    return (platform, *(source for source, mapped in _SOURCE_PLATFORMS.items() if mapped == platform))


@dataclass(frozen=True)
class MonitorTarget:
    source_type: str
    identifier: str
    display_name: str
    description: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LinkTarget:
    url: str
    platform: str
    monitor: MonitorTarget | None = None
    discord_invite: bool = False


def infer_link(raw_url: str) -> LinkTarget:
    """Identify collector roots. Individual items and other websites remain references."""
    url = raw_url.strip()
    if not url or len(url) > 4096 or any(c.isspace() or ord(c) < 32 or c in "\\<>" for c in url):
        raise ValueError("请输入有效的网址。")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("请输入有效的网址。") from None
    if parsed.scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None:
        raise ValueError("链接须使用不含登录凭据的 HTTP 或 HTTPS 网址。")
    if any(name.lower() in _CREDENTIAL_FIELDS for name, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("请移除网址中的访问凭据后重新添加。")

    host = host.lower().rstrip(".")
    if not host:
        raise ValueError("请输入有效的网址。")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and (parsed.scheme, port) not in {("http", 80), ("https", 443)}:
        netloc += f":{port}"
    normalized = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    parts = [unquote(part) for part in parsed.path.strip("/").split("/") if part]
    site = host.removeprefix("www.")
    native_port = port in (None, 80 if parsed.scheme == "http" else 443)
    if site in {"wechat.com", "weixin.qq.com"} or site.endswith((".wechat.com", ".weixin.qq.com")):
        raise ValueError("当前项目 Bot 不接入 WeChat 链接。")

    if site == "github.com":
        reference = LinkTarget(normalized, "github")
        if not native_port or not parts:
            return reference
        slug = parts[0].lower()
        if len(parts) == 2 and slug in {"orgs", "users"}:
            parts = parts[1:]
            slug = parts[0].lower()
        if slug in _GITHUB_PAGES or not _GITHUB_OWNER.fullmatch(slug):
            return reference
        if len(parts) == 1:
            return LinkTarget(f"https://github.com/{slug}", "github", MonitorTarget(
                "github_user", slug, slug, "GitHub public repositories", {"username": slug, "mode": "all_repos"},
            ))
        repo = parts[1].lower().removesuffix(".git")
        if len(parts) == 2 and repo not in {".", ".."} and _GITHUB_REPO.fullmatch(repo):
            name = f"{slug}/{repo}"
            return LinkTarget(f"https://github.com/{name}", "github", MonitorTarget(
                "github_repo", name, name, "GitHub Issues and pull requests",
            ))
        return reference

    if site in {"x.com", "twitter.com", "mobile.twitter.com"}:
        if native_port and len(parts) == 1:
            handle = parts[0].lstrip("@").lower()
            if handle not in _X_PAGES and _X_HANDLE.fullmatch(handle):
                return LinkTarget(f"https://x.com/{handle}", "x", MonitorTarget(
                    "x_handle", handle, f"@{handle}", "X public timeline",
                ))
        return LinkTarget(normalized, "x")

    if site in {"discord.gg", "discord.com", "discordapp.com"}:
        if native_port:
            invite = parts[0] if site == "discord.gg" and len(parts) == 1 else ""
            if len(parts) == 2 and parts[0].lower() == "invite" and site != "discord.gg":
                invite = parts[1]
            if _DISCORD_INVITE.fullmatch(invite):
                return LinkTarget(f"https://discord.gg/{invite}", "discord", discord_invite=True)
            if len(parts) == 2 and site != "discord.gg" and parts[0] == "channels" and _DISCORD_ID.fullmatch(parts[1]):
                guild_id = parts[1]
                return LinkTarget(f"https://discord.com/channels/{guild_id}", "discord", MonitorTarget(
                    "discord_server", guild_id, f"Discord {guild_id}", "Discord server feed",
                ))
        return LinkTarget(normalized, "discord")

    if site in {"reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com"}:
        if native_port and len(parts) == 2 and parts[0].lower() == "r" and _REDDIT_SUB.fullmatch(parts[1]):
            subreddit = f"r/{parts[1].lower()}"
            return LinkTarget(f"https://www.reddit.com/{subreddit}", "reddit", MonitorTarget(
                "reddit_subreddit", subreddit, subreddit, "Reddit subreddit feed",
            ))
        return LinkTarget(normalized, "reddit")

    if site in {"t.me", "telegram.me", "telegram.org"}:
        return LinkTarget(normalized, "telegram")
    if site == "slack.com" or site.endswith(".slack.com"):
        return LinkTarget(normalized, "slack")
    if site in {"docs.google.com", "drive.google.com"}:
        return LinkTarget(normalized, "google_docs")
    if site in {"notion.so", "notion.site"} or site.endswith(".notion.site"):
        return LinkTarget(normalized, "notion")
    return LinkTarget(normalized, "web")


class ProjectService:
    """Share one project identity, linked resources, and monitored sources across transports."""

    def __init__(self, database: Database, discord: DiscordConnector | None = None):
        self.db = database
        self.discord = discord if discord is not None else DiscordConnector(database)

    @staticmethod
    def _public_project(group: dict[str, Any]) -> dict[str, Any]:
        return {
            "slug": group["slug"],
            "bot_id": group["slug"],
            "name": group["name"],
            "description": group.get("description") or "",
            "is_active": bool(group.get("is_active")),
            "icon": group.get("icon") or "",
            "beeper_tag": group.get("beeper_tag") or "",
            "demo_chat_id": group.get("demo_chat_id") or "",
            "github_feed_chat_id": group.get("github_feed_chat_id") or "",
            "matrix_configured": bool(group.get("matrix_configured")),
        }

    def require_project(self, project_slug: str) -> dict[str, Any]:
        slug = project_slug.strip().lower()
        group = self.db.get_project_group(slug)
        if group is None:
            raise ProjectNotFound(f"未找到项目 {slug}")
        return self._public_project(group)

    def create_project(
        self,
        slug: str,
        name: str | None = None,
        *,
        description: str = "",
        query_keywords: str = "",
        activate: bool = False,
    ) -> dict[str, Any]:
        slug = normalize_project_slug(slug)
        self.db.create_project_group(
            slug=slug,
            name=(name or "").strip() or slug,
            description=description,
            query_keywords=query_keywords,
            activate=activate,
            preserve_existing=True,
        )
        return self.overview(slug)

    def list_projects(self) -> list[dict[str, Any]]:
        return [self._public_project(group) for group in self.db.list_project_groups()]

    def overview(self, project_slug: str) -> dict[str, Any]:
        project = self.require_project(project_slug)
        slug = project["slug"]
        with self.db.connect() as conn:
            links = [self._link_view(row) for row in conn.execute(
                _LINK_SELECT + " WHERE link.project_slug = ? ORDER BY link.id",
                (slug,),
            )]
            source_rows = list(conn.execute(
                """
                SELECT id, source_type, identifier, display_name, url, enabled, metadata_json, last_synced_at, last_read_ok
                FROM monitored_sources WHERE project_slug = ? ORDER BY id
                """,
                (slug,),
            ))
            sources = []
            source_metadata = {}
            for row in source_rows:
                source = dict(row)
                metadata = json.loads(source.pop("metadata_json") or "{}")
                if not isinstance(metadata, dict):
                    metadata = {}
                last_synced, last_read_ok = source.pop("last_synced_at"), source.pop("last_read_ok")
                metadata["message_readable"] = bool(last_synced if last_read_ok is None else last_read_ok)
                source_metadata[source["id"]] = metadata
                source["enabled"] = bool(source["enabled"])
                source["platform"] = platform_for_source(source["source_type"])
                sources.append(source)
            channels = [dict(row) for row in conn.execute(
                """
                SELECT id, project_slug, platform, channel_key, label, created_at
                FROM project_channel_bindings WHERE project_slug = ? ORDER BY id
                """,
                (slug,),
            )]
            configured = {row[0] for row in conn.execute(
                """SELECT key FROM settings WHERE trim(value) <> '' AND key IN
                   ('beeper_access_token', 'discord_bot_token', 'reddit_client_id', 'reddit_client_secret')"""
            )}
            received_bindings = set()
            if channels:
                received_bindings = {row[0] for row in conn.execute(
                    """SELECT DISTINCT json_extract(metadata_json, '$.binding_id') FROM raw_messages
                       WHERE project_slug = ? AND is_sandbox = 0 AND external_id LIKE 'gateway:%'""",
                    (slug,),
                )}
        platforms = {link["platform"] for link in links}
        platforms.update(source["platform"] for source in sources if source["enabled"])
        platforms.update(channel["platform"] for channel in channels)
        if project["demo_chat_id"] or project["github_feed_chat_id"]:
            platforms.add("beeper")
        platform_access = self._platform_access(sources, source_metadata, links, channels, configured, received_bindings)
        return {**project, "links": links, "sources": sources, "channels": channels,
                "platforms": sorted(platforms), "platform_access": platform_access}

    @staticmethod
    def _platform_access(
        sources: list[dict[str, Any]], source_metadata: dict[int, dict[str, Any]], links: list[dict[str, Any]],
        bindings: list[dict[str, Any]], configured: set[str], received_bindings: set[int],
    ) -> list[dict[str, Any]]:
        access: dict[str, dict[str, Any]] = {}
        discord_channels: dict[tuple[str, str], dict[str, Any]] = {}
        discord_servers: dict[str, str] = {}

        def add_platform(platform: str, status: str) -> None:
            current = access.get(platform)
            if current is None or _ACCESS_RANK[status] > _ACCESS_RANK[current["status"]]:
                access[platform] = {"platform": platform, "status": status, "channels": []}

        def add_discord(name: str, status: str, *, server: str = "", url: str = "", invite: bool = False) -> None:
            if not name:
                return
            key = (server.casefold(), name.casefold())
            current = discord_channels.get(key)
            if current is None or _ACCESS_RANK[status] > _ACCESS_RANK[current["status"]]:
                discord_channels[key] = {"name": name, "status": status, "server": server, "url": url}
                if invite:
                    discord_channels[key]["detail"] = "邀请频道"
            elif url and not current["url"]:
                current["url"] = url

        reddit_oauth = {"reddit_client_id", "reddit_client_secret"} <= configured
        for source in sources:
            if not source["enabled"]:
                continue
            platform, kind, identifier = source["platform"], source["source_type"], source["identifier"]
            meta = source_metadata[source["id"]]
            channel_data = meta.get("readable_channels")
            recorded = [
                channel for channel in (channel_data if isinstance(channel_data, list) else [])
                if isinstance(channel, dict) and channel.get("name")
            ]
            bridge = identifier.lower() == "auto" or identifier.startswith("!")
            discord_api = kind == "discord_server" or (kind == "beeper_discord" and not bridge)
            readable = meta.get("message_readable") is True
            if discord_api:
                readable = (readable and bool(recorded) and meta.get("sync_mode") == "bot_api"
                            and "discord_bot_token" in configured)
            elif kind in ("beeper_discord", "beeper_x") and bridge:
                readable = readable and bool(recorded) and "beeper_access_token" in configured
            elif platform == "reddit":
                readable = readable and reddit_oauth
            status = "readable" if readable else "pending"
            add_platform(platform, status)
            if platform != "discord":
                continue

            guild_id = str(meta.get("guild_id") or (identifier if discord_api else ""))
            server = str(meta.get("guild_name") or (source["display_name"] if discord_api else ""))
            if guild_id and server:
                discord_servers[guild_id] = server
            for channel in recorded:
                name = str(channel.get("name") or "").strip()
                if name:
                    add_discord("#" + name.lstrip("#"), status, server=server,
                                url=ProjectService._discord_url(guild_id, str(channel.get("id") or "")))
            if kind == "beeper_discord" and identifier.startswith("!") and not recorded:
                name = str(meta.get("discord_channel_name") or "").strip()
                add_discord("#" + name.lstrip("#") if name else source["display_name"], status, server=server)
            if discord_api and not readable:
                welcome = str(meta.get("welcome_channel") or "").strip()
                if welcome:
                    url = ProjectService._discord_url(guild_id, str(meta.get("welcome_channel_id") or ""))
                    add_discord("#" + welcome.lstrip("#"), "reference", server=server, url=url, invite=True)
                elif not recorded:
                    add_discord(server, "pending")

        for binding in bindings:
            status = "readable" if binding["id"] in received_bindings else "pending"
            add_platform(binding["platform"], status)
            if binding["platform"] == "discord":
                add_discord(binding["label"] or binding["channel_key"], status)
        for link in links:
            platform = link["platform"]
            if platform != "web":
                add_platform(platform, "reference")
            if platform != "discord" or link["monitoring"]:
                continue
            match = _DISCORD_CHANNEL_LINK.fullmatch(link["url"])
            if match and link["label"]:
                label = link["label"].removeprefix("Discord ")
                add_discord(label, "reference", server=discord_servers.get(match[1], ""), url=link["url"])
            elif not match:
                add_discord(link["label"] or "Discord", "reference", url=link["url"])

        if "discord" in access:
            readable_servers = {row["server"] for row in discord_channels.values() if row["status"] == "readable"}
            access["discord"]["channels"] = sorted(
                (row for row in discord_channels.values()
                 if row.get("detail") != "邀请频道" or row["server"] not in readable_servers),
                key=lambda row: (-_ACCESS_RANK[row["status"]], row["server"].casefold(), row["name"].casefold()),
            )
        if "reddit" in access and access["reddit"]["status"] == "pending" and not reddit_oauth:
            access["reddit"]["detail"] = "需要 Reddit OAuth 授权"
        return [access[platform] for platform in sorted(access)]

    @staticmethod
    def _discord_url(guild_id: str, channel_id: str) -> str:
        if _DISCORD_ID.fullmatch(guild_id) and _DISCORD_ID.fullmatch(channel_id):
            return f"https://discord.com/channels/{guild_id}/{channel_id}"
        return ""

    @staticmethod
    def _link_view(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["monitoring"] = bool(data["monitoring"])
        return data

    def list_links(self, project_slug: str) -> list[dict[str, Any]]:
        slug = self.require_project(project_slug)["slug"]
        with self.db.connect() as conn:
            return [self._link_view(row) for row in conn.execute(
                _LINK_SELECT + " WHERE link.project_slug = ? ORDER BY link.id",
                (slug,),
            )]

    async def _resolve_discord(self, url: str) -> MonitorTarget | None:
        invite = await self.discord.fetch_invite_info(url)
        if not invite:
            return None
        guild_id = str(invite.get("guild_id") or "")
        if not _DISCORD_ID.fullmatch(guild_id):
            return None
        return MonitorTarget(
            "discord_server", guild_id, invite.get("guild_name") or f"Discord {guild_id}",
            invite.get("description") or "Discord server feed",
            {"invite_code": invite.get("invite_code"), "guild_name": invite.get("guild_name"),
             "member_count": invite.get("member_count"), "online_count": invite.get("online_count"),
             "welcome_channel": invite.get("welcome_channel"), "welcome_channel_id": invite.get("welcome_channel_id")},
        )

    async def add_link(
        self, project_slug: str, url: str, *, label: str = "", monitor: bool = True
    ) -> dict[str, Any]:
        slug = self.require_project(project_slug)["slug"]
        link = infer_link(url)
        source = link.monitor if monitor else None
        label = " ".join(label.split()).strip()
        if len(label) > 200:
            raise ValueError("链接名称最长为 200 个字符。")
        if monitor and link.discord_invite:
            source = await self._resolve_discord(link.url)

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            source_id = None
            if source is not None:
                registered = self.db.write_monitored_source(
                    conn, slug, source.source_type, source.identifier, source.display_name,
                    description=source.description, url=link.url, metadata=source.metadata,
                )
                source_id = registered["id"]
            conn.execute(
                """
                INSERT INTO project_links(project_slug, url, label, platform, source_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_slug, url) DO UPDATE SET
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE project_links.label END,
                    source_id = COALESCE(excluded.source_id, project_links.source_id)
                """,
                (slug, link.url, label, link.platform, source_id, utcnow_iso()),
            )
            row = conn.execute(_LINK_SELECT + " WHERE link.project_slug = ? AND link.url = ?", (slug, link.url)).fetchone()
            return self._link_view(row)

    def remove_link(self, project_slug: str, link_id: int) -> bool:
        slug = self.require_project(project_slug)["slug"]
        with self.db.connect() as conn:
            return conn.execute("DELETE FROM project_links WHERE project_slug = ? AND id = ?", (slug, link_id)).rowcount == 1
