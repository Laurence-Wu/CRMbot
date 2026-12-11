from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any

from .db import Database, utcnow_iso

_PROFILES = {
    "hypit": ("创作者反馈", "哪些社区反馈最影响视频制作流程？"),
    "agent-reach": ("接入与使用反馈", "哪些平台接入或配置问题最值得先处理？"),
    "vincentwei1021": ("开源作品反馈", "哪些开源作品的社区反馈最值得跟进？"),
    "opencode": ("开发者反馈", "哪些兼容性或开发体验问题值得优先调查？"),
    "ollama": ("本地模型与运行时", "有哪些模型支持或推理性能问题值得跟进？"),
    "comfyui": ("工作流与节点问题", "优先改进哪个工作流或节点？怎样验证更多用户能顺利使用？"),
    "kestra": ("编排与插件问题", "哪些插件或工作流问题可能影响升级？"),
}
REPLY_PLATFORMS = {"github": "GitHub", "x": "X", "discord": "Discord", "reddit": "Reddit",
                   "telegram": "Telegram", "slack": "Slack", "matrix": "Matrix", "webhook": "Webhook"}
REPLY_VIEW_COMMANDS = {
    "brief": ("简报", "/brief"), "updates": ("产品问题", "/updates"), "inbox": ("收件箱", "/inbox"),
    **{key: (label, f"/updates {key}") for key, label in REPLY_PLATFORMS.items()},
    "topics": ("议题", "/topics"), "sources": ("来源", "/sources"), "links": ("项目链接", "/links"),
    "prs": ("GitHub PR", "/prs"), "issues": ("GitHub Issues", "/issues"),
}
TOPIC_VIEW = re.compile(r"topic-([1-9]\d{0,18})\Z")


def project_reply_profile(slug: str) -> tuple[str, str]:
    return _PROFILES.get(slug, ("产品反馈", "哪些用户报告的问题应优先跟进？"))


def reply_card_token() -> str:
    return secrets.token_urlsafe(18)


def body_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def reply_card_path(token: str, view: str = "brief") -> str:
    path = f"/message-actions/{token}"
    return path if view == "brief" else f"{path}?view={view}"


def reply_card_marker(token: str) -> str:
    # The Companion reads this token from the footer's accessibility text.
    hidden = "".join(chr(0xFE00 + int(nibble, 16)) for nibble in token.encode("ascii").hex())
    return f"回复操作\u2063{hidden}\u2063"


def has_reply_card_marker(text: str, token: str) -> bool:
    return reply_card_marker(token) in text or f"/message-actions/{token}" in text


def reply_origin_view(command: str, argument: str) -> str | None:
    """Only reproducible, read-only commands can refresh an existing reply."""
    if command in ("/brief", "/briefing", "/breif") and not argument:
        return "brief"
    if command == "/updates":
        if argument in REPLY_PLATFORMS:
            return argument
        return "updates" if argument in ("", "all") else None
    if command in ("/inbox", "/prs", "/issues") and not argument:
        return command[1:]
    if command == "/topic" and re.fullmatch(r"#?[1-9]\d{0,18}", argument):
        topic_id = int(argument.lstrip("#"))
        if topic_id <= 2**63 - 1:
            return f"topic-{topic_id}"
    return None


def reply_initial_view(command: str, argument: str, refresh_view: str | None) -> str:
    if refresh_view:
        return refresh_view
    if command == "/topic" and argument:
        view = reply_origin_view(command, argument.split(maxsplit=1)[0])
        if view:
            return view
    return {"/prs": "github", "/issues": "github", "/inbox": "inbox"}.get(command, "brief")


def reply_card_message(
    text: str, token: str, *, initial_view: str = "brief", slug: str = "", icon: str = "",
) -> str:
    cleaned = text.rstrip().removeprefix("\u200b").lstrip("\n")
    profile, _ = project_reply_profile(slug)
    if slug:
        heading = "### " + " ".join(filter(None, (" ".join(icon.replace("🤖", "").split()), profile)))
        if initial_view == "brief" and "跨渠道去重简报**" in cleaned.partition("\n")[0]:
            heading += " · 跨渠道去重简报"
            cleaned = cleaned.partition("\n")[2]
        elif initial_view in REPLY_PLATFORMS:
            label = REPLY_PLATFORMS[initial_view]
            heading += f" · {label}"
            if cleaned.partition("\n")[0].endswith(f" · {label} 用户报告**"):
                cleaned = cleaned.partition("\n")[2]
        cleaned = f"{heading}\n\n{cleaned}"
    for platform, label in REPLY_PLATFORMS.items():
        for section in (f"{label} 动态", f"{label} 用户报告", f"{label} 反馈"):
            cleaned = cleaned.replace(f"**{section}** · `/updates {platform}`", f"**{section}**")
    return f"{cleaned}\n\n{reply_card_marker(token)}"


def save_reply_card(
    db: Database, token: str, project: str, chat_id: str, message_id: str, transport: str, markdown: str,
    *, refresh_view: str | None = None, initial_view: str | None = None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO beeper_reply_cards(
                   token, project_slug, chat_id, message_id, transport, body_hash, created_at, refresh_view, initial_view)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (token, project, chat_id, message_id, transport, body_hash(markdown), utcnow_iso(), refresh_view, initial_view),
        )


def find_reply_card(db: Database, token: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute("""SELECT card.*, p.name, p.icon FROM beeper_reply_cards AS card
                              JOIN project_groups AS p ON p.slug = card.project_slug AND p.demo_chat_id = card.chat_id
                              WHERE card.token = ?""", (token,)).fetchone()
    return dict(row) if row else None
