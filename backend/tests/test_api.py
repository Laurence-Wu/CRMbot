from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.connectors.beeper import classify_beeper_channel, is_wechat_account
from app.connectors.discord_conn import DiscordConnector, extract_discord_invite_code
from app.connectors.x_conn import normalize_x_handle, parse_jina_x_markdown
from app.db import Database
from app.main import create_app
from app.sanitizer import sanitize_for_llm


def _make_client() -> TestClient:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    # Disable real LLM calls in unit tests to guarantee deterministic fast execution
    test_db.set_setting("deepseek_api_key", "")
    app = create_app(test_db)
    return TestClient(app)


def _make_agent_daemon(tmp_path):
    from app.agent_daemon import BeeperAgentDaemon
    from app.command_room import CommandRoom
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.engine import SignalEngine
    from app.llm import DeepSeekClient
    from app.memory import MemoryService

    store = Database(tmp_path / "crm.db")
    store.set_setting("deepseek_api_key", "")
    llm = DeepSeekClient(store)
    memory = MemoryService(store)
    beeper = BeeperConnector(store)
    engine = SignalEngine(store, llm, memory, beeper, GitHubConnector(store), RedditConnector(store))
    return BeeperAgentDaemon(store, beeper, engine, CommandRoom(store, llm, memory, engine))


def test_sanitizer_redacts_secrets_and_pii():
    raw = "Contact alice@example.com or 415-555-0199 with sk-1234567890abcdef123456 and /Users/laurence/secret"
    cleaned = sanitize_for_llm(raw)
    assert "alice@example.com" not in cleaned
    assert "415-555-0199" not in cleaned
    assert "sk-1234567890abcdef123456" not in cleaned
    assert "/Users/laurence/" not in cleaned
    assert "[REDACTED_API_KEY]" in cleaned
    assert "[REDACTED_EMAIL]" in cleaned


def test_reopening_database_keeps_default_project_ids_and_sequence(tmp_path):
    path = tmp_path / "existing.db"
    store = Database(path)
    with store.connect() as conn:
        before = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'project_groups'").fetchone()[0]
        projects = [tuple(row) for row in conn.execute("SELECT id, slug FROM project_groups ORDER BY id")]
    with Database(path).connect() as conn:
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'project_groups'").fetchone()[0] == before
        assert [tuple(row) for row in conn.execute("SELECT id, slug FROM project_groups ORDER BY id")] == projects


@pytest.mark.parametrize(
    "chat,patch_status,expected_write,expected_ok",
    [
        ({"network": "Beeper", "draft": None}, 200, True, True),
        ({"network": "Beeper", "draft": None}, 409, True, False),
        ({"network": "Beeper", "draft": {"text": "my draft"}}, 200, False, False),
        ({"network": "Beeper", "draft": {"attachments": {"upload": {}}}}, 200, False, False),
        ({"network": "WeChat", "draft": None}, 200, False, False),
        ({"network": "Beeper", "isReadOnly": True}, 200, False, False),
    ],
)
def test_beeper_draft_prefill_never_clears_input(tmp_path, monkeypatch, chat, patch_status, expected_write, expected_ok):
    daemon = _make_agent_daemon(tmp_path)
    daemon.db.set_setting("beeper_access_token", "test-token")
    writes = []

    def respond(request):
        assert request.url.path == "/v1/chats/!test:beeper.local"
        if request.method == "GET":
            assert request.url.params["maxParticipantCount"] == "0"
            return httpx.Response(200, json=chat)
        assert request.method == "PATCH"
        writes.append(json.loads(request.content))
        return httpx.Response(patch_status)

    monkeypatch.setattr(daemon.beeper, "_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    result = asyncio.run(daemon.beeper.write_draft_in_place("!test:beeper.local", "Prepared reply"))
    assert result["ok"] == expected_ok
    assert writes == ([{"draft": {"text": "Prepared reply"}}] if expected_write else [])


def test_slash_draft_without_action_leaves_topic_active(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    with daemon.db.connect() as conn:
        conn.execute("UPDATE project_groups SET demo_chat_id = '!project:test' WHERE slug = 'hypit'")
        topic_id = conn.execute(
            """INSERT INTO topics (project_slug, title, summary, status, created_at, updated_at, last_activity_at)
               VALUES ('hypit', 'Reply here', '', 'active', '2025-01-01', '2025-01-01', '2025-01-01')"""
        ).lastrowid
    push = AsyncMock(return_value={"ok": False, "message": "已有草稿"})
    monkeypatch.setattr(daemon.beeper, "write_draft_in_place", push)
    draft_llm = AsyncMock(return_value="Fresh reply")
    monkeypatch.setattr(daemon.engine.llm, "chat_text", draft_llm)

    invalid = asyncio.run(daemon.execute_chat_command(f"/draft {topic_id} adop", project_slug="hypit"))
    assert "可以加上" in invalid
    push.assert_not_awaited()
    instruction = "adopt a friendly tone and ask for version details"
    reply = asyncio.run(daemon.execute_chat_command(f"/draft {topic_id} {instruction}", project_slug="hypit"))
    assert "已有草稿" in reply and "> Fresh reply" in reply
    push.assert_awaited_once_with("!project:test", "Fresh reply")
    assert instruction in draft_llm.await_args.kwargs["user_prompt"]
    with daemon.db.connect() as conn:
        assert conn.execute("SELECT status FROM topics WHERE id = ?", (topic_id,)).fetchone()[0] == "active"
        assert tuple(conn.execute("SELECT action_type, pushed_to_beeper, content FROM drafts").fetchone()) == (
            "reply", 0, "Fresh reply",
        )


def test_beeper_ignores_wechat_and_allows_discord_x():
    wechat_acc = {"accountID": "local-wechat_1", "network": "WeChat", "bridge": {"type": "wechat"}}
    discord_acc = {"accountID": "discordgo_1", "network": "Discord", "bridge": {"type": "discordgo"}}
    x_acc = {"accountID": "twitter_1", "network": "X", "bridge": {"type": "twitter"}}
    assert is_wechat_account(wechat_acc) is True
    assert classify_beeper_channel(wechat_acc) is None
    assert classify_beeper_channel(discord_acc) == "discord"
    assert classify_beeper_channel(x_acc) == "x"


def test_sandbox_triage_seven_dimensions_and_one_id_dedup():
    client = _make_client()
    res = client.post("/api/sandbox/load")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["by_pool"]["noise"] >= 3
    assert data["by_pool"]["support_faq"] >= 2
    assert data["by_pool"]["signal"] >= 8

    briefing = client.get("/api/briefing").json()
    assert briefing["scanned_total"] == data["total_sandbox_items"]
    assert briefing["noise_blocked"] >= 3
    assert briefing["support_faq_count"] >= 2
    assert len(briefing["borderline_spot_checks"]) >= 2

    topics = client.get("/api/topics?status=active").json()
    assert len(topics) >= 4
    for t in topics:
        dims = t["dimensions"]
        # Verify all 7 objective dimensions exist and ZERO black-box score keys exist
        for k in (
            "evidence_completeness",
            "independent_reach",
            "actionability_layer",
            "objective_identity",
            "existing_asset_collision",
            "pr_diff_fingerprint",
            "temporal_rhythm",
        ):
            assert k in dims
        assert "score" not in dims
        assert "priority_score" not in t

    # Verify KevSpam across Discord/X/Reddit is deduplicated to 1 unique user
    tiktok_topic = next((t for t in topics if "TikTok" in t["title"]), None)
    assert tiktok_topic is not None
    assert tiktok_topic["unique_users"] == 1
    assert tiktok_topic["channel_count"] == 3
    assert tiktok_topic["dimensions"]["independent_reach"]["single_user_crosspost"] is True

    # Verify Windows Worker topic links PR #514
    win_topic = next((t for t in topics if "Windows" in t["title"]), None)
    assert win_topic is not None
    assert 514 in win_topic["linked_pr_numbers"]


def test_snooze_resurface_and_draft_actions():
    client = _make_client()
    client.post("/api/sandbox/load")
    topics = client.get("/api/topics?status=active").json()
    tid = topics[0]["id"]

    # Snooze via action endpoint
    act_res = client.post(
        f"/api/topics/{tid}/action",
        json={"action_type": "snooze", "channel": "discord", "reason": "下个版本再看"},
    )
    assert act_res.status_code == 200
    assert act_res.json()["draft"]["channel"] == "discord"

    snoozed = client.get("/api/topics?status=snoozed").json()
    assert any(t["id"] == tid for t in snoozed)

    # Trigger threshold spike -> should resurface automatically
    spike = client.post(f"/api/topics/{tid}/simulate-spike").json()
    assert spike["status"] == "resurfaced"
    assert "热度新增长" in spike["resurface_note"]

    # Clarification Boomerang draft
    clarify = client.post(
        f"/api/topics/{tid}/action",
        json={"action_type": "clarify", "channel": "github", "reason": "缺日志"},
    ).json()
    assert clarify["ok"] is True
    draft_content = clarify["draft"]["content"]
    assert "日志" in draft_content or "log" in draft_content.lower()


def test_three_layer_memory_promotion_gate_rollback_and_command_room():
    client = _make_client()
    client.post("/api/sandbox/load")

    # Single implicit correction -> candidate (does NOT pollute active rules immediately)
    r1 = client.post(
        "/api/memory/rules",
        json={
            "rule_key": "test_promo_gate",
            "rule_type": "triage_noise",
            "title": "测试晋升门槛",
            "rule_text": "拦截测试词",
            "pattern_keywords": ["wen_airdrop"],
            "explicit_command": False,
        },
    ).json()
    assert r1["promoted"] is False
    assert r1["rule"]["status"] == "candidate"

    # Second identical correction -> reaches threshold=2 and promotes to active
    r2 = client.post(
        "/api/memory/rules",
        json={
            "rule_key": "test_promo_gate",
            "rule_type": "triage_noise",
            "title": "测试晋升门槛",
            "rule_text": "拦截测试词",
            "pattern_keywords": ["wen_airdrop"],
            "explicit_command": False,
        },
    ).json()
    assert r2["promoted"] is True
    assert r2["rule"]["status"] == "active"

    # Rollback rule
    rb = client.post(f"/api/memory/rules/{r2['rule']['id']}/rollback").json()
    assert rb["rolled_back"]["status"] == "rolled_back"

    # Command Room: explicit rule, priority watch, Pre-Flight Check, Close the Loop
    c_rule = client.post("/api/command", json={"message": "以后凡是提导出PR工程文件的直接拦截"}).json()
    assert c_rule["intent"] == "set_rule"

    c_watch = client.post("/api/command", json={"message": "把 @mayachen_ai 设为重点关注"}).json()
    assert c_watch["intent"] == "priority_watch"

    c_pf = client.post("/api/command", json={"message": "如果我改掉 SVML 语法报错，过去谁吐槽或依赖过？"}).json()
    assert c_pf["intent"] == "preflight_check"
    assert len(c_pf["payload"]["hits"]) >= 1

    c_loop = client.post("/api/command", json={"message": "PR #514 修好了，当初谁提过？"}).json()
    assert c_loop["intent"] == "close_loop"
    assert len(c_loop["payload"]["hits"]) >= 1


def test_sources_quick_add_and_remove():
    client = _make_client()
    added = client.post(
        "/api/sources",
        json={
            "source_type": "reddit_subreddit",
            "identifier": "r/OpenSourceAI",
            "display_name": "r/OpenSourceAI",
            "description": "Test subreddit",
        },
    )
    assert added.status_code == 200
    src_id = added.json()["id"]
    sources = client.get("/api/sources").json()
    assert any(s["id"] == src_id for s in sources)

    removed = client.delete(f"/api/sources/{src_id}")
    assert removed.status_code == 200
    sources_after = client.get("/api/sources").json()
    assert not any(s["id"] == src_id for s in sources_after)


def test_discovery_endpoint_and_beeper_dedicated_rooms():
    client = _make_client()
    # Both /api/discovery and /api/discovery/hypit should be available and expose monitored boolean
    r1 = client.get("/api/discovery?q=hypit")
    assert r1.status_code == 200
    d1 = r1.json()
    assert "github" in d1 and "reddit" in d1 and "beeper" in d1
    for sub in d1["reddit"]["subreddits"]:
        assert "monitored" in sub and "is_monitored" in sub

    r2 = client.get("/api/discovery/hypit?q=hypit")
    assert r2.status_code == 200

    # Beeper rooms listing endpoint returns configured IDs cleanly even without token
    rooms_resp = client.get("/api/beeper/rooms")
    assert rooms_resp.status_code == 200
    rooms_data = rooms_resp.json()
    assert "demo_chat_id" in rooms_data and "github_feed_chat_id" in rooms_data

    # Pushing GitHub feed without configured room returns graceful structured response
    gh_push = client.post("/api/beeper/github-feed/push", json={"limit": 5, "include_sandbox": True})
    assert gh_push.status_code == 200
    assert gh_push.json()["ok"] is False
    assert "尚未配置" in gh_push.json()["message"]


def test_project_groups_and_explicit_x_discord_status():
    client = _make_client()
    # Status exposes explicit discord_status, x_status, active_group=hypit, and project_groups
    st = client.get("/api/status").json()
    assert "discord_status" in st["beeper"]
    assert "x_status" in st["beeper"]
    assert st["active_group"]["slug"] == "hypit"
    assert st["active_group"]["beeper_tag"] == "u.hypit"

    # Create a second extensible project group and verify activation
    created = client.post(
        "/api/groups",
        json={
            "slug": "nextproj",
            "name": "NextProj",
            "description": "Second project workspace",
            "query_keywords": "nextproj, agent",
            "activate": True,
            "setup_beeper_rooms": False,
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["ok"] is True
    assert body["group"]["slug"] == "nextproj"
    assert body["group"]["beeper_tag"] == "u.nextproj"

    groups_res = client.get("/api/groups").json()
    assert groups_res["active_group"]["slug"] == "nextproj"
    assert len(groups_res["groups"]) == 4

    # Switch back to hypit
    react = client.post("/api/groups/hypit/activate")
    assert react.status_code == 200
    assert react.json()["active_group"]["slug"] == "hypit"


def test_x_markdown_parser_and_discord_helpers():
    assert normalize_x_handle("https://x.com/hypitai?s=20") == "hypitai"
    assert normalize_x_handle("@hypitai") == "hypitai"
    assert extract_discord_invite_code("https://discord.gg/85hnyQnxpn") == "85hnyQnxpn"
    assert extract_discord_invite_code("https://discord.com/invite/DaSMDHM2bS") == "DaSMDHM2bS"

    sample_md = """Title: Hypit AI (@hypitai) on X

Hypit AI

184 posts

# Hypit AI

@hypitai

Clone any viral video with AI agents.

[10 Following](https://x.com/hypitai/following)[3,125 Followers](https://x.com/hypitai/verified_followers)

## Hypit AI’s posts

*   [](https://x.com/hypitai/status/2119837642947006539)Pinned    [Hypit AI](https://x.com/hypitai) [@hypitai](https://x.com/hypitai)  [Nov 9](https://x.com/hypitai/status/2119837642947006539)   Meet the world's #1 viral ad cloner. 100 variants with SVML.  [Video 5](blob:https://x.com/123) 96 134 334 267K
*   [](https://x.com/hypitai/status/2126302380354584828)   [Hypit AI](https://x.com/hypitai) [@hypitai](https://x.com/hypitai)  [Nov 27](https://x.com/hypitai/status/2126302380354584828)   Thanks for sharing!  [](https://x.com/tantanyuli/status/2122358029085753450)[阳阳](https://x.com/tantanyuli) [@tantanyuli](https://x.com/tantanyuli)  [Nov 16](https://x.com/tantanyuli/status/2122358029085753450)  AI复刻爆款视频实测 Hypit 很好用  1 3 516
"""
    parsed = parse_jina_x_markdown(sample_md, "@hypitai", limit=10)
    assert parsed["profile"]["followers"] == "3,125"
    assert parsed["profile"]["posts_count"] == "184"
    assert len(parsed["posts"]) == 2
    p0, p1 = parsed["posts"][0], parsed["posts"][1]
    assert p0["source_type"] == "x"
    assert p0["external_id"] == "x_hypitai_2119837642947006539"
    assert p0["metadata"]["is_pinned"] is True
    assert p0["metadata"]["has_published_video"] is True
    assert "viral ad cloner" in p0["content"]
    assert "Quoted @tantanyuli" in p1["content"]
    assert p1["metadata"]["quoted_handle"] == "@tantanyuli"


def test_default_tri_channel_sources_and_daemon_commands():
    import asyncio
    from app.agent_daemon import BeeperAgentDaemon
    from app.command_room import CommandRoom
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.connectors.x_conn import XPublicConnector
    from app.engine import SignalEngine
    from app.llm import DeepSeekClient
    from app.memory import MemoryService

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.set_setting("deepseek_api_key", "")
    client = TestClient(create_app(test_db))

    sources = client.get("/api/sources").json()
    pairs = {(s["source_type"], s["identifier"]) for s in sources}
    assert ("github_repo", "hypit-ai/hypit") in pairs
    assert ("x_handle", "hypitai") in pairs
    assert ("discord_server", "1534424077157138452") in pairs
    assert ("beeper_x", "auto") in pairs
    assert ("beeper_discord", "auto") in pairs

    st = client.get("/api/status").json()
    assert st["x_public"]["count"] == 1
    assert st["discord_servers"]["count"] >= 2

    llm = DeepSeekClient(test_db)
    memory = MemoryService(test_db)
    beeper = BeeperConnector(test_db)
    github = GitHubConnector(test_db)
    reddit = RedditConnector(test_db)
    x_pub = XPublicConnector(test_db)
    dc_conn = DiscordConnector(test_db)
    engine = SignalEngine(test_db, llm, memory, beeper, github, reddit, x_public=x_pub, discord=dc_conn)
    cmd_room = CommandRoom(test_db, llm, memory, engine)
    daemon = BeeperAgentDaemon(test_db, beeper, engine, cmd_room)

    async def run_cmds():
        src_out = await daemon.execute_chat_command("/sources", project_slug="hypit")
        assert "hypitai" in src_out and "1534424077157138452" in src_out
        add_out = await daemon.execute_chat_command("/watch x @openai", project_slug="hypit")
        assert "添加监控源" in add_out and "openai" in add_out
        rem_out = await daemon.execute_chat_command("/unwatch openai", project_slug="hypit")
        assert "已移除监控源" in rem_out
        help_out = await daemon.execute_chat_command("/help", project_slug="hypit")
        assert "/sources" in help_out and "/watch" in help_out and "/repos" in help_out and "/clear" in help_out
        bots_out = await daemon.execute_chat_command("/bots", project_slug="agent-reach")
        assert "agent-reach" in bots_out and "vincentwei1021" in bots_out and "hypit" in bots_out
        rules_out = await daemon.execute_chat_command("/rules", project_slug="agent-reach")
        assert "Procedural Memory" in rules_out
        rule_add = await daemon.execute_chat_command("/rule 拦截纯广告推广", project_slug="agent-reach")
        assert "Procedural Memory" in rule_add

    asyncio.run(run_cmds())


def test_reddit_watch_scopes_search_to_community_and_project(tmp_path):
    client = TestClient(create_app(Database(tmp_path / "reddit-watch.db")))
    slug = "vincentwei1021"

    def command(message: str, project_slug: str = slug) -> str:
        return client.post("/api/agent/command", json={
            "project_slug": project_slug, "message": message,
        }).raise_for_status().json()["reply"]

    assert "OAuth 授权" in command('/watch reddit r/ClaudeSkills "video-shotcraft"')
    assert "OAuth 授权" in command("/watch reddit r/BestGitHubRepos")
    sources = client.get("/api/sources", params={"project_slug": slug}).raise_for_status().json()
    reddit_sources = {s["source_type"]: s for s in sources if s["source_type"].startswith("reddit_")}
    scoped = reddit_sources["reddit_keyword"]
    assert scoped["identifier"] == 'subreddit:claudeskills "video-shotcraft"'
    assert scoped["url"] == "https://www.reddit.com/r/claudeskills/search/?q=%22video-shotcraft%22&restrict_sr=on"
    assert reddit_sources["reddit_subreddit"]["identifier"] == "r/bestgithubrepos"
    assert "实时读取需要 Reddit OAuth 授权" in command("/sources")
    reddit_reply = command("/updates reddit")
    assert "用户评论" in reddit_reply and "`/sources`" in reddit_reply
    assert "video-shotcraft" not in command("/sources", "agent-reach")
    detail = client.get(f"/api/projects/{slug}", params={"include_activity": True}).raise_for_status().json()
    assert detail["reddit_oauth_configured"] is False
    assert "reddit" in detail["platforms"]


def test_multi_bot_scoping_clear_history_and_agent_01_url_builder():
    import asyncio
    from app.llm import DeepSeekClient

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.set_setting("deepseek_api_key", "")
    client = TestClient(create_app(test_db))

    # 1. Verify all 3 default bots/groups are seeded with isolated sources
    groups_res = client.get("/api/groups").json()
    slugs = {g["slug"] for g in groups_res["groups"]}
    assert {"hypit", "agent-reach", "vincentwei1021"}.issubset(slugs)

    ar_sources = client.get("/api/sources?project_slug=agent-reach").json()
    assert any(s["identifier"] == "Panniantong/Agent-Reach" for s in ar_sources)
    assert any(s["identifier"] == "1560870127292121099" for s in ar_sources)

    vw_sources = client.get("/api/sources?project_slug=vincentwei1021").json()
    assert any(s["source_type"] == "github_user" and s["identifier"] == "Vincentwei1021" for s in vw_sources)

    # 2. Verify URL normalization for agent_01 openai-next endpoint
    assert DeepSeekClient._build_chat_url("https://api.openai-next.com") == "https://api.openai-next.com/v1/chat/completions"
    assert DeepSeekClient._build_chat_url("https://api.openai-next.com/v1") == "https://api.openai-next.com/v1/chat/completions"
    assert DeepSeekClient._build_chat_url("https://api.deepseek.com") == "https://api.deepseek.com/chat/completions"

    # 3. Verify project isolation & clear-history wipes only hypit
    client.post("/api/sandbox/load")
    assert client.get("/api/briefing?project_slug=hypit").json()["scanned_total"] > 0
    assert client.get("/api/briefing?project_slug=vincentwei1021").json()["scanned_total"] == 0

    # Insert a message into vincentwei1021 directly and verify clearing hypit leaves vincentwei1021 intact
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.engine import SignalEngine
    from app.memory import MemoryService

    engine = SignalEngine(
        test_db,
        DeepSeekClient(test_db),
        MemoryService(test_db),
        BeeperConnector(test_db),
        GitHubConnector(test_db),
        RedditConnector(test_db),
    )
    asyncio.run(
        engine.ingest_message(
            {
                "source_type": "github_issue",
                "external_id": "Vincentwei1021/video-shotcraft#issue-999",
                "channel_name": "Vincentwei1021/video-shotcraft (Issue)",
                "url": "https://github.com/Vincentwei1021/video-shotcraft/issues/999",
                "author_handle": "devuser",
                "author_display": "devuser",
                "title": "[video-shotcraft] Issue #999: Support 4K export",
                "content": "Please support 4K export with ffmpeg hardware acceleration.",
                "metadata": {"repo": "Vincentwei1021/video-shotcraft", "issue_number": 999},
            },
            project_slug="vincentwei1021",
        )
    )
    assert client.get("/api/briefing?project_slug=vincentwei1021").json()["scanned_total"] == 1

    clr = client.post(
        "/api/groups/hypit/clear-history",
        json={"clear_beeper": False, "post_welcome": False},
    ).json()
    assert clr["ok"] is True
    assert client.get("/api/briefing?project_slug=hypit").json()["scanned_total"] == 0
    assert client.get("/api/briefing?project_slug=vincentwei1021").json()["scanned_total"] == 1

    # 4. Verify /api/agent/command slash routing for vincentwei1021
    iss_res = client.post("/api/agent/command", json={"message": "/issues", "project_slug": "vincentwei1021"}).json()
    assert iss_res["ok"] is True
    assert "video-shotcraft" in iss_res["reply"]
    search_res = client.post("/api/agent/command", json={"message": "/search 4K", "project_slug": "vincentwei1021"}).json()
    assert "4K" in search_res["reply"]


def test_quiet_mode_notify_toggle_and_multiturn_context():
    import asyncio
    from app.command_room import CommandRoom
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.engine import SignalEngine
    from app.llm import DeepSeekClient
    from app.memory import MemoryService

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.set_setting("deepseek_api_key", "")
    client = TestClient(create_app(test_db))

    # 1. Quiet-by-default: beeper_github_auto_push defaults to false
    st = client.get("/api/status").json()
    assert st["beeper"]["github_auto_push"] is False

    # 2. Per-bot /notify status, on, off
    n_default = client.post("/api/agent/command", json={"message": "/notify", "project_slug": "vincentwei1021"}).json()
    assert n_default["ok"] is True
    assert "OFF" in n_default["reply"]

    n_on = client.post("/api/agent/command", json={"message": "/notify on", "project_slug": "vincentwei1021"}).json()
    assert n_on["ok"] is True
    assert "ON" in n_on["reply"]
    # Other bots remain OFF
    n_other = client.post("/api/agent/command", json={"message": "/notify status", "project_slug": "agent-reach"}).json()
    assert "OFF" in n_other["reply"]

    n_off = client.post("/api/agent/command", json={"message": "/notify off", "project_slug": "vincentwei1021"}).json()
    assert n_off["ok"] is True
    assert "OFF" in n_off["reply"]

    # 3. Verify CommandRoom passes prior per-project turns to llm.chat_agent_reply
    captured_histories: list[list[dict[str, str]]] = []

    class StubLLM(DeepSeekClient):
        async def chat_agent_reply(self, system_prompt, user_message, context_text="", history=None):
            captured_histories.append(list(history or []))
            return f"Echo({len(history or [])}): {user_message}"

    llm = StubLLM(test_db)
    memory = MemoryService(test_db)
    beeper = BeeperConnector(test_db)
    github = GitHubConnector(test_db)
    reddit = RedditConnector(test_db)
    engine = SignalEngine(test_db, llm, memory, beeper, github, reddit)
    room = CommandRoom(test_db, llm, memory, engine)

    async def run_turns():
        r1 = await room.handle_command("Which repo has the most stars?", project_slug="vincentwei1021")
        assert "Echo(0)" in r1["reply"]
        r2 = await room.handle_command("Tell me more about the first one", project_slug="vincentwei1021")
        assert "Echo(2)" in r2["reply"]
        # Different project should have isolated empty history
        r3 = await room.handle_command("Any open issues?", project_slug="agent-reach")
        assert "Echo(0)" in r3["reply"]

    asyncio.run(run_turns())
    assert len(captured_histories) == 3
    assert captured_histories[0] == []
    assert len(captured_histories[1]) == 2
    assert captured_histories[1][0]["role"] == "user"
    assert "most stars" in captured_histories[1][0]["content"]
    assert captured_histories[1][1]["role"] == "assistant"
    assert captured_histories[2] == []


def test_slash_commands_and_help_routing():
    client = _make_client()
    project = {"project_slug": "vincentwei1021"}
    path = "/api/agent/command"

    for message in ("/", "/help"):
        reply = client.post(path, json={**project, "message": message}).raise_for_status().json()["reply"]
        assert "/status" in reply and "/help" in reply

    repos = client.post(path, json={**project, "message": "/help repos"}).raise_for_status().json()
    assert "/repos" in repos["reply"] and "GitHub" in repos["reply"]

    status = client.post(path, json={**project, "message": "/notify status"}).raise_for_status().json()
    assert "OFF" in status["reply"]

    unknown = client.post(path, json={**project, "message": "/unknowncmd"}).raise_for_status().json()
    assert "Unknown command" in unknown["reply"] and "/unknowncmd" in unknown["reply"]


def test_retired_commands_do_not_clear_history_or_store_secrets(tmp_path, monkeypatch):
    database = Database(tmp_path / "slash-only.db")
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO command_history (project_slug, role, message, created_at) "
            "VALUES ('hypit', 'user', 'Keep this chat history', '2025-01-01')",
        )

    def unexpected(*args, **kwargs):
        pytest.fail("A retired command reached conversation processing")

    monkeypatch.setattr("app.command_room.CommandRoom.handle_command", unexpected)
    monkeypatch.setattr("app.command_room.CommandRoom.stream_handle_command", unexpected)
    client = TestClient(create_app(database))
    for command in (
        "\\", r"\clear", r"\ CLEAR-HISTORY", r"\matrix bind https://matrix.example @fixture:example old-token",
        r"\use hypit", r"\bot hypit", r"\quit", r"\exit",
    ):
        request = {"message": command, "project_slug": "hypit"}
        for endpoint in ("/api/command", "/api/agent/command"):
            reply = client.post(endpoint, json=request).raise_for_status().json()["reply"]
            assert "命令以" in reply and "/help" in reply and "old-token" not in reply
        response = client.post("/api/agent/command/stream", json=request).raise_for_status()
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert [event["type"] for event in events] == ["meta", "done"]
        assert "命令以" in events[-1]["reply"] and "/help" in events[-1]["reply"] and "old-token" not in events[-1]["reply"]
        assert not events[-1].get("conversation_cleared")

    history = client.get("/api/command/history", params={"project_slug": "hypit"}).raise_for_status().json()
    assert [item["message"] for item in history] == ["Keep this chat history"]


def test_literal_backslash_text_still_reaches_conversation(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    stream = Mock()

    async def reply(text, **kwargs):
        stream(text, **kwargs)
        yield {"type": "done", "reply": "Sample answer."}

    monkeypatch.setattr(daemon.command_room, "stream_handle_command", reply)
    path = r"\build\output.log"

    async def run():
        for message, question in ((path, path), (f"/ask {path}", path), (r"/ask Explain \clear", r"Explain \clear")):
            result = await daemon.execute_chat_command(message, project_slug="hypit")
            assert result.endswith("Sample answer.")
            stream.assert_called_with(question, project_slug="hypit")

    asyncio.run(run())


def test_group_icon_and_persona_freedom():
    client = _make_client()

    ic = client.post("/api/agent/command", json={"message": "/icon 🚀", "project_slug": "vincentwei1021"}).json()
    assert ic["ok"] is True and "🚀" in ic["reply"]

    p_set = client.post(
        "/api/agent/command",
        json={"message": "/persona Be direct, proactive, and suggest code fixes.", "project_slug": "vincentwei1021"},
    ).json()
    assert p_set["ok"] is True and "Be direct" in p_set["reply"]

    p_show = client.post("/api/agent/command", json={"message": "/persona", "project_slug": "vincentwei1021"}).json()
    assert "Be direct" in p_show["reply"]


def test_matrix_credentials_storage_masking_and_env_fallback(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))

    # Initially unconfigured
    creds_empty = test_db.get_group_matrix_credentials("hypit")
    assert creds_empty["user_id"] == "" and creds_empty["access_token"] == ""

    # Env fallback works when DB columns are blank
    monkeypatch.setenv("MATRIX_HOMESERVER", "https://matrix.example.org/")
    monkeypatch.setenv("MATRIX_BOT_HYPIT_USER_ID", "@hypit_bot:matrix.example.org")
    monkeypatch.setenv("MATRIX_BOT_HYPIT_ACCESS_TOKEN", "syt_secret_env_token")
    creds_env = test_db.get_group_matrix_credentials("hypit")
    assert creds_env["homeserver"] == "https://matrix.example.org"
    assert creds_env["user_id"] == "@hypit_bot:matrix.example.org"
    assert creds_env["access_token"] == "syt_secret_env_token"

    # DB overrides env and list_project_groups masks access_token
    test_db.update_project_group(
        "hypit",
        matrix_homeserver="https://custom.matrix.org",
        matrix_user_id="@hypit_db:custom.matrix.org",
        matrix_access_token="syt_secret_db_token",
    )
    groups = test_db.list_project_groups()
    hypit = next(g for g in groups if g["slug"] == "hypit")
    assert hypit["matrix_configured"] is True
    assert hypit["matrix_user_id"] == "@hypit_db:custom.matrix.org"
    assert "syt_secret_db_token" not in str(hypit)


def test_matrix_bot_connector_sends_and_edits_formatted_message(tmp_path, monkeypatch):
    from app.connectors import matrix_bot

    test_db = Database(tmp_path / "matrix.db")
    test_db.update_project_group(
        "hypit",
        matrix_homeserver="https://matrix.test",
        matrix_user_id="@hypit:matrix.test",
        matrix_access_token="syt_mock",
    )
    conn = matrix_bot.MatrixBotConnector(test_db)
    events = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT" and request.url.host == "matrix.test"
        assert request.headers["Authorization"] == "Bearer syt_mock"
        if request.url.path.startswith("/_matrix/client/v3/rooms/!room:test/send/m.room.message/"):
            events.append(json.loads(request.content))
            return httpx.Response(200, json={"event_id": "$evt123"})
        if request.url.path.startswith("/_matrix/client/v3/rooms/!room:test/redact/$evt123/"):
            return httpx.Response(200, json={"event_id": "$redacted"})
        raise AssertionError(f"Unexpected Matrix endpoint {request.url.path}")

    client_class = httpx.AsyncClient
    monkeypatch.setattr(matrix_bot.httpx, "AsyncClient", lambda **kwargs: client_class(
        transport=httpx.MockTransport(handler), **kwargs,
    ))

    async def run():
        text = "\u200bHello **world**\n\n[Project](https://example.test/project)\n\n<script>unsafe</script>"
        sent = await conn.send_message("hypit", "!room:test", text)
        assert sent["ok"] and sent["event_id"] == "$evt123"
        edited = await conn.edit_message("hypit", "!room:test", "$evt123", "Edited `text`")
        assert edited["ok"]
        redacted = await conn.redact_message("hypit", "!room:test", "$evt123")
        assert redacted["ok"]

    asyncio.run(run())
    sent, edited = events
    assert sent["msgtype"] == "m.text" and sent["format"] == "org.matrix.custom.html"
    assert sent["body"].startswith("\u200bHello world") and "**" not in sent["body"]
    assert "https://example.test/project" in sent["body"]
    assert "<strong>world</strong>" in sent["formatted_body"]
    assert 'href="https://example.test/project"' in sent["formatted_body"]
    assert "<script>" not in sent["formatted_body"]
    assert "&lt;script&gt;unsafe&lt;/script&gt;" in sent["formatted_body"]

    replacement = edited["m.new_content"]
    assert edited["m.relates_to"] == {"rel_type": "m.replace", "event_id": "$evt123"}
    assert replacement["msgtype"] == edited["msgtype"] == "m.text"
    assert replacement["format"] == edited["format"] == "org.matrix.custom.html"
    assert replacement["body"] == "Edited text" and "<code>text</code>" in replacement["formatted_body"]
    assert edited["body"] == "* Edited text"
    assert edited["formatted_body"] == f"* {replacement['formatted_body']}"


def test_llm_stream_agent_reply_parses_thought_tags_and_reasoning_content():
    import asyncio
    import json
    import httpx
    from app.llm import DeepSeekClient

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.set_setting("deepseek_api_key", "sk-test-stream")
    test_db.set_setting("deepseek_base_url", "https://mock.llm/v1")
    test_db.set_setting("deepseek_model", "gpt-4.1-mini")
    llm = DeepSeekClient(test_db)

    sse_chunks = [
        {"choices": [{"delta": {"reasoning_content": "Checking repo metrics. "}}]},
        {"choices": [{"delta": {"content": "<thought>Prioritize open issues.</thought>"}}]},
        {"choices": [{"delta": {"content": "Focus on "}}]},
        {"choices": [{"delta": {"content": "video-shotcraft first."}}]},
    ]
    sse_body = "".join(f"data: {json.dumps(c)}\n\n" for c in sse_chunks) + "data: [DONE]\n\n"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body.encode("utf-8"), headers={"content-type": "text/event-stream"})

    orig_async_client = httpx.AsyncClient

    def patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_async_client(*args, **kwargs)

    import app.llm as llm_mod
    prev_cls = llm_mod.httpx.AsyncClient
    llm_mod.httpx.AsyncClient = patched_client
    events = []
    try:
        async def _collect():
            async for ev in llm.stream_agent_reply("sys", "which repo?", context_text="ctx"):
                events.append(ev)
        asyncio.run(_collect())
    finally:
        llm_mod.httpx.AsyncClient = prev_cls

    thoughts = "".join(e["text"] for e in events if e["type"] == "thought_delta")
    contents = "".join(e["text"] for e in events if e["type"] == "content_delta")
    assert "Checking repo metrics." in thoughts
    assert "Prioritize open issues." in thoughts
    assert "Focus on video-shotcraft first." in contents


def test_streaming_slash_freeform_and_matrix_command():
    import json

    client = _make_client()

    # /matrix status when unconfigured
    m_st = client.post("/api/agent/command", json={"message": "/matrix status", "project_slug": "hypit"}).json()
    assert m_st["ok"] is True and "NOT CONFIGURED" in m_st["reply"]

    # /matrix unbind works cleanly
    m_un = client.post("/api/agent/command", json={"message": "/matrix unbind", "project_slug": "hypit"}).json()
    assert m_un["ok"] is True and "Cleared Matrix" in m_un["reply"]

    # Stream trailing question behind /issues via SSE
    with client.stream(
        "POST",
        "/api/agent/command/stream",
        json={"message": "/issues summarize top bugs", "project_slug": "hypit"},
    ) as resp:
        assert resp.status_code == 200
        raw = "".join(resp.iter_text())
    evs = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            evs.append(json.loads(line[5:].strip()))
    types = [e["type"] for e in evs]
    assert "meta" in types
    assert "step" in types
    assert "done" in types
    done_ev = next(e for e in evs if e["type"] == "done")
    assert done_ev["reply"]

    # Fuzzy suggestion on unknown command
    typo = client.post("/api/agent/command", json={"message": "/matrx", "project_slug": "hypit"}).json()
    assert "Did you mean" in typo["reply"] and "/matrix" in typo["reply"]


def test_completions_endpoint_and_cli_completer():
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document
    from app.cli import CRMBotCompleter

    client = _make_client()
    resp = client.get("/api/agent/completions", params={"prefix": "/re", "project_slug": "hypit"}).json()
    assert resp["ok"] is True
    inserts = [it["insert"] for it in resp["items"]]
    assert "/repos" in inserts and "/resolve" in inserts
    menu = client.get("/api/agent/completions", params={"prefix": "/", "project_slug": "hypit"}).json()
    assert [item["insert"] for item in menu["items"]] == [
        f"/{name}" for name in ("inbox", "updates", "brief", "ask", "search", "draft", "help")
    ]
    for prefix, expected in (("/up", "/updates"), ("/cle", "/clear")):
        match = client.get("/api/agent/completions", params={"prefix": prefix, "project_slug": "hypit"}).json()
        assert [item["insert"] for item in match["items"]] == [expected]
    for prefix in ("\\", r"\re", r"\updates d"):
        retired = client.get("/api/agent/completions", params={"prefix": prefix, "project_slug": "hypit"}).json()
        assert not any(retired[key] for key in ("items", "commands", "subcommands"))
    assert client.post("/api/daemon/palettes/sync").json() == {"ok": True, "updated": 0, "cleared": 0}

    # CLI completer without network uses local fallback + bots/repos caches
    comp = CRMBotCompleter(
        "http://127.0.0.1:1",
        lambda: "hypit",
        bots_cache=[{"slug": "hypit", "name": "hypit", "icon": "⚡"}, {"slug": "vincentwei1021", "name": "vincentwei1021", "icon": "🐙"}],
        repos_cache={"hypit": ["hypit/core", "hypit/cli"]},
        remote_fetch=False,
    )
    c1 = list(comp.get_completions(Document("/re"), CompleteEvent()))
    assert any(c.text == "/repos" for c in c1)
    c2 = list(comp.get_completions(Document("/use v"), CompleteEvent()))
    assert any(c.text == "vincentwei1021" for c in c2)
    c3 = list(comp.get_completions(Document("/repos c"), CompleteEvent()))
    assert any(c.text == "hypit/core" for c in c3)
    for prefix in ("\\", "\\re", "\\use v"):
        assert not list(comp.get_completions(Document(prefix), CompleteEvent()))


@pytest.mark.parametrize("draft", ("/", "/ ", "／", "／ "))
def test_cli_typed_slash_opens_quick_menu_and_tab_inserts(draft):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input.defaults import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from app.cli import CRMBotCompleter, _completion_key_bindings

    expected = ["/inbox", "/updates", "/brief", "/ask", "/search", "/draft", "/help"]

    async def run():
        completer = CRMBotCompleter("http://127.0.0.1:1", lambda: "hypit", remote_fetch=False)
        with create_pipe_input() as terminal:
            session = PromptSession(
                input=terminal, output=DummyOutput(), complete_while_typing=True,
                completer=completer, key_bindings=_completion_key_bindings(completer),
            )
            quick_menu = asyncio.Event()
            inserted = asyncio.Event()

            def check_menu(buffer):
                state = buffer.complete_state
                if state and state.original_document.text == draft and len(state.completions) == len(expected):
                    quick_menu.set()

            def check_draft(buffer):
                if buffer.text == "/inbox":
                    inserted.set()

            buffer = session.default_buffer
            buffer.on_completions_changed += check_menu
            buffer.on_text_changed += check_draft
            task = asyncio.create_task(session.prompt_async())
            try:
                terminal.send_text(draft)
                await asyncio.wait_for(quick_menu.wait(), 2)
                assert [item.text.strip() for item in buffer.complete_state.completions] == expected
                terminal.send_text("\t")
                await asyncio.wait_for(inserted.wait(), 2)
                assert not task.done()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_cli_tab_completes_an_argument_still_loading(monkeypatch):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input.defaults import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from app.cli import CRMBotCompleter, _completion_key_bindings

    async def run():
        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        completed = asyncio.Event()
        completer = CRMBotCompleter("http://127.0.0.1:1", lambda: "hypit")

        async def arguments(prefix, slug):
            if prefix != "/updates d":
                return []
            assert slug == "hypit"
            lookup_started.set()
            await release_lookup.wait()
            return [{"insert": "/updates discord", "desc": "Discord 动态"}]

        monkeypatch.setattr(completer, "_arguments", arguments)
        with create_pipe_input() as terminal:
            session = PromptSession(
                input=terminal,
                output=DummyOutput(),
                complete_while_typing=True,
                completer=completer,
                key_bindings=_completion_key_bindings(completer),
            )

            def check_draft(buffer):
                if buffer.text == "/updates discord":
                    completed.set()

            session.default_buffer.on_text_changed += check_draft
            task = asyncio.create_task(session.prompt_async())
            try:
                terminal.send_text("/updates d\t")
                await asyncio.wait_for(lookup_started.wait(), 2)
                release_lookup.set()
                await asyncio.wait_for(completed.wait(), 2)
                assert not task.done()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_completions_cache_ttl_and_sync_invalidation(tmp_path, monkeypatch):
    from app import agent_daemon

    daemon = _make_agent_daemon(tmp_path)
    clock = Mock(return_value=100.0)
    sources = Mock(return_value=[{"source_type": "github_repo", "identifier": "hypit/initial"}])
    sync = AsyncMock(side_effect=[{"inserted": 0}, {"inserted": 1}])
    monkeypatch.setattr(agent_daemon, "monotonic", clock)
    monkeypatch.setattr(daemon, "_list_monitored_sources", sources)
    monkeypatch.setattr(daemon.engine, "sync_monitored_sources", sync)

    first = daemon.get_completions("/re", "hypit")
    assert set(first) == {"prefix", "project_slug", "commands", "subcommands", "bots", "repos"}
    assert first["repos"] == ["hypit/initial"]
    sources.return_value = [{"source_type": "github_repo", "identifier": "hypit/updated"}]

    clock.return_value = 109.9
    assert daemon.get_completions("/re", "hypit") == first
    assert sources.call_count == 1

    clock.return_value = 110.1
    assert daemon.get_completions("/re", "hypit")["repos"] == ["hypit/updated"]
    assert sources.call_count == 2

    async def sync_twice():
        sources.return_value = [{"source_type": "github_repo", "identifier": "hypit/new"}]
        await daemon.run_sync_cycle_once(project_slug="hypit")
        assert daemon.get_completions("/re", "hypit")["repos"] == ["hypit/updated"]
        await daemon.run_sync_cycle_once(project_slug="hypit")
        assert daemon.get_completions("/re", "hypit")["repos"] == ["hypit/new"]

    asyncio.run(sync_twice())
    assert sources.call_count == 3


def test_websocket_replies_only_after_a_complete_command_is_sent(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    chat_id = "!hypit-command:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    matrix_sender = "@hypit:beeper.local"
    monkeypatch.setenv("MATRIX_BOT_HYPIT_USER_ID", matrix_sender)

    send = AsyncMock(return_value={"ok": True, "message_id": "$reply"})
    edit = AsyncMock()
    delete = AsyncMock()
    fetch_messages = AsyncMock(return_value=[])
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", Mock(return_value=False))
    monkeypatch.setattr(daemon.beeper, "send_message", send)
    monkeypatch.setattr(daemon.beeper, "edit_message", edit)
    monkeypatch.setattr(daemon.beeper, "delete_message", delete)
    monkeypatch.setattr(daemon.beeper, "fetch_chat_messages", fetch_messages)
    rotate = AsyncMock(side_effect=AssertionError("retired command attempted room rotation"))
    monkeypatch.setattr(daemon, "_clear_scoped_history", rotate)

    def owner_message(text, key):
        return {
            "type": "message.upserted",
            "chatID": chat_id,
            "entries": [{"id": f"$user-{key}", "sortKey": key, "isSender": True, "text": f"<p>{text}</p>"}],
        }

    async def run():
        for key, prefix in (("097", "/"), ("098", "／ "), ("099", "\\")):
            await daemon._handle_ws_event(owner_message(prefix, key))
        send.assert_not_awaited()
        assert daemon.db.get_setting(f"agent_watermark_{chat_id}") == "099"

        event = owner_message("／help repos", "100")
        await daemon._handle_ws_event(event)
        send.assert_awaited_once()
        room, reply = send.await_args.args
        assert room == chat_id and "GitHub 仓库" in reply and "/repos" in reply

        await daemon._handle_ws_event(event)
        bot_echo = {**event["entries"][0], "id": "$matrix-echo", "sortKey": "101", "senderID": matrix_sender}
        await daemon._handle_ws_event({**event, "entries": [bot_echo]})
        send.assert_awaited_once()

        send.reset_mock()
        await daemon._handle_ws_event(owner_message(r"\clear", "102"))
        send.assert_awaited_once()
        assert "/help" in send.await_args.args[1]
        rotate.assert_not_awaited()
        edit.assert_not_awaited()
        delete.assert_not_awaited()

    asyncio.run(run())
    fetch_messages.assert_not_awaited()


def test_poll_command_room_does_not_reenter(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    daemon.db.update_project_group_rooms("hypit", demo_chat_id="!hypit-command:beeper.local")
    active_reads = 0
    most_reads = 0

    async def fetch_messages(_chat_id, limit):
        nonlocal active_reads, most_reads
        active_reads += 1
        most_reads = max(most_reads, active_reads)
        await asyncio.sleep(0)
        active_reads -= 1
        return []

    monkeypatch.setattr(daemon.beeper, "fetch_chat_messages", fetch_messages)

    async def run():
        await asyncio.gather(daemon.poll_command_room_once(), daemon.poll_command_room_once())

    asyncio.run(run())
    assert most_reads == 1


def test_beeper_room_executes_only_authenticated_senders(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    chat_id = "!founder-command:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    room = daemon._get_polled_rooms()[0]
    handle = AsyncMock(return_value=True)
    monkeypatch.setattr(daemon, "_handle_room_message_streaming", handle)
    messages = [
        {"id": "$guest", "sortKey": "001", "isSender": False, "text": "<p>/clear</p>"},
        {"id": "$old", "sortKey": "002", "text": "<p>/clear</p>"},
        {"id": "$owner", "sortKey": "003", "isSender": True, "text": "<p>/inbox</p>"},
    ]
    assert asyncio.run(daemon._process_room_messages(room, messages)) == {"handled": 1, "watermark": "003"}
    handle.assert_awaited_once_with("hypit", chat_id, "$owner", "/inbox")


@pytest.mark.parametrize("command", ["/brief", "/briefing"])
def test_briefing_creates_one_reply(tmp_path, monkeypatch, command):
    daemon = _make_agent_daemon(tmp_path)
    chat_id = "!briefing-command:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    edit = AsyncMock()
    send = AsyncMock(return_value={"ok": True, "message_id": "$briefing"})
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", Mock(return_value=False))
    monkeypatch.setattr(daemon.beeper, "edit_message", edit)
    monkeypatch.setattr(daemon.beeper, "send_message", send)
    result = asyncio.run(daemon._handle_room_message_streaming("hypit", chat_id, "$user", command))
    assert result is True
    send.assert_awaited_once()
    room, reply = send.await_args.args
    assert room == chat_id and "跨渠道去重简报" in reply
    edit.assert_not_awaited()


def test_failed_bubble_does_not_reexecute_a_delivered_command(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    chat_id = "!retry-command:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    room = daemon._get_polled_rooms()[0]
    executed = []

    async def stream(message, **_):
        executed.append(message)
        yield {"type": "done", "reply": "Saved"}

    monkeypatch.setattr(daemon, "stream_execute_chat_command", stream)
    monkeypatch.setattr(daemon.beeper, "send_message", AsyncMock(side_effect=httpx.ConnectError("offline")))
    events = [{"id": "$native", "sortKey": "001", "isSender": True, "text": "<p>/draft 1</p>"}]

    async def run():
        assert (await daemon._process_room_messages(room, events))["handled"] == 1
        assert (await daemon._process_room_messages(room, events))["handled"] == 0

    asyncio.run(run())
    assert executed == ["/draft 1"]
    assert daemon.get_status()["last_error"].startswith("reply (hypit):")


def test_composer_lists_verified_rooms(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    chat_id = "!hypit-composer:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    chat = {"id": chat_id, "network": "Beeper", "title": "hypit", "draft": {"text": "<p>/</p>"}}
    monkeypatch.setattr(daemon.beeper, "get_chat", AsyncMock(return_value=chat))
    sent = AsyncMock()
    monkeypatch.setattr(daemon, "_send_room_message", sent)

    async def run():
        assert await daemon.list_composer_rooms() == [{"chat_id": chat_id, "project_slug": "hypit", "title": "hypit"}]
        assert not daemon.set_composer_presence("!unrecognized-room", True)
        assert daemon.set_composer_presence(chat_id, True)
        sent.assert_not_awaited()

    asyncio.run(run())


def test_slash_typo_autocorrect_only_with_arguments(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    calls = []

    async def stream(question, **kwargs):
        calls.append((question, kwargs))
        yield {"type": "done", "reply": "The briefing has two priorities."}

    monkeypatch.setattr(daemon.command_room, "stream_handle_command", stream)

    async def run():
        query = "What needs attention?"
        reply = await daemon.execute_chat_command(f"/breifing {query}", project_slug="hypit")
        assert reply.endswith("The briefing has two priorities.")
        assert calls[0][0] == query
        assert "briefing" in calls[0][1]["step_label"].lower()
        assert "Did you mean: `/matrix`?" in await daemon.execute_chat_command("/matrx", project_slug="hypit")
        assert len(calls) == 1

    asyncio.run(run())


def test_inbox_accepts_a_scoped_natural_language_question(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    daemon.db.upsert_monitored_source("vincentwei1021", "github_repo", "vincent/test", "Test repo")
    calls = []

    async def stream(question, **kwargs):
        calls.append((question, kwargs))
        yield {"type": "done", "reply": "Review the most recent pull request."}

    monkeypatch.setattr(daemon.command_room, "stream_handle_command", stream)
    question = "What changed on the monitored platforms?"
    reply = asyncio.run(daemon.execute_chat_command(f"/inbox {question}", project_slug="vincentwei1021"))
    assert "Review the most recent pull request." in reply
    assert calls[0][0] == question
    assert calls[0][1]["project_slug"] == "vincentwei1021"
    assert "收件箱" in calls[0][1]["extra_context"]


def test_clear_history_rotates_only_the_active_conversation_without_tombstones(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    slug = "hypit"
    old_command, old_feed = "!command-old:beeper.local", "!feed-old:beeper.local"
    new_command = "!command-new:beeper.local"
    title_and_topic = ("Custom hypit bot", "Custom command topic")
    daemon.db.update_project_group_rooms(slug, demo_chat_id=old_command, github_feed_chat_id=old_feed)
    with daemon.db.connect() as conn:
        conn.executemany(
            "INSERT INTO beeper_feed_deliveries (chat_id, feed_type, item_key, delivered_at) VALUES (?, 'github_feed', 'example', '2025-01-01')",
            [(old_command,), (old_feed,)],
        )

    def get_chat(chat_id):
        assert chat_id == old_command
        title, topic = title_and_topic
        return {"id": chat_id, "network": "Beeper", "accountID": "matrix", "title": title, "description": topic}

    async def recreate(*, old_chat_id, title, topic, tag, avatar_path, retire_old, **_kwargs):
        assert old_chat_id == old_command
        assert (title, topic) == title_and_topic
        assert tag == "u.hypit"
        assert Path(avatar_path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert retire_old is False
        return {"ok": True, "chat_id": new_command, "old_chat_id": old_chat_id, "rotated": True}

    def assert_committed_rooms():
        group = daemon.db.get_project_group(slug)
        assert (group["demo_chat_id"], group["github_feed_chat_id"]) == (new_command, old_feed)

    async def archive(chat_id, archived=True):
        assert_committed_rooms()
        assert archived is True and chat_id == old_command
        return {"ok": True}

    async def refresh():
        assert_committed_rooms()

    archive_chat = AsyncMock(side_effect=archive)
    leave_room = AsyncMock(return_value={"ok": True})
    delete_message = AsyncMock(side_effect=AssertionError("Room rotation must leave all messages intact"))
    clear_room_messages = AsyncMock(side_effect=AssertionError("Room rotation must leave all messages intact"))
    refresh_ws = AsyncMock(side_effect=refresh)
    matrix_user = "@hypit:beeper.local"
    invite = AsyncMock(return_value={"ok": True})
    join = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(daemon.beeper, "get_chat", AsyncMock(side_effect=get_chat))
    monkeypatch.setattr(daemon.beeper, "recreate_clean_room", recreate)
    monkeypatch.setattr(daemon.beeper, "archive_chat", archive_chat)
    monkeypatch.setattr(daemon.beeper, "leave_room", leave_room)
    monkeypatch.setattr(daemon.beeper, "delete_message", delete_message)
    monkeypatch.setattr(daemon.beeper, "clear_room_messages", clear_room_messages)
    monkeypatch.setattr(daemon.beeper, "invite_matrix_user", invite)
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", Mock(return_value=True))
    monkeypatch.setattr(daemon.matrix_bot, "get_credentials", Mock(return_value={"user_id": matrix_user}))
    monkeypatch.setattr(daemon.matrix_bot, "join_room", join)
    monkeypatch.setattr(daemon, "_refresh_ws_subscriptions", refresh_ws)
    send = AsyncMock(return_value={"ok": True, "message_id": "$cleared"})
    seed = AsyncMock()
    monkeypatch.setattr(daemon.matrix_bot, "send_message", send)
    monkeypatch.setattr(daemon, "_seed_room_watermark", seed)

    result = asyncio.run(daemon.clear_project_and_rooms(slug))
    assert result["ok"] is True
    assert result["welcome_posted"] is True
    send.assert_awaited_once()
    sent_slug, sent_room, confirmation = send.await_args.args
    assert (sent_slug, sent_room) == (slug, new_command)
    assert confirmation.endswith("已清空项目历史。")
    seed.assert_awaited_once_with(new_command, force=True)
    assert_committed_rooms()
    assert daemon.db.get_setting("beeper_demo_chat_id") == new_command
    assert daemon.db.get_setting("beeper_github_feed_chat_id") == old_feed
    assert daemon.db.get_setting(f"beeper_demo_chat_id_{slug}") == new_command
    assert daemon.db.get_setting(f"beeper_github_feed_chat_id_{slug}") == old_feed
    with daemon.db.connect() as conn:
        assert [row["chat_id"] for row in conn.execute("SELECT chat_id FROM beeper_feed_deliveries")] == [old_feed]
    assert set(result["beeper_rooms_cleared"]) == {"command_room"}
    room = result["beeper_rooms_cleared"]["command_room"]
    assert (room["chat_id"], room["archived_old"], room["left_old"]) == (new_command, True, True)
    archive_chat.assert_awaited_once_with(old_command, archived=True)
    leave_room.assert_awaited_once_with(old_command)
    invite.assert_awaited_once_with(new_command, matrix_user)
    join.assert_awaited_once_with(slug, new_command)
    refresh_ws.assert_awaited_once()
    delete_message.assert_not_awaited()
    clear_room_messages.assert_not_awaited()


def test_clear_history_keeps_original_rooms_when_replacement_fails(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    command_id, feed_id = "!command-old:beeper.local", "!feed-old:beeper.local"
    staged_id = "!command-staged:beeper.local"
    daemon.db.update_project_group_rooms("hypit", demo_chat_id=command_id, github_feed_chat_id=feed_id)
    get_chat = AsyncMock(side_effect=lambda room_id: {"id": room_id, "network": "Beeper", "title": "Hypit"})
    recreate = AsyncMock(return_value={"ok": False, "chat_id": staged_id, "message": "avatar failed"})
    archive = AsyncMock(return_value={"ok": True})
    leave = AsyncMock(return_value={"ok": True})
    refresh = AsyncMock()
    monkeypatch.setattr(daemon.beeper, "get_chat", get_chat)
    monkeypatch.setattr(daemon.beeper, "recreate_clean_room", recreate)
    monkeypatch.setattr(daemon.beeper, "archive_chat", archive)
    monkeypatch.setattr(daemon.beeper, "leave_room", leave)
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", Mock(return_value=False))
    monkeypatch.setattr(daemon, "_refresh_ws_subscriptions", refresh)

    result = asyncio.run(daemon.clear_project_and_rooms("hypit", post_welcome=False))
    assert result["ok"] is False and "avatar failed" in result["message"]
    group = daemon.db.get_project_group("hypit")
    assert (group["demo_chat_id"], group["github_feed_chat_id"]) == (command_id, feed_id)
    archive.assert_awaited_once_with(staged_id, archived=True)
    leave.assert_awaited_once_with(staged_id)
    refresh.assert_not_awaited()


def test_bot_avatar_generation_and_icon_sync():
    import asyncio
    from app.agent_daemon import BeeperAgentDaemon
    from app.avatar_gen import generate_bot_avatar
    from app.command_room import CommandRoom
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.matrix_bot import MatrixBotConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.engine import SignalEngine
    from app.llm import DeepSeekClient
    from app.memory import MemoryService

    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        png_main = generate_bot_avatar("hypit", "⚡", tmp_dir, variant="main")
        png_gh = generate_bot_avatar("hypit", "⚡", tmp_dir, variant="github")
        assert png_main.exists() and png_main.stat().st_size > 1000
        assert png_gh.exists() and png_gh.stat().st_size > 1000

        test_db = Database(tmp_dir / "test.db")
        test_db.update_project_group_rooms(
            "hypit",
            demo_chat_id="!hypit-demo:beeper.local",
            github_feed_chat_id="!hypit-gh:beeper.local",
        )

        applied_avatars: list[tuple[str, str]] = []
        updated_titles: list[tuple[str, str]] = []

        class StubBeeper(BeeperConnector):
            async def set_room_avatar(self, chat_id: str, image_path: str):
                applied_avatars.append((chat_id, image_path))
                return {"ok": True, "chat_id": chat_id, "path": image_path}

            async def update_room_title(self, chat_id: str, title: str):
                updated_titles.append((chat_id, title))
                return {"ok": True}

        llm = DeepSeekClient(test_db)
        memory = MemoryService(test_db)
        beeper = StubBeeper(test_db)
        matrix_bot = MatrixBotConnector(test_db)
        engine = SignalEngine(test_db, llm, memory, beeper, GitHubConnector(test_db), RedditConnector(test_db))
        daemon = BeeperAgentDaemon(test_db, beeper, engine, CommandRoom(test_db, llm, memory, engine), matrix_bot=matrix_bot)

        async def _run():
            res = await daemon.sync_bot_avatar("hypit", update_titles=True)
            assert res["ok"] is True
            assert Path(res["main_avatar"]).exists()
            assert Path(res["github_avatar"]).exists()
            assert len(applied_avatars) == 1
            assert ("!hypit-demo:beeper.local", "⚡ hypit") in updated_titles

            reply = await daemon.execute_chat_command("/icon 🚀", project_slug="hypit")
            assert "🚀" in reply
            assert test_db.get_project_group("hypit")["icon"] == "🚀"
            assert ("!hypit-demo:beeper.local", "🚀 hypit") in updated_titles
            assert {room_id for room_id, _ in applied_avatars + updated_titles} == {"!hypit-demo:beeper.local"}

        asyncio.run(_run())







