from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.agent_daemon import SLASH_COMMANDS
from app.main import create_app
from test_api import _make_agent_daemon
from test_beeper_experience import _add_signal, _add_topic
from test_project_gateway import bearer, bind_channel, make_app, open_owner


PROJECT = "orchid"
OTHER_PROJECT = "birch"
ROOM = "!orchid:beeper.local"
HIDDEN = {"adopt", "briefing", "projects", "newbot", "clear-history"}
QUICK = ("inbox", "updates", "brief", "ask", "search", "draft", "help")


@pytest.fixture
def commands(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    daemon.db.set_setting("beeper_access_token", "")
    daemon.db.create_project_group(slug=PROJECT, name="Orchid", activate=False)
    daemon.db.create_project_group(slug=OTHER_PROJECT, name="Birch", activate=False)
    daemon.db.update_project_group_rooms(PROJECT, demo_chat_id=ROOM)
    daemon.db.upsert_monitored_source(PROJECT, "github_repo", "orchid/desktop", "Orchid Desktop")
    with daemon.db.connect() as conn:
        topic = _add_topic(conn, PROJECT, "Color contrast in the composer")
        other_topic = _add_topic(conn, OTHER_PROJECT, "Other project private issue")
        signal = _add_signal(conn, PROJECT, topic, "github_issue", "orchid-issue", url="https://example.test/orchid/issue")
        discord = _add_signal(conn, PROJECT, topic, "discord", "orchid-community")
        _add_signal(conn, PROJECT, topic, "github_pr", "orchid-pull")
        _add_signal(conn, OTHER_PROJECT, other_topic, "github_issue", "private-issue")
        conn.executemany(
            "UPDATE raw_messages SET title = ? WHERE id = ?",
            [("Orchid issue: Color contrast is broken", signal), ("Orchid community: Color contrast fails", discord)],
        )
        conn.execute("UPDATE raw_messages SET title = 'Birch private issue' WHERE project_slug = ?", (OTHER_PROJECT,))
        link = conn.execute(
            "INSERT INTO project_links (project_slug, url, label, platform, created_at) VALUES (?, ?, 'Roadmap', 'web', ?)",
            (PROJECT, "https://example.test/roadmap", "2026-06-12T10:30:00Z"),
        ).lastrowid

    async def model(question, **kwargs):
        yield {"type": "step", "text": "Fixture model started"}
        yield {"type": "content_delta", "text": "Fixture model answer"}
        yield {"type": "done", "reply": "Fixture model answer"}

    model_call = Mock(side_effect=model)
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", model_call)
    daemon._ws_connected = True
    sync = AsyncMock(return_value={"sync": {"inserted": 0}})
    clear = AsyncMock(return_value={"ok": True, "rotation_committed": True})
    setup = AsyncMock(return_value={"ok": True, "group": {"slug": PROJECT}})
    draft = AsyncMock(return_value={"draft": {"channel": "github", "content": "Fixture reply draft"}})
    monkeypatch.setattr(daemon, "run_sync_cycle_once", sync)
    monkeypatch.setattr(daemon, "clear_project_and_rooms", clear)
    monkeypatch.setattr(daemon, "setup_project_rooms", setup)
    monkeypatch.setattr(daemon, "sync_bot_avatar", AsyncMock())
    monkeypatch.setattr(daemon.engine, "act_and_draft", draft)
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", lambda _: False)
    for method in ("send_message", "focus_chat", "discover_chats", "get_status"):
        monkeypatch.setattr(daemon.beeper, method, AsyncMock(side_effect=AssertionError(f"Unexpected Beeper {method}")))
    return SimpleNamespace(
        daemon=daemon, model=model_call, topic=topic, signal=signal, discord=discord,
        other_topic=other_topic, link=link, sync=sync, clear=clear, setup=setup, draft=draft,
    )


def test_catalog_quick_menu_full_help_and_hidden_aliases(commands):
    client = TestClient(create_app(commands.daemon.db))
    params = {"project_slug": PROJECT, "prefix": "/"}
    for prefix in ("/", "/ ", "／", "  ／ "):
        menu = client.get("/api/agent/completions", params={**params, "prefix": prefix}).raise_for_status().json()
        assert [item["insert"] for item in menu["items"]] == [f"/{name}" for name in QUICK]
    catalog = client.get("/api/agent/completions", params={**params, "catalog": "true"}).raise_for_status().json()
    names = [item["insert"][1:] for item in catalog["items"]]
    assert len(names) == len(set(names))
    assert set(names) == set(SLASH_COMMANDS) - HIDDEN
    assert "updates" in names and not HIDDEN.intersection(names)
    assert all(
        item["insert"].startswith("/") and item["display"] and item["desc"]
        for item in catalog["items"]
    )
    items = dict(zip(names, catalog["items"]))
    assert {name: items[name]["latency"] for name in ("updates", "brief", "ask", "draft", "clear", "sync")} == {
        "updates": "local", "brief": "local", "ask": "model", "draft": "model", "clear": "local", "sync": "sync",
    }
    assert items["updates"]["submenu"] is True
    response = client.post("/api/agent/command", json={"message": "/help all", "project_slug": PROJECT})
    rendered = response.raise_for_status().json()["reply"]
    documented = set(re.findall(r"`/([a-z-]+)(?=[ `])", rendered))
    assert set(names) <= documented
    assert not HIDDEN.intersection(documented)


def test_argument_suggestions_only_offer_valid_scoped_next_values(commands):
    client = TestClient(create_app(commands.daemon.db))

    def items(prefix):
        response = client.get("/api/agent/completions", params={"project_slug": PROJECT, "prefix": prefix})
        return response.raise_for_status().json()["items"]

    assert [item["insert"] for item in items("/updates d")] == ["/updates discord"]
    assert [item["insert"] for item in items("/br")] == ["/brief"]
    assert [item["insert"] for item in items("／updates d")] == ["/updates discord"]
    assert [item["insert"] for item in items("/project open bi")] == ["/project open birch"]
    assert [item["insert"] for item in items("/draft ")] == [f"/draft {commands.topic}"]
    signals = {item["insert"] for item in items("/open signal ")}
    assert {f"/open signal {commands.signal}", f"/open signal {commands.discord}"} <= signals
    assert len(signals) == 3
    assert items("/ask ") == []
    assert items("/updates never-a-platform") == []


def test_fullwidth_slash_submission_preserves_fullwidth_text_in_arguments(commands, monkeypatch):
    monkeypatch.setattr(
        type(commands.daemon.command_room), "stream_handle_command",
        lambda _room, message, **kwargs: commands.model(message, **kwargs),
    )
    client = TestClient(create_app(commands.daemon.db))
    params = {"project_slug": PROJECT}
    reply = client.post("/api/agent/command", json={**params, "message": "／updates discord"}).raise_for_status().json()
    assert "Orchid community" in reply["reply"]
    commands.model.assert_not_called()

    response = client.post("/api/agent/command/stream", json={**params, "message": "／ask Keep a／b"}).raise_for_status()
    assert "Fixture model answer" in response.text
    assert commands.model.call_args.args == ("Keep a／b",)


def test_brief_is_local_and_can_answer_a_scoped_follow_up(commands):
    async def run():
        local = await commands.daemon.execute_chat_command("/brief", project_slug=PROJECT)
        assert "Orchid" in local and "Color contrast" in local and "Birch" not in local
        for alias in ("/briefing", "/breif"):
            assert await commands.daemon.execute_chat_command(alias, project_slug=PROJECT) == local
        commands.model.assert_not_called()
        reply = await commands.daemon.execute_chat_command("/brief What should I prioritize?", project_slug=PROJECT)
        assert "Fixture model answer" in reply

    asyncio.run(run())
    commands.model.assert_called_once()
    assert commands.model.call_args.args == ("What should I prioritize?",)
    assert commands.model.call_args.kwargs["project_slug"] == PROJECT
    assert "Color contrast" in commands.model.call_args.kwargs["extra_context"]


def test_each_registered_command_dispatches(commands):
    topic, signal, link = commands.topic, commands.signal, commands.link
    cases = {
        "inbox": ("", "Color contrast"),
        "updates": ("", "Orchid issue"),
        "ask": (" What changed?", "Fixture model answer"),
        "open": (f" signal {signal}", "https://example.test/orchid/issue"),
        "search": (" Orchid issue", "Orchid issue"),
        "status": ("", "WebSocket"),
        "brief": ("", "简报"),
        "briefing": ("", "简报"),
        "repos": ("", "orchid/desktop"),
        "prs": (" 2", "Open PR"),
        "issues": (" 2", "Orchid issue"),
        "topics": (" active", "Color contrast"),
        "topic": (f" {topic}", "Color contrast"),
        "sync": ("", "source"),
        "notify": (" on", "ON"),
        "sources": ("", "orchid/desktop"),
        "watch": (" github orchid/docs", "orchid/docs"),
        "unwatch": (" orchid/docs", "orchid/docs"),
        "draft": (f" {topic} Keep this polite", "Fixture reply draft"),
        "snooze": (f" {topic} Wait for the next release", "休眠"),
        "resolve": (f" {topic}", "adopted"),
        "adopt": (f" {topic}", "adopted"),
        "rule": (" ignore unrelated advertising", "Procedural Memory"),
        "rules": ("", "Procedural Memory"),
        "clear": ("", "已清空"),
        "clear-history": ("", "已清空"),
        "bots": ("", "Orchid"),
        "project": ("", "Orchid"),
        "projects": ("", "Orchid"),
        "link": (" https://example.test/release Release notes", "https://example.test/release"),
        "links": ("", "Roadmap"),
        "unlink": (f" {link}", "移除"),
        "group": (" birch", "Birch"),
        "newbot": (" scratch", "scratch"),
        "matrix": (" status", "Matrix"),
        "icon": (" 🪴", "🪴"),
        "persona": (" concise", "concise"),
        "help": ("", "/inbox"),
    }
    assert set(cases) == set(SLASH_COMMANDS) | HIDDEN

    async def run():
        for name, (args, expected) in cases.items():
            events = [event async for event in commands.daemon.stream_execute_chat_command(f"/{name}{args}", project_slug=PROJECT)]
            assert events[-1]["type"] == "done", name
            assert expected in events[-1]["reply"], (name, events[-1]["reply"])

    asyncio.run(run())
    assert commands.model.call_args.args == ("What changed?",)
    commands.model.assert_called_once()
    commands.sync.assert_awaited_once_with(project_slug=PROJECT)
    commands.clear.assert_awaited_once_with(PROJECT, clear_beeper=True, post_welcome=True)
    commands.setup.assert_awaited_once_with("scratch")
    commands.draft.assert_awaited_once_with(
        topic_id=topic, action_type="reply", channel="auto", reason="Keep this polite", push_to_beeper=True, project_slug=PROJECT,
    )
    with commands.daemon.db.connect() as conn:
        assert conn.execute("SELECT status FROM topics WHERE id = ?", (topic,)).fetchone()[0] == "adopted"
        assert conn.execute("SELECT status FROM topics WHERE id = ?", (commands.other_topic,)).fetchone()[0] == "active"
        assert conn.execute("SELECT COUNT(*) FROM monitored_sources WHERE identifier = 'orchid/docs'").fetchone()[0] == 0


def test_updates_filters_project_platform_and_exposes_stable_source_ids(commands):
    async def run():
        all_updates = await commands.daemon.execute_chat_command("/updates", project_slug=PROJECT)
        github = await commands.daemon.execute_chat_command("/updates github", project_slug=PROJECT)
        discord = await commands.daemon.execute_chat_command("/updates discord", project_slug=PROJECT)
        assert "Orchid issue" in all_updates and "Orchid community" in all_updates
        assert "Orchid issue" in github and "Orchid community" not in github
        assert "Orchid community" in discord and "Orchid issue" not in discord
        assert "Birch private issue" not in all_updates + github + discord
        assert f"#{commands.signal}" in github and f"#{commands.discord}" in discord
        assert "/open signal" in github

    asyncio.run(run())
    commands.model.assert_not_called()
    commands.sync.assert_not_awaited()


def test_deterministic_commands_link_each_scoped_pr_and_community_message(commands):
    pr = "https://github.com/orchid/desktop/pull/41"
    community = "https://discord.com/channels/1560870127292121099/1561309440748163122/1561309440748163123"
    private = "https://github.com/birch/desktop/pull/42"
    unsafe = "https://name:secret@example.test/export"
    with commands.daemon.db.connect() as conn:
        topic = _add_topic(conn, PROJECT, "Export workflow")
        records = [
            (PROJECT, topic, "github_pr", "orchid-export", pr, "Export PR"),
            (PROJECT, topic, "discord", "orchid-export-chat", community, "Export group feedback: export fails"),
            (PROJECT, topic, "github_issue", "orchid-export-unsafe", unsafe, "Export note"),
            (OTHER_PROJECT, commands.other_topic, "github_pr", "birch-export", private, "Export private PR"),
        ]
        for slug, topic_id, source, external_id, url, title in records:
            signal = _add_signal(conn, slug, topic_id, source, external_id, url=url)
            conn.execute(
                "UPDATE raw_messages SET title = ?, created_at = '2026-12-09T12:00:00Z' WHERE id = ?",
                (title, signal),
            )

    async def read(command):
        return await commands.daemon.execute_chat_command(command, project_slug=PROJECT)

    for command in ("/search Export", f"/topic {topic}"):
        reply = asyncio.run(read(command))
        pr_line = next(line for line in reply.splitlines() if "Export PR" in line)
        community_line = next(line for line in reply.splitlines() if "Export group feedback" in line)
        assert f"[查看原文]({pr})" in pr_line
        assert f"[查看原文]({community})" in community_line
        assert private not in reply and unsafe not in reply
    updates = asyncio.run(read("/updates"))
    assert f"[查看原文]({community})" in updates and pr not in updates and unsafe not in updates
    for command in ("/prs", "/open github"):
        reply = asyncio.run(read(command))
        assert f"[查看 PR]({pr})" in reply and private not in reply and unsafe not in reply
    for command in ("/topics", "/inbox"):
        reply = asyncio.run(read(command))
        topic_line = next(line for line in reply.splitlines() if "Export workflow" in line)
        assert f"[查看 PR]({pr})" in topic_line
        assert f"[Discord 原文]({community})" in topic_line
        assert private not in reply and unsafe not in reply
    commands.model.assert_not_called()


def test_deterministic_commands_link_captured_beeper_messages_without_a_public_url(commands):
    chat = "!release-room:beeper.local"
    with commands.daemon.db.connect() as conn:
        topic = _add_topic(conn, PROJECT, "Installer discussion")
        signal = _add_signal(conn, PROJECT, topic, "discord", f"beeper_{chat}_1561309440748163123", chat_id=chat)
        conn.execute("UPDATE raw_messages SET title = 'Installer discussion in Beeper: install fails' WHERE id = ?", (signal,))

    async def read():
        expected = f"[查看原文](http://127.0.0.1:8765/open/source/{PROJECT}/{signal})"
        for command in ("/updates discord", "/search Installer", f"/topic {topic}"):
            reply = await commands.daemon.execute_chat_command(command, project_slug=PROJECT)
            assert expected in next(line for line in reply.splitlines() if "Installer discussion in Beeper" in line)

    asyncio.run(read())
    commands.model.assert_not_called()


def test_community_evidence_survives_a_github_burst(commands):
    daemon = commands.daemon
    issue_url = "https://github.com/orchid/desktop/issues/59"
    x_url = "https://x.com/orchid_user/status/1"
    discord_url = "https://discord.com/channels/1560870127292121099/1561309440748163122/1561309440748163123"
    daemon.db.upsert_monitored_source(PROJECT, "reddit_subreddit", "r/orchid", "Orchid on Reddit")
    with daemon.db.connect() as conn:
        for index in range(60):
            item = _add_signal(conn, PROJECT, commands.topic, "github_issue", f"burst-{index}")
            conn.execute(
                "UPDATE raw_messages SET title = ?, created_at = '2026-12-09T12:00:00Z' WHERE id = ?",
                (f"New GitHub issue {index}", item),
            )
        conn.execute(
            "UPDATE raw_messages SET url = ? WHERE project_slug = ? AND external_id = 'burst-59'", (issue_url, PROJECT),
        )
        conn.execute("UPDATE raw_messages SET url = ? WHERE id = ?", (discord_url, commands.discord))
        x_post = _add_signal(conn, PROJECT, commands.topic, "x_post", "x-1", url=x_url)
        telegram = _add_signal(conn, PROJECT, None, "telegram_message", "tg-1")
        conn.execute("UPDATE raw_messages SET title = 'Orchid X report: editor crashes' WHERE id = ?", (x_post,))
        conn.execute(
            """UPDATE raw_messages SET title = 'Orchid Telegram question', sanitized_content = 'Where is the release note?',
                   triage_pool = 'support_faq' WHERE id = ?""",
            (telegram,),
        )

    updates = asyncio.run(daemon.execute_chat_command("/updates", project_slug=PROJECT))
    assert "New GitHub issue 59" in updates and "Orchid community" in updates and "Orchid X report" in updates
    assert "2026-06-12" in updates and "暂无已收录的用户报告" in updates and "Reddit" in updates
    assert "Orchid Telegram question" not in updates
    assert "Birch private issue" not in updates

    context = daemon.command_room.build_project_context(PROJECT)
    assert "Discord 1, GitHub 62, Reddit 0, Telegram 1, X 1" in context
    assert "Orchid community" in context and "Orchid X report" in context
    assert "Orchid Telegram question" not in context
    assert f"/open signal {x_post}" in context and "Birch private issue" not in context

    inbox = asyncio.run(daemon.execute_chat_command("/inbox", project_slug=PROJECT))
    assert "已收录 Discord 1 条 · GitHub 62 条 · Telegram 1 条 · X 1 条" in inbox
    assert "暂无消息 · Reddit" in inbox
    briefing = asyncio.run(daemon.execute_chat_command("/brief", project_slug=PROJECT))
    assert "已收录产品问题与反馈 · Discord 1 条 · GitHub 61 条 · X 1 条" in briefing
    for section, title, original_url in (
        ("GitHub", "New GitHub issue 59", issue_url),
        ("Discord", "Orchid community", discord_url),
        ("X", "Orchid X report", x_url),
    ):
        assert f"**{section} 反馈**" in briefing
        assert any(title in line and f"]({original_url})" in line for line in briefing.splitlines())
    assert "Orchid Telegram question" not in briefing
    assert "`/updates github`" in briefing and "`/updates x`" in briefing
    assert "`/search <关键词>`" in briefing and "`/brief 哪些用户报告的问题应优先跟进？`" in briefing
    assert "Reddit 0" not in briefing and "Birch private issue" not in briefing and "New GitHub issue 0" not in briefing

    client = TestClient(create_app(daemon.db))
    response = client.get(f"/api/projects/{PROJECT}?include_activity=true").raise_for_status().json()
    assert {row["platform"] for row in response["activity"][:5]} == {"github", "discord", "x"}


def test_invalid_commands_and_write_typos_stay_local(commands, monkeypatch):
    update_project = Mock(wraps=commands.daemon.db.update_project_group)
    update_notifications = Mock(wraps=commands.daemon.engine.set_project_notifications_enabled)
    monkeypatch.setattr(commands.daemon.db, "update_project_group", update_project)
    monkeypatch.setattr(commands.daemon.engine, "set_project_notifications_enabled", update_notifications)

    async def run():
        invalid = (
            "/draft invalid", "/resolve ²", "/issues ²", "/snooze " + "9" * 40, "/updates unknowable", "/sync retry",
            "/matrix unbind extra", "/notfy off", "/cleer history", "/this-command-cannot-possibly-exist",
        )
        for text in invalid:
            reply = await commands.daemon.execute_chat_command(text, project_slug=PROJECT)
            assert reply, text
        typo = await commands.daemon.execute_chat_command("/matrx", project_slug=PROJECT)
        assert "Did you mean" in typo and "/matrix" in typo

    asyncio.run(run())
    commands.model.assert_not_called()
    commands.draft.assert_not_awaited()
    commands.clear.assert_not_awaited()
    commands.sync.assert_not_awaited()
    update_project.assert_not_called()
    update_notifications.assert_not_called()


def test_fast_command_finishes_while_corrected_question_waits_for_model(commands, monkeypatch):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def model(question, **kwargs):
            assert question == "What changed?" and kwargs["project_slug"] == PROJECT
            started.set()
            await release.wait()
            yield {"type": "done", "reply": "Fixture contextual answer"}

        monkeypatch.setattr(commands.daemon.command_room, "stream_handle_command", model)
        pending = asyncio.create_task(commands.daemon.execute_chat_command("/breifing What changed?", project_slug=PROJECT))
        try:
            await asyncio.wait_for(started.wait(), 2)
            reply = await asyncio.wait_for(commands.daemon.execute_chat_command("/updates github", project_slug=PROJECT), 2)
            assert "Orchid issue" in reply and not pending.done()
        finally:
            release.set()
        assert "Fixture contextual answer" in await asyncio.wait_for(pending, 2)

    asyncio.run(run())


def test_gateway_exposes_only_exact_project_feed_reads(commands):
    app = make_app(commands.daemon.db, commands.daemon.engine, commands.daemon)
    client = open_owner(app)
    channel = bind_channel(client, PROJECT, "slack")
    path = f"/api/project-channels/{channel['id']}/commands"
    reads = (("/updates", "Orchid issue"), ("/updates github", "Orchid issue"), ("／updates discord", "Orchid community"))
    for text, expected in reads:
        data = client.post(path, headers=bearer(channel), json={"channel_key": "support", "command": text})
        response = data.raise_for_status().json()
        assert response["project_slug"] == PROJECT
        assert expected in response["reply"] and "Birch private issue" not in response["reply"]
    for text in (
        "/updates github unexpected question", "/updates invalid", "/sync", "/clear", "/inbox question", "/ask question",
        r"\updates github", r"\clear", "／clear",
    ):
        response = client.post(path, headers=bearer(channel), json={"channel_key": "support", "command": text})
        assert response.status_code == 400, text
    commands.model.assert_not_called()
    commands.clear.assert_not_awaited()
    commands.sync.assert_not_awaited()
