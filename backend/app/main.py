from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .agent_daemon import BeeperAgentDaemon
from .avatar_gen import generate_bot_avatar
from .command_room import CommandRoom
from .connectors.beeper import BeeperConnector
from .connectors.discord_conn import DiscordConnector
from .connectors.github_conn import GitHubConnector
from .connectors.matrix_bot import MatrixBotConnector
from .connectors.reddit_conn import RedditConnector
from .connectors.x_conn import XPublicConnector
from .db import Database, db, utcnow_iso
from .engine import SignalEngine
from .llm import DeepSeekClient
from .memory import MemoryService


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
    push_initial_github: bool = True


class ProjectGroupCreateRequest(BaseModel):
    slug: str
    name: str
    description: str = ""
    query_keywords: str = ""
    activate: bool = True
    setup_beeper_rooms: bool = False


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
            "reddit": {
                "oauth_configured": bool(
                    settings.get("reddit_client_id", "").strip() and settings.get("reddit_client_secret", "").strip()
                )
            },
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
        active_group = store.get_active_project_group()
        slug = (body.group_slug or active_group.get("slug") or "hypit").strip().lower()
        all_groups = {g["slug"]: g for g in store.list_project_groups()}
        group = all_groups.get(slug) or active_group
        group_name = group.get("name") or slug
        icon = (group.get("icon") or "🤖").strip() or "🤖"
        tag = group.get("beeper_tag") or f"u.{slug}"
        default_cmd_title = f"{icon} {group_name}"
        demo_title = (body.demo_title or default_cmd_title).strip()
        gh_title = (body.github_feed_title or f"{icon} {group_name} · GitHub").strip()
        is_active_group = slug == active_group.get("slug")
        _, _, model = llm.get_config()
        llm_label = f"{llm.get_provider_name()} / {model}"

        avatar_dir = store.db_path.parent / "avatars"
        main_png = generate_bot_avatar(slug, icon, avatar_dir, variant="main")
        gh_png = generate_bot_avatar(slug, icon, avatar_dir, variant="github")

        demo_res = await beeper.ensure_dedicated_room(
            title=demo_title,
            topic=f"{icon} {group_name} — Signal-First Beeper Agent ({llm_label} · Safe-by-Default).",
            setting_key="beeper_demo_chat_id" if is_active_group else f"beeper_demo_chat_id_{slug}",
            tag=tag,
            existing_chat_id=group.get("demo_chat_id", ""),
            welcome_message=agent_daemon.build_welcome_guide(group_name, slug, tag, llm_label, icon=icon),
            avatar_path=str(main_png),
        )
        gh_res = await beeper.ensure_dedicated_room(
            title=gh_title,
            topic=f"[{group_name}] 专属 GitHub Issue & PR 实时过滤流（含客观改动指纹与分流标签）。",
            setting_key="beeper_github_feed_chat_id" if is_active_group else f"beeper_github_feed_chat_id_{slug}",
            tag=tag,
            existing_chat_id=group.get("github_feed_chat_id", ""),
            welcome_message=f"🐙 **[{group_name}] GitHub Feed** (quiet by default · run `/notify on` in Command Room to enable auto-push).",
            avatar_path=str(gh_png),
        )
        updated_group = group
        if slug in all_groups:
            updated_group = store.update_project_group_rooms(
                slug,
                demo_chat_id=demo_res.get("chat_id") if demo_res.get("ok") else None,
                github_feed_chat_id=gh_res.get("chat_id") if gh_res.get("ok") else None,
            )
        if demo_res.get("chat_id"):
            await agent_daemon._seed_room_watermark(demo_res["chat_id"])
        initial_push: dict[str, Any] | None = None
        if body.push_initial_github and gh_res.get("ok"):
            initial_push = await engine.push_github_signals_to_beeper(
                limit=6, include_sandbox=False, project_slug=slug
            )
        return {
            "ok": bool(demo_res.get("ok") and gh_res.get("ok")),
            "group": updated_group,
            "demo_room": demo_res,
            "github_feed_room": gh_res,
            "initial_github_push": initial_push,
        }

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
        return {"ok": True, "active_group": group, "groups": store.list_project_groups()}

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
            ic = (group.get("icon") or "🤖").strip()
            await matrix_bot.set_display_name(slug, f"{ic} {group.get('name') or slug}")
            try:
                main_png = generate_bot_avatar(slug, ic, store.db_path.parent / "avatars", variant="main")
                await matrix_bot.set_avatar_from_file(slug, main_png)
            except Exception:
                pass
            rooms = [r for r in (group.get("demo_chat_id"), group.get("github_feed_chat_id")) if r]
            for rid in rooms:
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
        with store.connect() as conn:
            if isinstance(project_slug, str) and project_slug.strip():
                rows = conn.execute(
                    "SELECT * FROM monitored_sources WHERE project_slug = ? ORDER BY enabled DESC, id ASC",
                    (project_slug.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM monitored_sources ORDER BY enabled DESC, id ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
            out.append(d)
        return out

    @app.post("/api/sources")
    async def add_source(body: SourceAddRequest) -> dict[str, Any]:
        now = utcnow_iso()
        pslug = (body.project_slug or store.get_active_project_group().get("slug") or "hypit").strip().lower()
        with store.connect() as conn:
            conn.execute(
                """
                INSERT INTO monitored_sources (project_slug, source_type, identifier, display_name, description, url, enabled, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(source_type, identifier) DO UPDATE SET project_slug = excluded.project_slug, enabled = 1, display_name = excluded.display_name, description = excluded.description
                """,
                (
                    pslug,
                    body.source_type,
                    body.identifier,
                    body.display_name,
                    body.description,
                    body.url,
                    json.dumps(body.metadata, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM monitored_sources WHERE source_type = ? AND identifier = ?",
                (body.source_type, body.identifier),
            ).fetchone()
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
        return d

    @app.delete("/api/sources/{source_id}")
    async def remove_source(source_id: int) -> dict[str, Any]:
        with store.connect() as conn:
            conn.execute("DELETE FROM monitored_sources WHERE id = ?", (source_id,))
        return {"ok": True, "removed_id": source_id}

    @app.get("/api/discovery")
    @app.get("/api/discovery/hypit")
    async def discover_hypit(q: str = Query("hypit")) -> dict[str, Any]:
        gh_repos = await github.discover_repos(query=q)
        rd_disc = await reddit.discover(query=q)
        bp_disc = await beeper.discover_chats(query=q)
        monitored = await list_sources(project_slug=None)
        monitored_map = {(s["source_type"], s["identifier"]): s["id"] for s in monitored if s["enabled"]}

        def annotate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            annotated = []
            for it in items:
                copy_it = dict(it)
                mid = monitored_map.get((it["source_type"], it["identifier"]))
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
    async def load_sandbox() -> dict[str, Any]:
        return await engine.load_sandbox()

    @app.post("/api/sync")
    async def run_sync(project_slug: str | None = Query(None)) -> dict[str, Any]:
        return await engine.sync_monitored_sources(project_slug=project_slug)

    # ---- Briefing, Topics, Triage & Drafts ----
    @app.get("/api/briefing")
    async def get_briefing(project_slug: str | None = Query(None)) -> dict[str, Any]:
        return engine.get_daily_briefing(project_slug=project_slug)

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
            project_slug=project_slug,
        )

    @app.post("/api/topics/{topic_id}/action")
    async def topic_action(topic_id: int, body: TopicActionRequest) -> dict[str, Any]:
        try:
            return await engine.act_and_draft(
                topic_id=topic_id,
                action_type=body.action_type,
                channel=body.channel,
                reason=body.reason,
                push_to_beeper=body.push_to_beeper,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/topics/{topic_id}/simulate-spike")
    async def simulate_spike(topic_id: int) -> dict[str, Any]:
        try:
            return await engine.simulate_resurface_spike(topic_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/topics/merge")
    async def merge_topics(body: MergeTopicsRequest) -> dict[str, Any]:
        try:
            return engine.merge_topics(body.target_topic_id, body.source_topic_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/topics/{topic_id}/split")
    async def split_topic(topic_id: int) -> dict[str, Any]:
        try:
            return engine.split_topic(topic_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/drafts")
    async def list_drafts() -> list[dict[str, Any]]:
        with store.connect() as conn:
            rows = conn.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT 30").fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/messages/{raw_message_id}/spot-check")
    async def spot_check(raw_message_id: int, body: SpotCheckRequest) -> dict[str, Any]:
        try:
            return engine.submit_spot_check(raw_message_id, body.verdict, body.rationale)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ---- Three-Layer Memory ----
    @app.get("/api/memory")
    async def get_memory() -> dict[str, Any]:
        return {
            "procedural": memory.list_rules(include_history=True),
            "semantic_users": memory.list_users(),
            "semantic_facts": memory.list_semantic_facts(include_invalidated=True),
            "episodic": memory.list_episodic_cases(limit=40),
        }

    @app.post("/api/memory/rules")
    async def create_rule(body: RuleCreateRequest) -> dict[str, Any]:
        return memory.add_or_update_rule(
            rule_key=body.rule_key,
            rule_type=body.rule_type,
            title=body.title,
            rule_text=body.rule_text,
            pattern_keywords=body.pattern_keywords,
            explicit_command=body.explicit_command,
        )

    @app.post("/api/memory/rules/{rule_id}/promote")
    async def promote_rule(rule_id: int) -> dict[str, Any]:
        try:
            return memory.promote_rule(rule_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/memory/rules/{rule_id}/rollback")
    async def rollback_rule(rule_id: int) -> dict[str, Any]:
        try:
            return memory.rollback_rule(rule_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/memory/users/merge")
    async def merge_users(body: MergeUsersRequest) -> dict[str, Any]:
        try:
            user = memory.merge_canonical_users(body.primary_user_id, body.secondary_user_id)
            with store.connect() as conn:
                tids = [r["id"] for r in conn.execute("SELECT id FROM topics").fetchall()]
            for tid in tids:
                engine.recompute_topic_dimensions(tid)
            return {"ok": True, "user": user}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/memory/facts")
    async def create_fact(body: FactCreateRequest) -> dict[str, Any]:
        return memory.upsert_semantic_fact(body.fact_key, body.category, body.content)

    # ---- Command Room & Beeper Agent ----
    @app.get("/api/command/history")
    async def command_history(project_slug: str | None = Query(None)) -> list[dict[str, Any]]:
        return command_room.get_history(limit=40, project_slug=project_slug)

    @app.post("/api/command")
    async def run_command(body: CommandRequest) -> dict[str, Any]:
        return await command_room.handle_command(body.message, project_slug=body.project_slug)

    @app.post("/api/agent/command")
    async def run_agent_slash_command(body: CommandRequest) -> dict[str, Any]:
        reply = await agent_daemon.execute_chat_command(body.message, project_slug=body.project_slug)
        return {"ok": True, "project_slug": body.project_slug or store.get_active_project_group().get("slug"), "reply": reply}

    @app.get("/api/agent/completions")
    async def get_agent_completions(
        prefix: str = Query("/"),
        project_slug: str | None = Query(None),
    ) -> dict[str, Any]:
        slug = project_slug or store.get_active_project_group().get("slug")
        comp = agent_daemon.get_completions(prefix, project_slug=slug)
        p = "\\" if (prefix or "").strip().startswith("\\") else "/"
        items: list[dict[str, str]] = []
        has_space = " " in (prefix or "").lstrip()
        if has_space and comp.get("subcommands"):
            for s in comp["subcommands"]:
                val = str(s.get("value") or "")
                items.append({"insert": val, "display": val, "desc": str(s.get("desc") or "")})
        else:
            for c in comp.get("commands") or []:
                items.append(
                    {
                        "insert": str(c.get("command") or f"{p}{c.get('name', '')}"),
                        "display": f"{p}{c.get('usage') or c.get('name', '')}",
                        "desc": f"[{c.get('category', '')}] {c.get('desc', '')}".strip(),
                    }
                )
        return {"ok": True, **comp, "items": items}

    @app.post("/api/daemon/palettes/sync")
    async def sync_live_palettes() -> dict[str, Any]:
        res = await agent_daemon.sync_live_command_palettes_once()
        return {"ok": True, **res}

    @app.post("/api/agent/command/stream")
    async def stream_agent_slash_command(body: CommandRequest) -> StreamingResponse:
        group = (
            store.get_project_group(body.project_slug)
            if body.project_slug
            else store.get_active_project_group()
        ) or store.get_active_project_group()
        slug = group["slug"]

        async def _event_stream():
            meta = {
                "type": "meta",
                "project_slug": slug,
                "group_name": group.get("name") or slug,
                "icon": group.get("icon") or "🤖",
                "transport": "matrix" if matrix_bot.is_configured(slug) else "beeper",
            }
            yield f"data: {json.dumps(meta, ensure_ascii=False)}\n\n"
            try:
                async for ev in agent_daemon.stream_execute_chat_command(body.message, project_slug=slug):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except Exception as exc:
                err_ev = {"type": "done", "reply": f"🤖 Error: {exc}", "thought": ""}
                yield f"data: {json.dumps(err_ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


app = create_app()
