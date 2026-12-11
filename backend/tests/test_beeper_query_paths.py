from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx

from app.agent_daemon import BeeperAgentDaemon
from app.command_room import CommandRoom
from app.connectors.beeper import BeeperConnector
from app.connectors.github_conn import GitHubConnector
from app.connectors.reddit_conn import RedditConnector
from app.db import Database
from app.engine import SignalEngine
from app.llm import DeepSeekClient
from app.memory import MemoryService


def _engine(tmp_path):
    db = Database(tmp_path / "queries.db")
    llm = DeepSeekClient(db)
    memory = MemoryService(db)
    return SignalEngine(db, llm, memory, BeeperConnector(db), GitHubConnector(db), RedditConnector(db))


def _command_daemon(tmp_path):
    engine = _engine(tmp_path)
    engine.db.create_project_group(slug="sandbox-bot", name="Sandbox Bot", activate=False)
    room = CommandRoom(engine.db, engine.llm, engine.memory, engine)
    return BeeperAgentDaemon(engine.db, engine.beeper, engine, room)


def _add_message(conn, project, message_id, *, topic_id=None, pool="signal", sandbox=False):
    conn.execute(
        """
        INSERT INTO raw_messages (
            project_slug, source_type, external_id, channel_name, author_handle, author_display,
            title, original_content, sanitized_content, triage_pool, topic_id, is_sandbox,
            is_borderline, created_at, ingested_at
        ) VALUES (?, 'discord', ?, 'Feedback', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (project, message_id, message_id, message_id, message_id, message_id, message_id,
         pool, topic_id, sandbox, "2025-01-01", "2025-01-01"),
    )


def _add_topic(conn, number, *, project="hypit", status="active", signal=True):
    topic_id = conn.execute(
        """
        INSERT INTO topics (project_slug, title, summary, status, dimensions_json, created_at, updated_at, last_activity_at)
        VALUES (?, ?, '', ?, ?, ?, ?, ?)
        """,
        (project, f"Topic {number}", status, json.dumps({"independent_reach": {"unique_users": 1}}),
         "2025-01-01", "2025-01-01", f"2025-01-01T00:00:{number:02d}Z"),
    ).lastrowid
    if signal:
        _add_message(conn, project, f"quote-{number}", topic_id=topic_id)
    return topic_id


def _track_selects(db, monkeypatch):
    selects = []
    original = db.connect

    @contextmanager
    def connection():
        with original() as conn:
            conn.set_trace_callback(lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
            yield conn

    monkeypatch.setattr(db, "connect", connection)
    return selects


def test_topic_views_limit_rows_and_batch_quotes_by_project(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    with engine.db.connect() as conn:
        resurfaced = _add_topic(conn, 1, status="resurfaced")
        for number in range(2, 32):
            newest = _add_topic(conn, number)
        _add_topic(conn, 32, signal=False)
        _add_topic(conn, 33, status="snoozed")
        _add_topic(conn, 34, project="agent-reach")
        _add_message(conn, "agent-reach", "other-project-quote", topic_id=resurfaced)

    selects = _track_selects(engine.db, monkeypatch)
    topics = engine.list_topics(status="active", project_slug="hypit")
    assert len(topics) == 31
    assert [topic["id"] for topic in topics[:2]] == [resurfaced, newest]
    assert [quote["title"] for quote in topics[0]["quotes"]] == ["quote-1"]
    assert len(selects) == 2  # One project query and one batch of quotes.

    selects.clear()
    compact = engine.list_topics(status="active", project_slug="hypit", limit=2, include_quotes=False)
    assert [topic["id"] for topic in compact] == [resurfaced, newest]
    assert all(not topic["quotes"] for topic in compact)
    assert len(selects) == 1 and "LIMIT 2" in selects[0]

    selects.clear()
    detail = engine.list_topics(project_slug="hypit", topic_id=resurfaced, limit=1)
    assert detail == [topics[0]]
    assert len(selects) == 2


def test_compact_briefing_keeps_counts_without_loading_details(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    with engine.db.connect() as conn:
        for number in range(8):
            _add_topic(conn, number)
        _add_topic(conn, 9, status="snoozed")
        _add_topic(conn, 10, status="resurfaced")
        _add_topic(conn, 11, signal=False)
        _add_topic(conn, 12, project="agent-reach")
        _add_message(conn, "hypit", "faq", pool="support_faq", sandbox=True)
        _add_message(conn, "hypit", "noise", pool="noise")

    selects = _track_selects(engine.db, monkeypatch)
    compact = engine.get_daily_briefing("hypit", include_details=False, include_quotes=False)
    assert len(selects) == 3
    assert compact["scanned_total"] == 12
    assert (compact["active_topics_count"], compact["resurfaced_count"], compact["snoozed_count"]) == (9, 1, 1)
    assert (compact["signal_messages"], compact["noise_blocked"], compact["support_faq_count"]) == (10, 1, 1)
    assert compact["by_channel"] == {"discord": {"total": 12, "live": 11, "signals": 10}}
    assert len(compact["top_topics"]) == 6 and not compact["top_topics"][0]["quotes"]
    assert not compact["faq_items"] and not compact["noise_items"] and not compact["borderline_spot_checks"]

    full = engine.get_daily_briefing("hypit")
    assert compact.keys() == full.keys()
    assert [topic["id"] for topic in full["top_topics"]] == [topic["id"] for topic in compact["top_topics"]]
    assert full["top_topics"][0]["quotes"] and full["faq_items"] and full["noise_items"] and full["borderline_spot_checks"]


def test_agent_signals_progress_before_context_and_reuses_snapshot(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    room = CommandRoom(engine.db, engine.llm, engine.memory, engine)
    briefing = Mock(wraps=engine.get_daily_briefing)
    monkeypatch.setattr(engine, "get_daily_briefing", briefing)

    async def first_event():
        stream = room.stream_handle_command("What changed?", project_slug="hypit")
        assert (await anext(stream))["type"] == "step"
        briefing.assert_not_called()
        await stream.aclose()

    asyncio.run(first_event())

    cold = room._build_agent_prompt_and_history("hypit")
    warm = room._build_agent_prompt_and_history("hypit")
    assert cold[1:4] == warm[1:4]
    briefing.assert_called_once_with(project_slug="hypit", include_details=False, include_quotes=False)

    room.invalidate_context_cache("hypit")
    room._build_agent_prompt_and_history("hypit")
    assert briefing.call_count == 2


def _seed_conversation(db, slug):
    with db.connect() as conn:
        topic = _add_topic(conn, 1, project=slug)
        conn.execute(
            "INSERT INTO drafts (project_slug, topic_id, channel, action_type, content, created_at) "
            "VALUES (?, ?, 'github', 'reply', 'Saved draft', '2025-01-01')", (slug, topic),
        )
        for project in (slug, "hypit"):
            conn.execute(
                "INSERT INTO command_history (project_slug, role, message, created_at) "
                "VALUES (?, 'user', 'Saved question', '2025-01-01')", (project,),
            )


def _preserved_conversation_rows(db, slug):
    with db.connect() as conn:
        for table in ("raw_messages", "topics", "drafts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE project_slug = ?", (slug,)).fetchone()[0] == 1
        assert [row["project_slug"] for row in conn.execute("SELECT project_slug FROM command_history")] == ["hypit"]


def test_exact_cli_and_web_clear_only_scoped_agent_history(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    slug = "sandbox-bot"
    old = "!current:sandbox.test"
    daemon.db.update_project_group_rooms(slug, demo_chat_id=old)
    _seed_conversation(daemon.db, slug)
    clear = AsyncMock(side_effect=AssertionError("unexpected rotation"))
    monkeypatch.setattr(daemon, "_clear_scoped_history", clear)
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", Mock(side_effect=AssertionError("unexpected model call")))

    async def run():
        events = [event async for event in daemon.stream_execute_chat_command("/CLEAR", project_slug=slug)]
        assert events == [{
            "type": "done", "reply": "已清空当前对话。", "thought": "", "handled": True, "conversation_cleared": True,
        }]
        assert await daemon.execute_chat_command("/clear", project_slug=slug) == "已清空当前对话。"

    asyncio.run(run())
    assert daemon.db.get_project_group(slug)["demo_chat_id"] == old
    _preserved_conversation_rows(daemon.db, slug)
    clear.assert_not_awaited()


def test_full_history_aliases_keep_project_rotation(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    clear = AsyncMock(return_value={"ok": True, "rotation_committed": True})
    monkeypatch.setattr(daemon, "clear_project_and_rooms", clear)
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", Mock(side_effect=AssertionError("unexpected model call")))

    async def run():
        for text in ("/clear-history", "/CLEAR-HISTORY", "清空历史"):
            events = [event async for event in daemon.stream_execute_chat_command(text, project_slug="sandbox-bot")]
            assert events == [{
                "type": "done", "reply": "已清空当前项目历史。已切换到新的 Beeper 会话。", "thought": "", "handled": True,
            }]
    asyncio.run(run())
    assert clear.await_count == 3
    for call in clear.await_args_list:
        assert call.args == ("sandbox-bot",)
        assert call.kwargs == {"clear_beeper": True, "post_welcome": True}


def test_native_clear_rotates_to_empty_room_and_moves_delivery_receipts(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    slug = "sandbox-bot"
    old, new, legacy = "!old:sandbox.test", "!new:sandbox.test", "!old-feed:sandbox.test"
    daemon.db.update_project_group_rooms(slug, demo_chat_id=old, github_feed_chat_id=legacy)
    _seed_conversation(daemon.db, slug)
    daemon.db.set_setting(f"agent_watermark_{old}", "before-clear")
    daemon.db.set_setting(f"agent_watermark_{new}", "stale")

    def receipt(chat_id, key):
        with daemon.db.connect() as conn:
            conn.execute(
                "INSERT INTO beeper_feed_deliveries (chat_id, feed_type, item_key, beeper_message_id, delivered_at) "
                "VALUES (?, 'project_feed', ?, '$kept', '2025-01-01')", (chat_id, key),
            )

    receipt(old, "earlier")
    receipt(legacy, "old-feed")
    daemon.db.set_setting("beeper_access_token", "fixture-beeper-token")
    calls = []
    create_path = "/_matrix/client/v3/createRoom"
    old_path = f"/v1/chats/{old}"
    new_path = f"/v1/chats/{new}"
    tag_path = f"/_matrix/client/v3/user/@owner:sandbox.test/rooms/{new}/account_data/m.tag"
    leave_path = f"/_matrix/client/v3/rooms/{old}/leave"

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if path == old_path:
            return httpx.Response(200, json={"id": old, "network": "Beeper", "title": "Sandbox", "description": "Original topic"})
        if path == create_path:
            assert json.loads(request.content) == {
                "name": "Sandbox", "topic": "Original topic", "preset": "private_chat", "visibility": "private",
            }
            provisioned.set()
            return httpx.Response(200, json={"room_id": new})
        if path == tag_path:
            assert "u.sandbox-bot" in json.loads(request.content)["tags"]
            return httpx.Response(200)
        if path == new_path:
            avatar = Path(json.loads(request.content)["imgURL"])
            assert avatar.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            return httpx.Response(200)
        if path == "/v1/focus":
            assert json.loads(request.content) == {"chatID": new}
            assert daemon.db.get_project_group(slug)["demo_chat_id"] == new
            raise RuntimeError("Focus temporarily unavailable")
        if path == f"{old_path}/archive":
            return httpx.Response(503)
        if path == leave_path:
            return httpx.Response(200)
        raise AssertionError(f"Unexpected Beeper request: {request.method} {path}")

    refresh = AsyncMock(side_effect=RuntimeError("Subscription temporarily unavailable"))
    send = AsyncMock(side_effect=AssertionError("new room must be empty and old room must stay quiet"))
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(daemon.beeper, "_client", lambda **_: httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(daemon.beeper, "get_status", AsyncMock(return_value={"matrix_user_id": "@owner:sandbox.test"}))
    monkeypatch.setattr(daemon, "_refresh_ws_subscriptions", refresh)
    monkeypatch.setattr(daemon, "_send_room_message", send)
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", lambda _: False)
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", Mock(side_effect=AssertionError("unexpected model call")))
    provisioned = asyncio.Event()

    async def run():
        async with daemon.engine._beeper_delivery_lock:
            task = asyncio.create_task(daemon._handle_room_message_streaming(slug, old, "$clear", "/clear"))
            await asyncio.wait_for(provisioned.wait(), timeout=2)
            assert daemon.db.get_project_group(slug)["demo_chat_id"] == old
            receipt(old, "in-flight")
        assert await asyncio.wait_for(task, timeout=2) is True

    asyncio.run(run())
    group = daemon.db.get_project_group(slug)
    assert (group["demo_chat_id"], group["github_feed_chat_id"]) == (new, legacy)
    assert daemon.db.get_setting(f"beeper_demo_chat_id_{slug}") == new
    assert not daemon.db.get_setting(f"agent_watermark_{old}") and not daemon.db.get_setting(f"agent_watermark_{new}")
    assert new in {room["chat_id"] for room in daemon._get_polled_rooms()}
    with daemon.db.connect() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT chat_id, item_key, beeper_message_id FROM beeper_feed_deliveries ORDER BY item_key",
        )] == [(new, "earlier", "$kept"), (new, "in-flight", "$kept"), (legacy, "old-feed", "$kept")]
    _preserved_conversation_rows(daemon.db, slug)
    refresh.assert_awaited_once()
    assert calls == [
        ("GET", old_path), ("POST", create_path), ("PUT", tag_path), ("PATCH", new_path),
        ("POST", "/v1/focus"), ("POST", f"{old_path}/archive"), ("POST", leave_path),
    ]
    send.assert_not_awaited()


def test_clear_preview_and_incomplete_commands_stay_local_without_mutating(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    clear = AsyncMock(side_effect=AssertionError("unexpected clear"))
    monkeypatch.setattr(daemon, "clear_project_and_rooms", clear)
    monkeypatch.setattr(daemon.db, "clear_command_history", Mock(side_effect=AssertionError("unexpected local clear")))
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", Mock(side_effect=AssertionError("unexpected model call")))

    async def run():
        for text, usage in (
            ("clear", "/clear"),
            ("clear-history", "/clear"),
            ("/clear all", "/clear"),
            ("\\ clear", "/help"),
            ("\\clear-history --help", "/help"),
            ("/help clear-history", "/clear"),
            ("/cleer now", "/clear"),
            ("/resolve", "/resolve <议题编号>"),
            ("/watch", "/watch <github|github_user|x|discord|reddit> <目标>"),
        ):
            events = [event async for event in daemon.stream_execute_chat_command(text, project_slug="sandbox-bot")]
            assert len(events) == 1 and events[0]["type"] == "done"
            assert usage in events[0]["reply"] and "Unknown command" not in events[0]["reply"]

    asyncio.run(run())
    clear.assert_not_awaited()


def test_clear_conversation_question_cannot_rotate_rooms(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    clear = AsyncMock(side_effect=AssertionError("unexpected clear"))
    monkeypatch.setattr(daemon, "clear_project_and_rooms", clear)
    question = "我可以怎样清空历史？"

    async def answer(text, *, project_slug):
        assert (text, project_slug) == (question, "sandbox-bot")
        yield {"type": "done", "reply": "请先了解清理范围。"}

    monkeypatch.setattr(daemon.command_room, "stream_handle_command", answer)
    reply = asyncio.run(daemon.execute_chat_command(question, project_slug="sandbox-bot"))
    assert "请先了解清理范围。" in reply
    clear.assert_not_awaited()


def test_read_only_shortcuts_use_the_same_project_data_as_slash_commands(tmp_path, monkeypatch):
    daemon = _command_daemon(tmp_path)
    monkeypatch.setattr(daemon.command_room, "stream_handle_command", Mock(side_effect=AssertionError("unexpected model call")))

    async def run():
        for command, aliases in (("/inbox", ("inbox", "收件箱")), ("/links", ("links", "资源链接"))):
            expected = await daemon.execute_chat_command(command, project_slug="sandbox-bot")
            assert "Sandbox Bot" in expected
            for text in aliases:
                assert await daemon.execute_chat_command(text, project_slug="sandbox-bot") == expected

    asyncio.run(run())
