from __future__ import annotations

import tempfile
from pathlib import Path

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


def test_sanitizer_redacts_secrets_and_pii():
    raw = "Contact alice@example.com or 415-555-0199 with sk-1234567890abcdef123456 and /Users/laurence/secret"
    cleaned = sanitize_for_llm(raw)
    assert "alice@example.com" not in cleaned
    assert "415-555-0199" not in cleaned
    assert "sk-1234567890abcdef123456" not in cleaned
    assert "/Users/laurence/" not in cleaned
    assert "[REDACTED_API_KEY]" in cleaned
    assert "[REDACTED_EMAIL]" in cleaned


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
    assert "SVML" in clarify["draft"]["content"] or "log" in clarify["draft"]["content"].lower()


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


def test_backslash_commands_and_help_routing():
    client = _make_client()

    # Bare backslash triggers help with backslash prefix
    bare = client.post("/api/agent/command", json={"message": "\\", "project_slug": "vincentwei1021"}).json()
    assert bare["ok"] is True
    assert "\\status" in bare["reply"] and "\\help" in bare["reply"]

    # \help and \help <cmd>
    h_all = client.post("/api/agent/command", json={"message": "\\help", "project_slug": "vincentwei1021"}).json()
    assert "\\repos" in h_all["reply"] and "\\notify" in h_all["reply"]

    h_repos = client.post("/api/agent/command", json={"message": "\\help repos", "project_slug": "vincentwei1021"}).json()
    assert "\\repos" in h_repos["reply"] and "GitHub" in h_repos["reply"]

    # Backslash executes real commands
    st = client.post("/api/agent/command", json={"message": "\\notify status", "project_slug": "vincentwei1021"}).json()
    assert "OFF" in st["reply"]

    # Unknown backslash command shows help instead of failing
    unk = client.post("/api/agent/command", json={"message": "\\unknowncmd", "project_slug": "vincentwei1021"}).json()
    assert "Unknown command `\\unknowncmd`" in unk["reply"] and "\\help" in unk["reply"]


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


def test_matrix_bot_connector_html_and_mocked_transport():
    import asyncio
    import httpx
    from app.connectors.matrix_bot import MatrixBotConnector

    html_out = MatrixBotConnector.__module__
    assert html_out.endswith("matrix_bot")
    from app.connectors.matrix_bot import markdown_to_matrix_html

    rendered = markdown_to_matrix_html("**Title** `code`\n> quote line\n- item 1")
    assert "<strong>Title</strong>" in rendered
    assert "<code>code</code>" in rendered
    assert "<blockquote>quote line</blockquote>" in rendered
    assert "<li>item 1</li>" in rendered

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.update_project_group(
        "hypit",
        matrix_homeserver="https://matrix.test",
        matrix_user_id="@hypit:matrix.test",
        matrix_access_token="syt_mock",
    )
    conn = MatrixBotConnector(test_db)
    assert conn.is_configured("hypit") is True

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if "/send/m.room.message/" in str(request.url):
            return httpx.Response(200, json={"event_id": "$evt123"})
        if "/redact/" in str(request.url):
            return httpx.Response(200, json={"event_id": "$redacted"})
        return httpx.Response(200, json={"user_id": "@hypit:matrix.test"})

    orig_async_client = httpx.AsyncClient

    def patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_async_client(*args, **kwargs)

    import app.connectors.matrix_bot as mb_mod
    prev_cls = mb_mod.httpx.AsyncClient
    mb_mod.httpx.AsyncClient = patched_client
    try:
        async def _run():
            s = await conn.send_message("hypit", "!room:test", "Hello **world**")
            assert s["ok"] is True and s["event_id"] == "$evt123"
            e = await conn.edit_message("hypit", "!room:test", "$evt123", "Edited text")
            assert e["ok"] is True
            r = await conn.redact_message("hypit", "!room:test", "$evt123")
            assert r["ok"] is True
        asyncio.run(_run())
    finally:
        mb_mod.httpx.AsyncClient = prev_cls
    assert any("/send/m.room.message/" in u for _, u in calls)
    assert any("/redact/" in u for _, u in calls)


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


def test_completions_endpoint_live_palette_and_cli_completer():
    import asyncio
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document
    from app.agent_daemon import BeeperAgentDaemon
    from app.cli import CRMBotCompleter
    from app.command_room import CommandRoom
    from app.connectors.beeper import BeeperConnector
    from app.connectors.github_conn import GitHubConnector
    from app.connectors.matrix_bot import MatrixBotConnector
    from app.connectors.reddit_conn import RedditConnector
    from app.engine import SignalEngine
    from app.llm import DeepSeekClient
    from app.memory import MemoryService

    client = _make_client()
    resp = client.get("/api/agent/completions", params={"prefix": "/re", "project_slug": "hypit"}).json()
    assert resp["ok"] is True
    inserts = [it["insert"] for it in resp["items"]]
    assert "/repos" in inserts and "/resolve" in inserts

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

    # Live ephemeral Beeper palette lifecycle: draft '/re' -> posted -> cleared -> deleted
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Database(Path(tmp.name))
    test_db.update_project_group_rooms("hypit", demo_chat_id="!hypit-room:beeper.local")

    draft_state = {"text": "<p>/re</p>"}
    sent_msgs: list[str] = []
    deleted_ids: list[str] = []

    class StubBeeper(BeeperConnector):
        async def get_chat(self, chat_id: str):
            return {"id": chat_id, "draft": {"text": draft_state["text"]}}

        async def send_message(self, chat_id: str, markdown_text: str):
            sent_msgs.append(markdown_text)
            return {"ok": True, "message_id": "msg-pal-1"}

        async def resolve_message_id(self, chat_id: str, pending_id: str, **_kwargs):
            return pending_id

        async def delete_message(self, chat_id: str, message_id: str):
            deleted_ids.append(message_id)
            return {"ok": True}

    llm = DeepSeekClient(test_db)
    memory = MemoryService(test_db)
    beeper = StubBeeper(test_db)
    matrix_bot = MatrixBotConnector(test_db)
    engine = SignalEngine(test_db, llm, memory, beeper, GitHubConnector(test_db), RedditConnector(test_db))
    daemon = BeeperAgentDaemon(test_db, beeper, engine, CommandRoom(test_db, llm, memory, engine), matrix_bot=matrix_bot)

    async def _run_palette():
        r1 = await daemon.sync_live_command_palettes_once()
        assert r1["updated"] == 1
        assert len(sent_msgs) == 1 and "/repos" in sent_msgs[0]
        draft_state["text"] = ""
        r2 = await daemon.sync_live_command_palettes_once()
        assert r2["cleared"] == 1
        assert deleted_ids == ["msg-pal-1"]

    asyncio.run(_run_palette())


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
            assert len(applied_avatars) == 2
            assert ("!hypit-demo:beeper.local", "⚡ hypit") in updated_titles

            reply = await daemon.execute_chat_command("/icon 🚀", project_slug="hypit")
            assert "🚀" in reply
            assert test_db.get_project_group("hypit")["icon"] == "🚀"
            assert ("!hypit-demo:beeper.local", "🚀 hypit") in updated_titles

        asyncio.run(_run())







