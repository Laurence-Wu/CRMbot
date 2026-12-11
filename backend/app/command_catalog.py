"""Shared command names, usage, and interaction metadata."""

from typing import Any


QUICK_COMMANDS = ("inbox", "updates", "brief", "ask", "search", "draft", "help")
UPDATE_PLATFORMS = ("github", "discord", "x", "reddit", "slack", "telegram", "matrix", "webhook")
HIDDEN_COMMANDS = frozenset({"adopt", "briefing", "projects", "newbot", "clear-history"})


def command(
    category: str, usage: str, desc: str, *, latency: str = "local", freeform: bool = False, submenu: bool = False,
) -> dict[str, Any]:
    return {"category": category, "usage": usage, "desc": desc, "latency": latency, "freeform": freeform, "submenu": submenu}


SLASH_COMMANDS = {
    "inbox": command("查看", "inbox [问题]", "查看待处理事项", freeform=True),
    "updates": command("查看", "updates [平台]", "查看各平台的产品问题和用户报告", submenu=True),
    "brief": command("查看", "brief [问题]", "查看跨平台简报", freeform=True),
    "search": command("查看", "search <关键词>", "搜索本项目已同步的消息"),
    "open": command("查看", "open <编号 | signal 编号 | github>", "打开议题、信号原文或 GitHub 动态", latency="beeper", submenu=True),
    "briefing": command("查看", "briefing [问题]", "查看跨平台简报", freeform=True),
    "topics": command("查看", "topics [状态或问题]", "按状态浏览议题", freeform=True, submenu=True),
    "topic": command("查看", "topic <编号> [问题]", "查看一个议题的详情", freeform=True, submenu=True),
    "repos": command("查看", "repos [仓库或问题]", "查看已同步的 GitHub 仓库", freeform=True),
    "prs": command("查看", "prs [数量或问题]", "查看仍开放的 GitHub PR", freeform=True, submenu=True),
    "issues": command("查看", "issues [数量或问题]", "查看仍开放的 GitHub Issue", freeform=True, submenu=True),
    "links": command("查看", "links", "查看这个项目关联的资料"),
    "ask": command("处理", "ask <问题>", "结合当前项目资料回答问题", latency="model", freeform=True),
    "draft": command("处理", "draft <议题编号> [要求]", "生成一份可审阅的回复草稿", latency="model", freeform=True, submenu=True),
    "snooze": command("处理", "snooze <议题编号> [原因]", "暂缓一个议题", submenu=True),
    "resolve": command("处理", "resolve <议题编号>", "标记议题已处理", submenu=True),
    "sync": command("设置", "sync [all]", "同步最新数据，支持一次同步所有项目", latency="sync", submenu=True),
    "sources": command("设置", "sources [问题]", "查看本项目监控的数据源", freeform=True),
    "watch": command("设置", "watch <github|github_user|x|discord|reddit> <目标>", "添加监控来源", latency="sync", submenu=True),
    "unwatch": command("设置", "unwatch <来源编号或名称>", "移除监控来源"),
    "link": command("设置", "link <URL> [名称]", "关联仓库、社区或文档", latency="sync"),
    "unlink": command("设置", "unlink <链接编号>", "移除项目资料链接"),
    "notify": command("设置", "notify [on|off|status]", "设置项目摘要通知", submenu=True),
    "rules": command("设置", "rules [问题]", "查看项目内的过滤规则", freeform=True),
    "rule": command("设置", "rule <规则内容>", "保存一条项目过滤规则"),
    "clear": command("设置", "clear", "清空当前对话"),
    "clear-history": command("设置", "clear-history", "清空项目历史并轮换 Beeper 会话", latency="beeper"),
    "project": command("项目", "project [list|open|create|setup]", "查看、创建或打开项目", latency="beeper", submenu=True),
    "bots": command("项目", "bots [问题]", "查看各项目的机器人和会话", freeform=True),
    "group": command("项目", "group [项目名]", "查看或切换默认项目", submenu=True),
    "status": command("机器人", "status [问题]", "查看机器人、连接和数据状态", freeform=True),
    "matrix": command("机器人", "matrix [status|bind|test|invite|unbind]", "查看或配置 Matrix 身份", latency="beeper", submenu=True),
    "icon": command("机器人", "icon [表情]", "查看或修改机器人头像", latency="beeper"),
    "persona": command("机器人", "persona [说明或 clear]", "查看或修改机器人的工作方式"),
    "help": command("帮助", "help [命令或 all]", "查看常用命令、具体用法或完整菜单", submenu=True),
    "projects": command("项目", "projects", "列出所有项目。也可用 /project list"),
    "adopt": command("处理", "adopt <议题编号>", "标记议题已处理。也可用 /resolve", submenu=True),
    "newbot": command("项目", "newbot <项目名> [平台 目标]", "创建项目机器人。也可用 /project create", latency="beeper"),
}


VISIBLE_COMMANDS = tuple(name for name in SLASH_COMMANDS if name not in HIDDEN_COMMANDS)

SLASH_COMMAND_HINT = "命令以 `/` 开头。输入 `/help` 查看命令。"
_RETIRED_CLI_ALIASES = frozenset({"use", "bot", "quit", "exit"})


def normalize_leading_slash(text: str) -> str:
    """Use the canonical slash when an input method commits a full-width slash."""
    return "/" + text[1:] if text.startswith("／") else text


def is_retired_alias(text: str) -> bool:
    """Recognize old aliases before they can fall through to natural-language actions."""
    if not text.startswith("\\"):
        return False
    parts = text[1:].split(maxsplit=1)
    if not parts:
        return True
    name = parts[0].lower()
    return name == "?" or name in SLASH_COMMANDS or name in _RETIRED_CLI_ALIASES
