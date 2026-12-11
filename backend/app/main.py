from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field, SecretStr

from .agent_daemon import BeeperAgentDaemon
from .avatar_gen import generate_bot_avatar
from .bot_creator import BotCreatorError, discover_project_sources, gemini_configured
from .command_catalog import SLASH_COMMAND_HINT, is_retired_alias
from .command_room import CommandRoom
from .connectors.beeper import BeeperConnector, _is_matrix_native, is_wechat_account
from .connectors.discord_conn import DiscordConnector
from .connectors.github_conn import GitHubConnector
from .connectors.matrix_bot import MatrixBotConnector
from .connectors.reddit_conn import RedditConnector
from .connectors.x_conn import XPublicConnector
from .db import Database, db, utcnow_iso
from .engine import SignalEngine
from .llm import DeepSeekClient
from .memory import MemoryService
from .message_actions import create_message_actions_router
from .project_gateway import _require_local_owner, create_project_gateway_router
from .projects import ProjectNotFound, infer_link
from .source_links import native_message_ref


class SourceAddRequest(BaseModel):
    source_type: str
    identifier: str
    display_name: str
    description: str = ""
    url: str = ""
    project_slug: str | None = None
    metadata: dict[str, Any] = {}


class SettingsUpdateRequest(BaseModel):
    llm_provider: str | None = None
    deepseek_api_key: str | None = None
    deepseek_base_url: str | None = None
    deepseek_model: str | None = None
    llm_fast_model: str | None = None
    llm_capable_model: str | None = None
    beeper_base_url: str | None = None
    beeper_access_token: str | None = None
    beeper_demo_chat_id: str | None = None
    beeper_github_feed_chat_id: str | None = None
    beeper_github_auto_push: str | None = None
    github_token: str | None = None
    x_bearer_token: str | None = None
    discord_bot_token: str | None = None
    reddit_client_id: str | None = None
    reddit_client_secret: str | None = None
    snooze_mention_threshold: str | None = None
    snooze_channel_threshold: str | None = None
    promotion_gate_threshold: str | None = None
    current_version_focus: str | None = None


class TopicActionRequest(BaseModel):
    action_type: str  # adopt | snooze | decline | clarify
    channel: str = "discord"  # github | discord | x | reddit
    reason: str = ""
    push_to_beeper: bool = False


class SpotCheckRequest(BaseModel):
    verdict: str  # keep_signal | good_drop | move_faq
    rationale: str = ""


class CommandRequest(BaseModel):
    message: str
    project_slug: str | None = None


class MergeTopicsRequest(BaseModel):
    target_topic_id: int
    source_topic_id: int


class MergeUsersRequest(BaseModel):
    primary_user_id: int
    secondary_user_id: int


class RuleCreateRequest(BaseModel):
    rule_key: str
    rule_type: str
    title: str
    rule_text: str
    pattern_keywords: list[str] = []
    explicit_command: bool = True


class FactCreateRequest(BaseModel):
    fact_key: str
    category: str
    content: str


class BeeperTriageRequest(BaseModel):
    chat_id: str
    is_low_priority: bool | None = None
    is_archived: bool | None = None


class BeeperDraftPushRequest(BaseModel):
    chat_id: str
    draft_text: str


class BeeperRoomsSetupRequest(BaseModel):
    group_slug: str | None = None
    demo_title: str | None = None
    github_feed_title: str | None = None
    push_initial_github: bool = False


class ProjectGroupCreateRequest(BaseModel):
    slug: str
    name: str
    description: str = ""
    query_keywords: str = ""
    activate: bool = True
    setup_beeper_rooms: bool = False


class ProjectCreateRequest(BaseModel):
    slug: str
    name: str | None = None
    description: str = ""
    query_keywords: str = ""
    activate: bool = False
    setup_beeper_rooms: bool = True
    first_source_url: str | None = None


class BotCreatorRequest(BaseModel):
    query: str = Field(min_length=1, max_length=120)
    api_key: SecretStr | None = Field(default=None, max_length=4096)


class ProjectLinkRequest(BaseModel):
    url: str
    label: str = ""
    monitor: bool = True


class ProjectNotificationsRequest(BaseModel):
    enabled: bool


class BeeperGitHubFeedPushRequest(BaseModel):
    limit: int = 10
    force: bool = False
    include_sandbox: bool = False
    project_slug: str | None = None


class ClearHistoryRequest(BaseModel):
    clear_beeper: bool = True
    post_welcome: bool = True


class BeeperFocusRequest(BaseModel):
    chat_id: str
    draft_text: str | None = None


class ComposerPresenceRequest(BaseModel):
    chat_id: str
    active: bool = True


class MatrixIdentityRequest(BaseModel):
    homeserver: str = ""
    user_id: str = ""
    access_token: str = ""
    join_room: bool = True
    invite_via_beeper: bool = False


def create_app(database: Database | None = None) -> FastAPI:
    store = database or db
    llm = DeepSeekClient(store)
    memory = MemoryService(store)
    beeper = BeeperConnector(store)
    matrix_bot = MatrixBotConnector(store)
    github = GitHubConnector(store)
    reddit = RedditConnector(store)
    x_public = XPublicConnector(store)
    discord = DiscordConnector(store)
    engine = SignalEngine(store, llm, memory, beeper, github, reddit, x_public=x_public, discord=discord)
    command_room = CommandRoom(store, llm, memory, engine)
    agent_daemon = BeeperAgentDaemon(store, beeper, engine, command_room, matrix_bot=matrix_bot)
    engine.send_project_message = agent_daemon.send_reply_card
    projects = agent_daemon.projects

    def project_scope(project_slug: str | None) -> str:
        if project_slug is None:
            return store.get_active_project_group()["slug"]
        try:
            return projects.require_project(project_slug)["slug"]
        except ProjectNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        agent_daemon.start()
        try:
            yield
        finally:
            await agent_daemon.stop()

    app = FastAPI(title="Signal-First CRMbot", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- Health & Status ----
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "signal-first-crmbot", "time": utcnow_iso(), "daemon": agent_daemon.get_status()}

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        beeper_status = await beeper.get_status()
        gh_status = await github.get_status()
        settings = store.get_all_settings()
        return {
            "beeper": beeper_status,
            "github": gh_status,
            "deepseek": {
                "provider": llm.get_provider_name(),
                "configured": bool(settings.get("deepseek_api_key", "").strip()),
                "base_url": settings.get("deepseek_base_url", ""),
                "model": settings.get("deepseek_model", "gpt-4.1-mini"),
                "last_error": llm.last_error,
            },
            "daemon": agent_daemon.get_status(),
            "x_public": x_public.get_status(),
            "discord_servers": discord.get_status(),
            "reddit": reddit.get_status(),
            "active_group": store.get_active_project_group(),
            "project_groups": store.list_project_groups(),
        }

    # ---- Settings ----
    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        raw = store.get_all_settings()
        masked = dict(raw)
        for secret_k in (
            "deepseek_api_key",
            "beeper_access_token",
            "github_token",
            "x_bearer_token",
            "discord_bot_token",
            "reddit_client_secret",
        ):
            val = masked.get(secret_k, "")
            masked[f"{secret_k}_set"] = bool(val)
            masked[secret_k] = (val[:6] + "••••" + val[-4:]) if len(val) > 12 else ("••••" if val else "")
        return masked

    @app.post("/api/settings")
    async def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        data = body.model_dump(exclude_none=True)
        for k, v in data.items():
            if "••••" in str(v):
                continue
            store.set_setting(k, str(v).strip())
        if "current_version_focus" in data:
            memory.upsert_semantic_fact("version_focus", "version_focus", data["current_version_focus"], "settings")
        return {"ok": True, "updated_keys": list(data.keys())}

    @app.post("/api/settings/test-deepseek")
    async def test_deepseek() -> dict[str, Any]:
        return await llm.test_connection()

    # ---- Beeper OAuth2 PKCE + Physical Triage ----
    @app.post("/api/beeper/oauth/start")
    async def beeper_oauth_start(request: Request) -> dict[str, Any]:
        redirect_uri = str(request.base_url).rstrip("/") + "/api/beeper/oauth/callback"
        try:
            return await beeper.start_oauth_pkce(redirect_uri=redirect_uri)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Beeper OAuth 注册失败: {exc}")

    @app.get("/api/beeper/oauth/callback", response_class=HTMLResponse)
    async def beeper_oauth_callback(code: str = Query(...), state: str = Query(...)) -> str:
        try:
            await beeper.finish_oauth_pkce(code=code, state=state)
            frontend = store.get_setting("frontend_url", "http://localhost:5173")
            return (
                "<html><body style='background:#0d0e11;color:#eef0f4;font-family:sans-serif;padding:40px'>"
                "<h2>Beeper OAuth2 PKCE 授权成功</h2>"
                "<p>已自动保存访问令牌并跳过 WeChat 账号。正在返回 Signal-First 控制台...</p>"
                f"<script>setTimeout(()=>location.href='{frontend}?tab=discovery&beeper=connected', 800)</script>"
                "</body></html>"
            )
        except Exception as exc:
            return f"<html><body><h3>Beeper OAuth 回调失败</h3><pre>{exc}</pre></body></html>"

    @app.post("/api/beeper/triage-chat")
    async def beeper_triage_chat(body: BeeperTriageRequest) -> dict[str, Any]:
        return await beeper.triage_chat_inbox(
            body.chat_id, is_low_priority=body.is_low_priority, is_archived=body.is_archived
        )

    @app.post("/api/beeper/push-draft")
    async def beeper_push_draft(body: BeeperDraftPushRequest) -> dict[str, Any]:
        return await beeper.write_draft_in_place(body.chat_id, body.draft_text)

    @app.get("/api/beeper/rooms")
    async def beeper_list_rooms() -> dict[str, Any]:
        rooms = await beeper.list_native_rooms(limit=80)
        return {
            "rooms": rooms,
            "demo_chat_id": store.get_setting("beeper_demo_chat_id", "").strip(),
            "github_feed_chat_id": store.get_setting("beeper_github_feed_chat_id", "").strip(),
            "github_auto_push": store.get_setting("beeper_github_auto_push", "true").lower() == "true",
        }

    @app.post("/api/beeper/rooms/setup")
    async def beeper_setup_dedicated_rooms(body: BeeperRoomsSetupRequest) -> dict[str, Any]:
        slug = project_scope(body.group_slug)
        rooms = await agent_daemon.setup_project_rooms(
            slug, demo_title=body.demo_title, github_title=body.github_feed_title,
        )
        initial_push = None
        if body.push_initial_github and rooms.get("ok"):
            initial_push = await engine.push_github_signals_to_beeper(
                limit=6, include_sandbox=False, project_slug=slug,
            )
        return {**rooms, "group": store.get_project_group(slug), "initial_push": initial_push}

    @app.post("/api/beeper/rooms/setup-all")
    async def beeper_setup_all_rooms(push_initial_github: bool = Query(False)) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for g in store.list_project_groups():
            results[g["slug"]] = await beeper_setup_dedicated_rooms(
                BeeperRoomsSetupRequest(group_slug=g["slug"], push_initial_github=push_initial_github)
            )
        return {
            "ok": all(r.get("ok") for r in results.values()) if results else False,
            "results": results,
            "groups": store.list_project_groups(),
        }

    @app.post("/api/beeper/rooms/avatars")
    async def sync_beeper_room_avatars(project_slug: str | None = Query(None)) -> dict[str, Any]:
        if project_slug:
            return await agent_daemon.sync_bot_avatar(project_slug)
        return await agent_daemon.sync_all_bot_avatars()

    # ---- Project Groups (hypit + extensible projects) ----
    @app.get("/api/projects")
    async def list_projects() -> dict[str, Any]:
        return {"projects": projects.list_projects(), "active_project": project_scope(None)}

    @app.get("/bot-creator", dependencies=[Depends(_require_local_owner)], include_in_schema=False)
    async def bot_creator_page() -> FileResponse:
        return FileResponse(
            Path(__file__).with_name("static") / "bot_creator.html",
            media_type="text/html",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                     "Content-Security-Policy": "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                     "frame-ancestors 'none'; object-src 'none'; base-uri 'none'"},
        )

    @app.get("/api/bot-creator/state", dependencies=[Depends(_require_local_owner)])
    async def bot_creator_state() -> dict[str, Any]:
        status = await beeper.get_status()
        return {"projects": projects.list_projects(), "gemini_configured": gemini_configured(), "beeper": {
            "reachable": bool(status.get("reachable")), "authenticated": bool(status.get("authenticated")),
            "matrix_available": bool(status.get("matrix_available")),
            "discord_connected": bool((status.get("discord_status") or {}).get("connected")),
        }}

    @app.post("/api/bot-creator/discover", dependencies=[Depends(_require_local_owner)])
    async def bot_creator_discover(body: BotCreatorRequest) -> dict[str, Any]:
        try:
            return await discover_project_sources(body.query, api_key=body.api_key.get_secret_value() if body.api_key else None)
        except BotCreatorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/projects")
    async def create_project(body: ProjectCreateRequest) -> dict[str, Any]:
        first_source_url = (body.first_source_url or "").strip()
        try:
            if first_source_url:
                infer_link(first_source_url)
            project = projects.create_project(
                body.slug, body.name, description=body.description,
                query_keywords=body.query_keywords, activate=body.activate,
            )
            if first_source_url:
                await projects.add_link(project["slug"], first_source_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        agent_daemon.invalidate_completions()
        slug = project["slug"]
        rooms = await agent_daemon.setup_project_rooms(slug) if body.setup_beeper_rooms else None
        return {"ok": True, "project": projects.overview(slug), "rooms_setup": rooms}

    @app.get("/api/projects/{slug}")
    async def get_project(slug: str, include_activity: bool = Query(False)) -> dict[str, Any]:
        project = projects.overview(project_scope(slug))
        if include_activity:
            project["activity"] = engine.list_project_signals(project["slug"], limit=50, balanced=True)
            project["notifications_enabled"] = engine.project_notifications_enabled(project["slug"])
            project["reddit_oauth_configured"] = reddit.get_status()["oauth_configured"]
            fast, capable = llm.get_routing_models()
            if fast != capable:
                project["model_routing"] = f"{fast} / {capable}"
        return project

    @app.patch("/api/projects/{slug}/notifications")
    async def set_project_notifications(slug: str, body: ProjectNotificationsRequest) -> dict[str, Any]:
        engine.set_project_notifications_enabled(project_scope(slug), enabled=body.enabled)
        return {"ok": True, "enabled": body.enabled}

    @app.post("/api/projects/{slug}/focus")
    async def focus_project(slug: str) -> dict[str, Any]:
        slug = project_scope(slug)
        room_id = projects.require_project(slug)["demo_chat_id"]
        if not room_id:
            await agent_daemon.setup_project_rooms(slug)
            room_id = projects.require_project(slug)["demo_chat_id"]
        chat = await beeper.get_chat(room_id) if room_id else None
        if not chat or not _is_matrix_native(chat) or is_wechat_account(chat):
            raise HTTPException(status_code=409, detail="项目会话暂不可用。请确认 Beeper 已连接。")
        result = await beeper.focus_chat(room_id)
        if not result.get("ok"):
            raise HTTPException(status_code=503, detail="Beeper 暂时无法打开项目会话。")
        return {"ok": True, "chat_id": room_id}

    @app.post("/api/projects/{slug}/activity/{signal_id}/open")
    async def open_project_activity(slug: str, signal_id: int) -> dict[str, Any]:
        if not 0 < signal_id <= 2**63 - 1:
            raise HTTPException(status_code=404, detail="没有这条项目动态。")
        result = await agent_daemon.open_project_source(project_scope(slug), signal_id, is_signal=True)
        if result.get("url"):
            try:
                infer_link(result["url"])
            except ValueError as exc:
                raise HTTPException(status_code=404, detail="原文地址暂不可用。") from exc
        if not (result.get("url") or result.get("focused")):
            raise HTTPException(status_code=404, detail=result["message"])
        return result

    @app.api_route("/open/source/{slug}/{signal_id}", methods=["GET", "POST"], dependencies=[Depends(_require_local_owner)],
                   response_class=HTMLResponse, include_in_schema=False)
    async def open_linked_beeper_source(request: Request, slug: str, signal_id: int) -> HTMLResponse:
        slug = project_scope(slug)
        if not 0 < signal_id <= 2**63 - 1:
            raise HTTPException(status_code=404, detail="Message not found.")
        with store.connect() as conn:
            row = conn.execute(
                """SELECT chat_id, external_id, source_type FROM raw_messages
                   WHERE project_slug = ? AND id = ? AND is_sandbox = 0""",
                (slug, signal_id),
            ).fetchone()
        if row is None or not native_message_ref(dict(row)):
            raise HTTPException(status_code=404, detail="Message not found.")

        headers = {"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'"}
        navigation = request.headers.get("sec-fetch-mode") == "navigate" and request.headers.get("sec-fetch-user") == "?1"
        if request.method == "POST" or navigation:
            result = await agent_daemon.open_project_source(slug, signal_id, is_signal=True)
            if result.get("focused"):
                return HTMLResponse("<!doctype html><title>Beeper</title><p>Original message opened in Beeper.</p>", headers=headers)
            return HTMLResponse("<!doctype html><title>Beeper</title><p>Open Beeper Desktop and try the link again.</p>",
                                status_code=409, headers=headers)
        return HTMLResponse("<!doctype html><title>Open in Beeper</title><form method='post'>"
                            "<button type='submit'>Open original message in Beeper</button></form>", headers=headers)

    @app.post("/api/projects/{slug}/beeper")
    async def connect_project_beeper(slug: str) -> dict[str, Any]:
        return await agent_daemon.setup_project_rooms(project_scope(slug))

    @app.get("/api/projects/{slug}/links")
    async def list_project_links(slug: str) -> dict[str, Any]:
        return {"links": projects.list_links(project_scope(slug))}

    @app.post("/api/projects/{slug}/links")
    async def add_project_link(slug: str, body: ProjectLinkRequest) -> dict[str, Any]:
        slug = project_scope(slug)
        try:
            link = await projects.add_link(slug, body.url, label=body.label, monitor=body.monitor)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        agent_daemon.invalidate_completions()
        command_room.invalidate_context_cache(slug)
        return {"ok": True, "link": link}

    @app.delete("/api/projects/{slug}/links/{link_id}")
    async def remove_project_link(slug: str, link_id: int) -> dict[str, Any]:
        slug = project_scope(slug)
        if not projects.remove_link(slug, link_id):
            raise HTTPException(status_code=404, detail="Project link not found")
        command_room.invalidate_context_cache(slug)
        return {"ok": True, "removed_id": link_id}

    @app.get("/api/groups")
    async def list_project_groups() -> dict[str, Any]:
        return {
            "active_group": store.get_active_project_group(),
            "groups": store.list_project_groups(),
        }

    @app.post("/api/groups")
    async def create_project_group(body: ProjectGroupCreateRequest) -> dict[str, Any]:
        try:
            group = store.create_project_group(
                slug=body.slug,
                name=body.name,
                description=body.description,
                query_keywords=body.query_keywords,
                activate=body.activate,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        group = store.get_project_group(group["slug"])
        agent_daemon.invalidate_completions()
        rooms_setup: dict[str, Any] | None = None
        if body.setup_beeper_rooms:
            rooms_setup = await beeper_setup_dedicated_rooms(
                BeeperRoomsSetupRequest(group_slug=group["slug"], push_initial_github=False)
            )
            if rooms_setup and rooms_setup.get("group"):
                group = rooms_setup["group"]
        return {
            "ok": True,
            "group": group,
            "rooms_setup": rooms_setup,
            "groups": store.list_project_groups(),
        }

    @app.post("/api/groups/{slug}/activate")
    async def activate_project_group(slug: str) -> dict[str, Any]:
        try:
            group = store.activate_project_group(slug)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"ok": True, "active_group": store.get_project_group(group["slug"]), "groups": store.list_project_groups()}

    @app.post("/api/groups/{slug}/clear-history")
    async def clear_group_history(slug: str, body: ClearHistoryRequest | None = None) -> dict[str, Any]:
        opts = body or ClearHistoryRequest()
        try:
            return await agent_daemon.clear_project_and_rooms(
                slug, clear_beeper=opts.clear_beeper, post_welcome=opts.post_welcome
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/groups/{slug}/matrix")
    async def configure_group_matrix_identity(slug: str, body: MatrixIdentityRequest) -> dict[str, Any]:
        group = store.get_project_group(slug)
        if not group:
            raise HTTPException(status_code=404, detail=f"Project group not found: {slug}")
        hs = (body.homeserver or "").strip().rstrip("/")
        if hs and not hs.startswith("http"):
            hs = f"https://{hs}"
        uid = (body.user_id or "").strip()
        tok = (body.access_token or "").strip()
        store.update_project_group(
            slug,
            matrix_homeserver=hs,
            matrix_user_id=uid,
            matrix_access_token=tok,
        )
        if not (hs and uid and tok):
            return {
                "ok": True,
                "project_slug": slug,
                "matrix_configured": False,
                "message": "Cleared Matrix identity; bot reverted to Beeper Local API.",
            }
        verify = await matrix_bot.verify_identity(slug)
        invite_results: dict[str, Any] = {}
        join_results: dict[str, Any] = {}
        if verify.get("ok"):
            ic = (group.get("icon") or "").strip()
            await matrix_bot.set_display_name(slug, f"{ic} {group.get('name') or slug}")
            try:
                main_png = generate_bot_avatar(slug, ic, store.db_path.parent / "avatars", variant="main")
                await matrix_bot.set_avatar_from_file(slug, main_png)
            except Exception:
                pass
            if rid := group.get("demo_chat_id"):
                if body.invite_via_beeper:
                    invite_results[rid] = await beeper.invite_matrix_user(rid, uid)
                if body.join_room:
                    join_results[rid] = await matrix_bot.join_room(slug, rid)
        return {
            "ok": bool(verify.get("ok")),
            "project_slug": slug,
            "matrix_configured": matrix_bot.is_configured(slug),
            "homeserver": hs,
            "user_id": verify.get("user_id", uid),
            "verify": verify,
            "invites": invite_results,
            "joins": join_results,
        }

    @app.post("/api/beeper/github-feed/push")
    async def beeper_push_github_feed(body: BeeperGitHubFeedPushRequest) -> dict[str, Any]:
        return await engine.push_github_signals_to_beeper(
            limit=body.limit,
            force=body.force,
            include_sandbox=body.include_sandbox,
            project_slug=body.project_slug,
        )

    @app.post("/api/beeper/demo/push-briefing")
    async def beeper_push_demo_briefing(project_slug: str | None = Query(None)) -> dict[str, Any]:
        return await engine.push_briefing_to_beeper_demo(project_slug=project_slug)

    @app.post("/api/beeper/focus")
    async def beeper_focus_chat(body: BeeperFocusRequest) -> dict[str, Any]:
        return await beeper.focus_chat(body.chat_id, draft_text=body.draft_text)

    # ---- Discovery & Quick-Add (Multi-Project Ecosystem) ----
    @app.get("/api/sources")
    async def list_sources(project_slug: str | None = Query(None)) -> list[dict[str, Any]]:
        slug = project_scope(project_slug)
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM monitored_sources WHERE project_slug = ? ORDER BY enabled DESC, id ASC", (slug,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
            out.append(d)
        return out

    @app.post("/api/sources")
    async def add_source(body: SourceAddRequest) -> dict[str, Any]:
        slug = project_scope(body.project_slug)
        collectors = {
            "github_repo", "github_user", "x_handle", "discord_server",
            "reddit_subreddit", "reddit_keyword", "beeper_discord", "beeper_x",
        }
        if body.source_type not in collectors or not body.identifier.strip():
            raise HTTPException(status_code=400, detail="Unsupported monitoring source.")
        result = store.upsert_monitored_source(
            slug, body.source_type, body.identifier.strip(), body.display_name,
            description=body.description, url=body.url, metadata=body.metadata,
        )
        agent_daemon.invalidate_completions()
        return result

    @app.delete("/api/sources/{source_id}")
    async def remove_source(source_id: int, project_slug: str | None = Query(None)) -> dict[str, Any]:
        slug = project_scope(project_slug)
        with store.connect() as conn:
            removed = conn.execute(
                "DELETE FROM monitored_sources WHERE id = ? AND project_slug = ?", (source_id, slug)
            ).rowcount
        if not removed:
            raise HTTPException(status_code=404, detail="Project source not found")
        agent_daemon.invalidate_completions()
        return {"ok": True, "removed_id": source_id}

    @app.get("/api/discovery")
    @app.get("/api/discovery/hypit")
    async def discover_hypit(q: str = Query("hypit"), project_slug: str | None = Query(None)) -> dict[str, Any]:
        slug = project_scope(project_slug)
        gh_repos = await github.discover_repos(query=q)
        rd_disc = await reddit.discover(query=q)
        bp_disc = await beeper.discover_chats(query=q)
        monitored = await list_sources(project_slug=slug)
        monitored_map = {(s["source_type"], s["identifier"].lower()): s["id"] for s in monitored if s["enabled"]}

        def annotate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            annotated = []
            for it in items:
                copy_it = dict(it)
                mid = monitored_map.get((it["source_type"], it["identifier"].lower()))
                is_mon = mid is not None
                copy_it["monitored"] = is_mon
                copy_it["is_monitored"] = is_mon
                copy_it["monitored_id"] = mid
                annotated.append(copy_it)
            return annotated

        return {
            "query": q,
            "github": {"repos": annotate(gh_repos)},
            "reddit": {
                "live_reachable": rd_disc["live_reachable"],
                "note": rd_disc["note"],
                "subreddits": annotate(rd_disc["subreddits"]),
                "keywords": annotate(rd_disc["keywords"]),
                "live_posts": rd_disc["live_posts"],
            },
            "x_public": x_public.get_status(),
            "discord_servers": discord.get_status(),
            "beeper": {
                "authenticated": bp_disc["authenticated"],
                "reachable": bp_disc["reachable"],
                "ignored_wechat_count": bp_disc["ignored_wechat_count"],
                "discord_status": bp_disc.get("discord_status"),
                "x_status": bp_disc.get("x_status"),
                "accounts": bp_disc.get("accounts", []),
                "message": bp_disc["message"],
                "chats": annotate(bp_disc["items"]),
            },
            "monitored_count": len(monitored_map),
        }

    # ---- Sync & Sandbox ----
    @app.post("/api/sandbox/load")
    async def load_sandbox(project_slug: str | None = Query(None)) -> dict[str, Any]:
        return await engine.load_sandbox(project_slug=project_scope(project_slug))

    @app.post("/api/sync")
    async def run_sync(project_slug: str | None = Query(None)) -> dict[str, Any]:
        scope = project_scope(project_slug) if project_slug is not None else None
        return (await agent_daemon.run_sync_cycle_once(project_slug=scope))["sync"]

    # ---- Briefing, Topics, Triage & Drafts ----
    @app.get("/api/briefing")
    async def get_briefing(project_slug: str | None = Query(None)) -> dict[str, Any]:
        return engine.get_daily_briefing(project_slug=project_scope(project_slug))

    @app.get("/api/topics")
    async def get_topics(
        status: str = Query("active"),
        module: str = Query("all"),
        with_pr_only: bool = Query(False),
        multi_channel_only: bool = Query(False),
        sort_by: str = Query("recent"),
        project_slug: str | None = Query(None),
    ) -> list[dict[str, Any]]:
        return engine.list_topics(
            status=status,
            module=module,
            with_pr_only=with_pr_only,
            multi_channel_only=multi_channel_only,
            sort_by=sort_by,
            project_slug=project_scope(project_slug),
        )

    @app.post("/api/topics/{topic_id}/action")
    async def topic_action(topic_id: int, body: TopicActionRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return await engine.act_and_draft(
                topic_id=topic_id,
                action_type=body.action_type,
                channel=body.channel,
                reason=body.reason,
                push_to_beeper=body.push_to_beeper,
                project_slug=project_scope(project_slug),
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/topics/{topic_id}/simulate-spike")
    async def simulate_spike(topic_id: int, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return await engine.simulate_resurface_spike(topic_id, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/topics/merge")
    async def merge_topics(body: MergeTopicsRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return engine.merge_topics(body.target_topic_id, body.source_topic_id, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/topics/{topic_id}/split")
    async def split_topic(topic_id: int, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return engine.split_topic(topic_id, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/drafts")
    async def list_drafts(project_slug: str | None = Query(None)) -> list[dict[str, Any]]:
        slug = project_scope(project_slug)
        with store.connect() as conn:
            rows = conn.execute("SELECT * FROM drafts WHERE project_slug = ? ORDER BY id DESC LIMIT 30", (slug,)).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/messages/{raw_message_id}/spot-check")
    async def spot_check(raw_message_id: int, body: SpotCheckRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return engine.submit_spot_check(raw_message_id, body.verdict, body.rationale, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ---- Three-Layer Memory ----
    @app.get("/api/memory")
    async def get_memory(project_slug: str | None = Query(None)) -> dict[str, Any]:
        slug = project_scope(project_slug)
        return {
            "procedural": memory.list_rules(include_history=True, project_slug=slug),
            "semantic_users": memory.list_users(project_slug=slug),
            "semantic_facts": memory.list_semantic_facts(include_invalidated=True, project_slug=slug),
            "episodic": memory.list_episodic_cases(limit=40, project_slug=slug),
        }

    @app.post("/api/memory/rules")
    async def create_rule(body: RuleCreateRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        return memory.add_or_update_rule(
            rule_key=body.rule_key,
            rule_type=body.rule_type,
            title=body.title,
            rule_text=body.rule_text,
            pattern_keywords=body.pattern_keywords,
            explicit_command=body.explicit_command,
            project_slug=project_scope(project_slug),
        )

    @app.post("/api/memory/rules/{rule_id}/promote")
    async def promote_rule(rule_id: int, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return memory.promote_rule(rule_id, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/memory/rules/{rule_id}/rollback")
    async def rollback_rule(rule_id: int, project_slug: str | None = Query(None)) -> dict[str, Any]:
        try:
            return memory.rollback_rule(rule_id, project_slug=project_scope(project_slug))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/memory/users/merge")
    async def merge_users(body: MergeUsersRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        slug = project_scope(project_slug)
        try:
            user = memory.merge_canonical_users(body.primary_user_id, body.secondary_user_id, project_slug=slug)
            with store.connect() as conn:
                tids = [r["id"] for r in conn.execute("SELECT id FROM topics WHERE project_slug = ?", (slug,))]
            for tid in tids:
                engine.recompute_topic_dimensions(tid)
            return {"ok": True, "user": user}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/memory/facts")
    async def create_fact(body: FactCreateRequest, project_slug: str | None = Query(None)) -> dict[str, Any]:
        return memory.upsert_semantic_fact(body.fact_key, body.category, body.content, project_slug=project_scope(project_slug))

    # ---- Command Room & Beeper Agent ----
    @app.get("/api/command/history")
    async def command_history(project_slug: str | None = Query(None)) -> list[dict[str, Any]]:
        return command_room.get_history(limit=40, project_slug=project_scope(project_slug))

    @app.post("/api/command")
    async def run_command(body: CommandRequest) -> dict[str, Any]:
        slug = project_scope(body.project_slug)
        if is_retired_alias(body.message.strip()):
            return {"intent": "command_hint", "reply": SLASH_COMMAND_HINT, "payload": {}}
        return await command_room.handle_command(body.message, project_slug=slug)

    @app.post("/api/agent/command")
    async def run_agent_slash_command(body: CommandRequest) -> dict[str, Any]:
        slug = project_scope(body.project_slug)
        reply = await agent_daemon.execute_chat_command(body.message, project_slug=slug)
        return {"ok": True, "project_slug": slug, "reply": reply}

    @app.get("/api/agent/completions")
    async def get_agent_completions(
        prefix: str = Query("/"),
        project_slug: str | None = Query(None),
        catalog: bool = Query(False),
    ) -> dict[str, Any]:
        slug = project_scope(project_slug)
        comp = agent_daemon.get_completions(prefix, project_slug=slug, catalog=catalog)
        items: list[dict[str, Any]] = []
        if comp["prefix"] != "/" and any(char.isspace() for char in prefix.lstrip()):
            for s in comp["subcommands"]:
                items.append({"insert": s["value"], "display": s["value"], "desc": s["desc"], "submenu": s.get("submenu", False)})
        else:
            for c in comp["commands"]:
                items.append(
                    {
                        "insert": c["command"],
                        "display": f"/{c['usage']}",
                        "desc": c["desc"],
                        "latency": c["latency"],
                        "submenu": c["submenu"],
                    }
                )
        return {"ok": True, **comp, "items": items}

    @app.post("/api/daemon/palettes/sync")
    async def sync_live_palettes() -> dict[str, Any]:
        """Preserve the legacy route for clients that still trigger a draft scan."""
        return {"ok": True, "updated": 0, "cleared": 0}

    @app.get("/api/agent/composer/rooms")
    async def composer_rooms() -> dict[str, Any]:
        return {"rooms": await agent_daemon.list_composer_rooms()}

    @app.post("/api/agent/composer/presence")
    async def composer_presence(body: ComposerPresenceRequest) -> dict[str, Any]:
        return {"ok": agent_daemon.set_composer_presence(body.chat_id, body.active)}

    @app.post("/api/agent/command/stream")
    async def stream_agent_slash_command(body: CommandRequest) -> StreamingResponse:
        slug = project_scope(body.project_slug)
        group = projects.require_project(slug)

        async def _event_stream():
            meta = {
                "type": "meta",
                "project_slug": slug,
                "group_name": group.get("name") or slug,
                "icon": group.get("icon") or "",
                "transport": "matrix" if matrix_bot.is_configured(slug) else "beeper",
            }
            yield f"data: {json.dumps(meta, ensure_ascii=False)}\n\n"
            try:
                async for ev in agent_daemon.stream_execute_chat_command(body.message, project_slug=slug):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except Exception as exc:
                err_ev = {"type": "done", "reply": f"Error: {exc}", "thought": ""}
                yield f"data: {json.dumps(err_ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    app.include_router(create_project_gateway_router(store, engine, agent_daemon))
    app.include_router(create_message_actions_router(agent_daemon))
    return app


app = create_app()
