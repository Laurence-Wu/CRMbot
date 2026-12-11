from __future__ import annotations

import json
import re
from html import escape
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from .agent_daemon import BeeperAgentDaemon
from .connectors.beeper import _is_matrix_native, classify_beeper_channel, is_wechat_account
from .message_format import beeper_reply_text, render_matrix_message
from .project_gateway import _require_local_owner
from .reply_cards import (
    REPLY_PLATFORMS, REPLY_VIEW_COMMANDS, TOPIC_VIEW,
    body_hash, find_reply_card, has_reply_card_marker, project_reply_profile, reply_card_message, reply_card_path,
)
from .source_links import LOCAL_API_ORIGIN, format_source_link, safe_http_url

_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}
_JSON_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_SIGNAL_VIEW = re.compile(r"signal-([1-9]\d{0,18})\Z")
_UPDATE_ROW = re.compile(r"^(- )\*\*#([1-9]\d{0,18})\*\*", re.MULTILINE)


class ReplyAction(BaseModel):
    action: str
    view: str | None = None


def _view_command(view: str) -> str:
    if view in REPLY_VIEW_COMMANDS:
        return REPLY_VIEW_COMMANDS[view][1]
    if (match := TOPIC_VIEW.fullmatch(view)) and int(match[1]) <= 2**63 - 1:
        return f"/topic {match[1]}"
    raise HTTPException(status_code=404, detail="找不到这个消息视图。")


def _signal_markdown(daemon: BeeperAgentDaemon, slug: str, signal_id: int) -> str:
    with daemon.db.connect() as conn:
        row = conn.execute(
            """SELECT id, project_slug, source_type, external_id, title, url, chat_id, channel_name,
                      author_display, sanitized_content, created_at, is_sandbox, metadata_json
               FROM raw_messages WHERE project_slug = ? AND id = ? AND is_sandbox = 0""",
            (slug, signal_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="此项目中没有这条记录。")

    def literal(line: str) -> str:
        return re.sub(r'([\\`*_{}\[\]()#+.!|~<>-])', r'\\\1', line)

    title = literal(" ".join((row["title"] or "报告").split()))
    channels = " · ".join(literal(" ".join(item.split())) for item in (row["channel_name"], row["author_display"]) if item)
    date = row["created_at"][:10]
    excerpt = (row["sanitized_content"] or "").strip()[:2400]
    quote = "\n".join(f"> {literal(line)}" for line in excerpt.splitlines())
    source = format_source_link(row, "原文链接")
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except ValueError:
        metadata = {}
    parent_url = metadata.get("parent_url") if isinstance(metadata, dict) else None
    link = format_source_link({**dict(row), "url": parent_url}, "查看讨论串") if (
        isinstance(parent_url, str) and parent_url != row["url"] and safe_http_url(parent_url)
    ) else ""
    links = " · ".join(filter(None, (source, link)))
    return "\n\n".join(filter(None, (f"**{title}**", f"{date} · {channels}" if channels else date, quote, links)))


async def _view_markdown(daemon: BeeperAgentDaemon, slug: str, view: str, *, include_comments: bool = True) -> str:
    if (match := _SIGNAL_VIEW.fullmatch(view)) and int(match[1]) <= 2**63 - 1:
        return _signal_markdown(daemon, slug, int(match[1]))
    command = _view_command(view)
    if view.startswith("topic-"):
        found, markdown = daemon._build_topic_detail_text(slug, int(view[6:]), feedback_only=True)
        if not found:
            raise HTTPException(status_code=404, detail="此项目中没有这个议题。")
        return markdown
    if view in ("brief", "updates", "topics"):
        group = daemon.db.get_project_group(slug)
        if not group:
            raise HTTPException(status_code=404, detail="找不到这个项目。")
        if view == "brief":
            return daemon.engine.format_briefing(slug, group["name"], include_comments=include_comments)
        if view == "updates":
            return daemon._build_updates_text(slug, group["name"], "all", include_comments=include_comments)
        return daemon._build_topics_text(slug, group["name"], feedback_only=True)
    return await daemon.execute_chat_command(command, project_slug=slug)


def _followup(slug: str, view: str) -> tuple[str, str]:
    _, question = project_reply_profile(slug)
    if view.startswith("topic-"):
        prompt = "这个议题的关键证据是什么？下一步该验证什么？"
        return prompt, f"/topic {view[6:]} {prompt}"
    if view.startswith("signal-"):
        prompt = f"用户报告 #{view[7:]} 中的问题有何影响？接下来该验证什么？"
        return prompt, f"/brief {prompt}"
    if view in REPLY_PLATFORMS:
        question = f"结合 {REPLY_PLATFORMS[view]} 的用户报告，{question}"
    return question, f"/brief {question}"


async def _context(daemon: BeeperAgentDaemon, slug: str, view: str, *, compact: bool = False) -> dict:
    if compact and view in ("brief", "inbox", "topics", "sources", "links"):
        view = "updates"
    markdown = await _view_markdown(daemon, slug, view, include_comments=not compact)
    if view == "sources" and daemon.projects.list_links(slug):
        markdown += "\n\n" + await _view_markdown(daemon, slug, "links")
    title, _ = project_reply_profile(slug)
    question, _ = _followup(slug, view)
    platform_counts = daemon.command_room.live_platform_counts(slug)
    reports = daemon.engine.feedback_platform_counts(slug)
    platforms = tuple(key for key in REPLY_PLATFORMS if key in platform_counts or key == view)
    views = ("updates", *platforms) if compact else ("brief", "updates", *platforms, "topics", "sources")
    tabs = [{"view": key, "label": REPLY_VIEW_COMMANDS[key][0],
             "count": reports.get(key, 0) if key in REPLY_PLATFORMS else None} for key in views]
    related = []
    if view in ("brief", "inbox", "topics"):
        limit = {"brief": 3, "inbox": 5, "topics": 10}[view]
        topics = daemon.engine.list_topics(status="active", project_slug=slug, limit=limit, include_quotes=False, feedback_only=True)
        related = [{"view": f"topic-{topic['id']}", "label": topic["title"]} for topic in topics]
    comments = daemon._build_community_comments_text(slug) if compact and view in ("updates", "github") else ""
    return {"view": view, "title": title, "markdown": markdown, "comment_markdown": comments,
            "tabs": tabs, "question": question, "related_topics": related}


async def _card_context(daemon: BeeperAgentDaemon, card: dict, view: str, *, compact: bool = False) -> dict:
    if view == "original":
        view = card["initial_view"] or card["refresh_view"] or "brief"
    context = await _context(daemon, card["project_slug"], view, compact=compact)
    return {**context, "actions_path": reply_card_path(card["token"], context["view"]),
            "chat_id": card["chat_id"], "can_update": bool(card["refresh_view"]), "refresh_view": card["refresh_view"]}


def _page(card: dict, context: dict, status: str = "", *, embedded: bool = False) -> HTMLResponse:
    token, view = card["token"], context["view"]

    def page_path(destination: str) -> str:
        path = reply_card_path(token, destination)
        if embedded:
            path += "&amp;embedded=1" if "?" in path else "?embedded=1"
        return path

    links = "".join(
        f'<a href="{page_path(tab["view"])}" aria-current="{"page" if tab["view"] == view else "false"}">'
        f'{escape(tab["label"])}</a>' for tab in context["tabs"]
    )
    name = escape(card["name"])
    action = page_path(view)
    refresh = '<button name="action" value="update">更新回复</button>' if context["can_update"] else ""
    notice = f'<p class="notice" role="status">{escape(status)}</p>' if status else ""
    def render_content(markdown: str, label: str) -> str:
        def signal_link(match: re.Match) -> str:
            href = LOCAL_API_ORIGIN + page_path(f"signal-{match[2]}").replace("&amp;", "&")
            return f"{match[1]}[{label} #{match[2]}]({href})"

        return render_matrix_message(_UPDATE_ROW.sub(signal_link, markdown))["formatted_body"]

    content = render_content(context["markdown"], "评论" if view in REPLY_PLATFORMS and view != "github" else "报告")
    comments = context["comment_markdown"]
    aside = f'<aside aria-label="社区评论"><h2>社区评论</h2>{render_content(comments, "评论")}</aside>' if comments else ""
    layout = "split" if aside else ""
    headers = {**_HEADERS, "Referrer-Policy": "same-origin"} if embedded else _HEADERS
    return HTMLResponse(f"""<!doctype html><html lang="zh"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{name} · 消息操作</title>
    <style>
    :root{{color-scheme:light dark;--bg:#f4f4f3;--fg:#242725;--card:#fff;--line:#dedfda;--strong:#4b514c;--selected:#e7eae5}}
    @media(prefers-color-scheme:dark){{:root{{--bg:#1d201e;--fg:#eef0ed;--card:#252826;--line:#3b403d;--strong:#c7d0c8;--selected:#343a35}}}}
    *{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}}
    main{{max-width:760px;margin:auto;padding:0 12px 12px}}
    header{{position:sticky;top:0;z-index:1;background:var(--bg);padding:10px 0 8px}}
    h1,p{{margin:0}}h1{{font-size:18px;line-height:1.3}}
    h2{{font-size:13px;margin:0 0 5px}} .label{{color:var(--strong);font-size:.82rem}}
    nav,form{{display:flex;align-items:center;gap:5px}}nav{{margin-top:7px;overflow-x:auto;padding:2px 2px 4px}}
    a{{color:var(--strong);text-underline-offset:3px}}a:focus-visible,button:focus-visible{{outline:2px solid var(--strong);outline-offset:2px}}
    nav a,button{{white-space:nowrap;background:transparent;border:1px solid transparent;border-radius:6px;padding:4px 9px;
        font:inherit;text-decoration:none;color:var(--fg);cursor:pointer;min-height:30px;
        transition:background-color .14s ease-out,border-color .14s ease-out}}
    nav a:hover,button:hover{{border-color:var(--line);background:var(--card)}}
    nav [aria-current=page]{{background:var(--selected);border-color:var(--line)}}
    .layout{{display:grid;gap:10px;align-items:start}}
    @media(min-width:510px){{.layout.split{{grid-template-columns:minmax(0,1.8fr) minmax(0,1fr)}}}}
    article,aside,.notice{{min-width:0;border:1px solid var(--line);border-radius:9px;padding:10px;background:var(--card);
        overflow-wrap:anywhere}}
    aside{{background:transparent}}article ul,aside ul{{margin:6px 0;padding-left:18px}}
    article li+li,aside li+li{{margin-top:5px}}article>*:first-child{{margin-top:0}}article>*:last-child,aside>*:last-child{{margin-bottom:0}}
    article p+p{{margin-top:6px}}blockquote{{border-left:2px solid var(--line);margin:6px 0;padding-left:8px}}
    .notice{{margin-bottom:7px}}form{{margin-top:7px;justify-content:flex-end}}.hint{{margin-right:auto;color:var(--strong);font-size:.83rem}}
    @media(prefers-reduced-motion:no-preference){{
        .layout{{animation:settle .13s cubic-bezier(.2,.65,.3,1) both}}
        @keyframes settle{{from{{opacity:.85;transform:translateY(2px)}}to{{opacity:1;transform:translateY(0)}}}}
    }}
    @media(prefers-reduced-motion:reduce){{nav a,button{{transition:none}}}}
    </style><main><header><p class="label">{name}</p><h1>{escape(context["title"])}</h1>
    <nav aria-label="报告平台">{links}</nav></header>{notice}
    <div class="layout {layout}"><article>{content}</article>{aside}</div>
    <form method="post" action="{action}"><span class="hint">{escape(context["question"])}</span>
    {refresh}<button name="action" value="draft">写追问</button></form></main></html>""", headers=headers)


async def _original_message(daemon: BeeperAgentDaemon, card: dict) -> dict:
    chat_id, message_id, slug, token = (card[key] for key in ("chat_id", "message_id", "project_slug", "token"))
    chat = await daemon.beeper.get_chat(chat_id)
    if not chat or chat.get("isArchived") or not _is_matrix_native(chat) or is_wechat_account(chat) or classify_beeper_channel(chat):
        raise HTTPException(status_code=409, detail="Beeper 项目会话暂不可用。")
    matrix = card["transport"] == "matrix"
    path = f"/v1/chats/{quote(chat_id, safe='')}/messages/"
    response = await daemon.beeper._room_request("GET", path + quote(message_id, safe=""), timeout=6)
    if not matrix and response.status_code == 404:
        resolved = await daemon.beeper.resolve_message_id(chat_id, message_id, retries=3, delay_sec=0.2)
        response = await daemon.beeper._room_request("GET", path + quote(resolved, safe=""), timeout=6)
    if response.status_code != 200:
        raise HTTPException(status_code=409, detail="暂时无法定位原消息。")
    message = response.json()
    sender = daemon.matrix_bot.get_credentials(slug).get("user_id") if matrix else ""
    owned = bool(sender and message.get("senderID") == sender) if matrix else message.get("isSender") is True
    if not owned or message.get("isDeleted") or message.get("isPending") or message.get("attachments") or not (
        has_reply_card_marker(message.get("text") or "", token)
    ):
        raise HTTPException(status_code=409, detail="这条消息已变更，无法确认原回复。")
    if not matrix and (resolved := message.get("id")) and resolved != message_id:
        with daemon.db.connect() as conn:
            conn.execute("UPDATE beeper_reply_cards SET message_id=? WHERE token=?", (resolved, token))
        card["message_id"] = resolved
    return message


async def _update_message(daemon: BeeperAgentDaemon, card: dict, message: dict) -> str:
    chat_id, message_id, slug, token = (card[key] for key in ("chat_id", "message_id", "project_slug", "token"))
    view = card["refresh_view"]
    markdown = await _view_markdown(daemon, slug, view)
    updated = reply_card_message(markdown, token, initial_view=view, slug=slug, icon=card.get("icon") or "")
    checksum = body_hash(updated)
    if checksum == card["body_hash"]:
        return "原消息已是最新内容。"
    if card["transport"] == "matrix":
        result = await daemon.matrix_bot.edit_message(slug, chat_id, message_id, updated)
    else:
        resolved_id = str(message.get("id") or message_id)
        result = await daemon.beeper.edit_message(chat_id, resolved_id, beeper_reply_text(updated))
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail="Beeper 未能更新原消息。")
    with daemon.db.connect() as conn:
        conn.execute("UPDATE beeper_reply_cards SET body_hash=? WHERE token=?", (checksum, token))
    return "Beeper 原消息已更新。"


def create_message_actions_router(daemon: BeeperAgentDaemon) -> APIRouter:
    router = APIRouter(dependencies=[Depends(_require_local_owner)])

    def load_card(token: str) -> dict:
        if re.fullmatch(r"[\w-]{24}", token, flags=re.ASCII) and (card := find_reply_card(daemon.db, token)):
            return card
        raise HTTPException(status_code=404, detail="找不到此消息，或项目会话已更换。")

    def require_same_origin(request: Request) -> None:
        try:
            origin = urlsplit(request.headers.get("origin", ""))
            if (origin.scheme, origin.netloc) == (request.url.scheme, request.url.netloc) and not (
                origin.path or origin.query or origin.fragment
            ):
                return
        except ValueError:
            pass
        raise HTTPException(status_code=403, detail="请从本机消息操作页执行。")

    async def run_action(token: str, view: str, action: str) -> tuple[dict, bool, str]:
        if action not in ("update", "draft", "focus"):
            raise HTTPException(status_code=400, detail="无效操作。")
        async with daemon._room_rotation_lock:
            card = load_card(token)
            if view == "original":
                view = card["initial_view"] or card["refresh_view"] or "brief"
            if view.startswith("signal-"):
                await _view_markdown(daemon, card["project_slug"], view)
            else:
                _view_command(view)
            if action == "update" and not card["refresh_view"]:
                raise HTTPException(status_code=409, detail="此回答可查看原文和追问。")
            slug, chat_id = card["project_slug"], card["chat_id"]
            if action == "draft" and view.startswith("topic-"):
                await _view_markdown(daemon, slug, view)
            original = await _original_message(daemon, card)
            if action == "update":
                return card, True, await _update_message(daemon, card, original)
            if action == "focus":
                result = await daemon.beeper.focus_chat(chat_id, message_id=str(original["id"]))
                return card, bool(result.get("ok")), str(result.get("message") or "无法跳到原消息。")
            _, draft = _followup(slug, view)
            result = await daemon.beeper.write_draft_in_place(chat_id, draft)
            if result.get("ok"):
                await daemon.beeper.focus_chat(chat_id)
            return card, bool(result.get("ok")), str(result.get("message") or "暂时无法预填追问。")

    @router.get("/api/projects/{slug}/reply-context", response_class=JSONResponse)
    async def project_reply_context(slug: str, view: str = "brief", compact: bool = False) -> JSONResponse:
        group = daemon.db.get_project_group(slug)
        if not group:
            raise HTTPException(status_code=404, detail="找不到这个项目。")
        return JSONResponse(await _context(daemon, group["slug"], view, compact=compact), headers=_JSON_HEADERS)

    @router.get("/api/message-actions/{token}", response_class=JSONResponse)
    async def read_message_actions(token: str, view: str = "brief") -> JSONResponse:
        return JSONResponse(await _card_context(daemon, load_card(token), view), headers=_JSON_HEADERS)

    @router.post("/api/message-actions/{token}", response_class=JSONResponse)
    async def apply_message_action(request: Request, token: str, body: ReplyAction, view: str = "brief") -> JSONResponse:
        require_same_origin(request)
        card, ok, status = await run_action(token, body.view or view, body.action)
        return JSONResponse({"ok": ok, "status": status, "can_update": bool(card["refresh_view"])}, headers=_JSON_HEADERS)

    @router.api_route("/message-actions/{token}", methods=["GET", "POST"], response_class=HTMLResponse, include_in_schema=False)
    async def message_actions(request: Request, token: str, view: str = "brief", embedded: bool = False) -> HTMLResponse:
        if request.method == "GET":
            card = load_card(token)
            return _page(card, await _card_context(daemon, card, view, compact=True), embedded=embedded)
        require_same_origin(request)
        body = await request.body()
        if len(body) > 256:
            raise HTTPException(status_code=400, detail="无效操作。")
        action = parse_qs(body.decode("utf-8", errors="replace")).get("action", [""])[0]
        card, _, status = await run_action(token, view, action)
        return _page(card, await _card_context(daemon, card, view, compact=True), status, embedded=embedded)

    return router
