from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest

from app import agent_daemon
from app.reply_cards import find_reply_card, reply_card_marker
from test_api import _make_agent_daemon


ASTER_COMMAND = "!aster-command:beeper.local"
ASTER_GITHUB = "!aster-github:beeper.local"
BIRCH_COMMAND = "!birch-command:beeper.local"
BIRCH_GITHUB = "!birch-github:beeper.local"
TIMESTAMP = "2026-06-12T10:30:00Z"


@pytest.fixture
def daemon(tmp_path):
    daemon = _make_agent_daemon(tmp_path)
    for slug, name, command_room, github_room in (
        ("aster", "Aster", ASTER_COMMAND, ASTER_GITHUB),
        ("birch", "Birch", BIRCH_COMMAND, BIRCH_GITHUB),
    ):
        daemon.db.create_project_group(slug=slug, name=name, activate=False)
        daemon.db.update_project_group_rooms(slug, demo_chat_id=command_room, github_feed_chat_id=github_room)
    return daemon


def _add_topic(conn, project, title, *, status="active"):
    return conn.execute(
        """
        INSERT INTO topics (project_slug, title, summary, status, created_at, updated_at, last_activity_at)
        VALUES (?, ?, '', ?, ?, ?, ?)
        """,
        (project, title, status, TIMESTAMP, TIMESTAMP, TIMESTAMP),
    ).lastrowid


def _add_signal(conn, project, topic_id, source_type, external_id, *, url="", chat_id=""):
    return conn.execute(
        """
        INSERT INTO raw_messages (
            project_slug, topic_id, source_type, external_id, channel_name, chat_id, url,
            author_handle, author_display, original_content, sanitized_content, created_at, ingested_at
        ) VALUES (?, ?, ?, ?, 'Feedback', ?, ?, 'example', 'Example', 'Feedback', 'Feedback', ?, ?)
        """,
        (project, topic_id, source_type, external_id, chat_id, url, TIMESTAMP, TIMESTAMP),
    ).lastrowid


def _mock_focus_api(daemon, monkeypatch, handler):
    monkeypatch.setattr(daemon.beeper, "_token", lambda: "test-token")
    monkeypatch.setattr(daemon.beeper, "_base_url", lambda: "http://localhost:23373")
    monkeypatch.setattr(
        daemon.beeper, "_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_inbox_uses_the_current_room_project_and_a_compact_summary(daemon, monkeypatch):
    daemon.db.upsert_monitored_source("aster", "github_repo", "aster/desktop", "Desktop")
    daemon.db.upsert_monitored_source("aster", "github_repo", "aster/old", "Old")
    for repo in ("api", "web"):
        daemon.db.upsert_monitored_source("birch", "github_repo", f"birch/{repo}", repo)
    with daemon.db.connect() as conn:
        conn.execute("UPDATE monitored_sources SET enabled = 0 WHERE identifier = 'aster/old'")
        conn.execute(
            "UPDATE monitored_sources SET last_synced_at = ? WHERE identifier = 'aster/desktop'", (TIMESTAMP,),
        )
        aster = _add_topic(conn, "aster", "Aster native composer", status="resurfaced")
        birch = _add_topic(conn, "birch", "Birch deployment pipeline")
        _add_signal(conn, "aster", aster, "github_issue", "aster-composer")
        _add_signal(conn, "birch", birch, "github_issue", "birch-pipeline")
        conn.executemany(
            """INSERT INTO drafts (project_slug, channel, action_type, content, created_at)
               VALUES (?, 'github', 'clarify', ?, ?)""",
            [
                ("aster", "Aster draft", TIMESTAMP),
                ("birch", "Private draft one", TIMESTAMP),
                ("birch", "Private draft two", TIMESTAMP),
            ],
        )
    briefing = Mock(wraps=daemon.engine.get_daily_briefing)
    monkeypatch.setattr(daemon.engine, "get_daily_briefing", briefing)
    daemon.db.activate_project_group("birch")

    reply = asyncio.run(daemon.execute_chat_command("/inbox", chat_id=ASTER_COMMAND))

    assert "Aster · 收件箱" in reply
    assert "1 个待看议题 · 1 个监控来源 · 已生成 1 份草稿" in reply
    assert f"#{aster}** 再次活跃 · Aster native composer" in reply
    assert "2026-06-12 10:30:00Z" in reply
    assert all(f"/{action} {aster}" in reply for action in ("topic", "open", "draft"))
    assert "Birch" not in reply and "Private draft" not in reply
    briefing.assert_called_once_with(project_slug="aster", include_details=False, include_quotes=False)


@pytest.mark.parametrize("source_type, network", [("discord", "Discord"), ("x", "X")])
def test_open_passes_exact_message_id_to_beeper_and_keeps_source_ids_scoped(
    daemon, monkeypatch, source_type, network
):
    source_room = f"!{source_type}_feedback:beeper.local"
    message_id = "$original_message_123"
    with daemon.db.connect() as conn:
        topic = _add_topic(conn, "aster", "Aster feedback")
        signal = _add_signal(
            conn, "aster", topic, source_type, f"beeper_{source_room}_{message_id}", chat_id=source_room,
        )
    get_chat = AsyncMock(return_value={"id": source_room, "network": network})
    monkeypatch.setattr(daemon.beeper, "get_chat", get_chat)
    requests = []

    def focus(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/focus"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True})

    _mock_focus_api(daemon, monkeypatch, focus)

    async def run():
        for command in (f"/open #{topic}", f"/open signal {signal}"):
            same_project = await daemon.execute_chat_command(command, chat_id=ASTER_COMMAND)
            other_project = await daemon.execute_chat_command(command, chat_id=BIRCH_COMMAND)
            assert "已在 Beeper 打开原消息" in same_project
            assert "当前项目没有这条记录的原文" in other_project

    asyncio.run(run())

    assert requests == [{"chatID": source_room, "messageID": message_id}] * 2
    assert get_chat.await_args_list == [call(source_room)] * 2


@pytest.mark.parametrize("focus_failure", ["rejected", "disconnected", "malformed"])
def test_open_shows_scoped_github_activity_and_falls_back_to_stored_source_link(daemon, monkeypatch, focus_failure):
    issue_url = "https://github.com/example/aster/issues/127"
    discord_url = "https://discord.com/channels/1/2/3"
    source_room = "!aster-discord:beeper.local"
    with daemon.db.connect() as conn:
        topic = _add_topic(conn, "aster", "Feedback linked to an issue")
        issue = _add_signal(conn, "aster", topic, "github_issue", "gh-127", url=issue_url)
        _add_signal(conn, "aster", topic, "discord", f"beeper_{source_room}_$456", chat_id=source_room)
        signal = _add_signal(
            conn, "aster", None, "discord", f"beeper_{source_room}_$123", chat_id=source_room, url=discord_url,
        )
        unsafe = _add_signal(conn, "aster", None, "x", "post-12", url="https://user:secret@example.net/path")

    chats = {source_room: {"id": source_room, "network": "Discord"}}
    get_chat = AsyncMock(side_effect=chats.get)
    monkeypatch.setattr(daemon.beeper, "get_chat", get_chat)
    requests = []

    def focus(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if focus_failure == "disconnected":
            raise httpx.ConnectError("Beeper is closed", request=request)
        if focus_failure == "malformed":
            return httpx.Response(200, headers={"Content-Type": "application/json"}, text="{")
        return httpx.Response(200, json={"success": False})

    _mock_focus_api(daemon, monkeypatch, focus)

    async def run():
        aster_feed = await daemon.execute_chat_command("/open github", chat_id=ASTER_COMMAND)
        birch_feed = await daemon.execute_chat_command("/open github", chat_id=BIRCH_COMMAND)
        assert issue_url in aster_feed and "Open Issue" in aster_feed
        assert issue_url not in birch_feed and "no Open Issues yet" in birch_feed
        get_chat.assert_not_awaited()
        assert issue_url in await daemon.execute_chat_command(f"/open signal {issue}", chat_id=ASTER_COMMAND)
        assert discord_url in await daemon.execute_chat_command(f"/open signal {signal}", chat_id=ASTER_COMMAND)
        assert issue_url in await daemon.execute_chat_command(f"/open {topic}", chat_id=ASTER_COMMAND)
        assert "user:secret" not in await daemon.execute_chat_command(f"/open signal {unsafe}", chat_id=ASTER_COMMAND)

    asyncio.run(run())

    assert get_chat.await_args_list == [call(source_room), call(source_room)]
    assert requests == [
        {"chatID": source_room, "messageID": "$123"},
        {"chatID": source_room, "messageID": "$456"},
    ]


def test_repos_uses_synced_project_metadata_and_status_trusts_an_open_websocket(daemon, monkeypatch):
    daemon.db.upsert_monitored_source(
        "aster", "github_user", "aster-maintainer", "Aster Maintainer", metadata={
            "total_repos": 7,
            "total_stars": 42,
            "top_repos": [{
                "name": "desktop-addon",
                "stars": 42,
                "open_issues": 2,
                "html_url": "https://github.com/aster-maintainer/desktop-addon",
            }],
        },
    )
    daemon.db.upsert_monitored_source("aster", "github_user", "unsynced", "New Maintainer")
    daemon.db.upsert_monitored_source("birch", "github_repo", "birch/internal-service", "Internal Service")
    fetch = AsyncMock(side_effect=AssertionError("A repository list must use synced metadata"))
    status = AsyncMock(return_value={"authenticated": True})
    monkeypatch.setattr(daemon.engine.github, "fetch_user_repos_overview", fetch)
    monkeypatch.setattr(daemon.beeper, "get_status", status)

    async def run():
        repos = await daemon.execute_chat_command("/repos", chat_id=ASTER_COMMAND)
        assert "Aster · GitHub 仓库" in repos
        assert "7 个仓库 · 42★" in repos and "desktop-addon" in repos
        assert "@unsynced" in repos and "/sync" in repos
        assert "birch/internal-service" not in repos
        fetch.assert_not_awaited()

        daemon._ws_connected = True
        assert "WebSocket 已连接" in await daemon.execute_chat_command("/status", chat_id=ASTER_COMMAND)
        status.assert_not_awaited()

        daemon._ws_connected = False
        http_status = await daemon.execute_chat_command("/status", chat_id=ASTER_COMMAND)
        assert "HTTP 已连接 · 等待 WebSocket" in http_status
        status.assert_awaited_once_with()

    asyncio.run(run())


@pytest.fixture
def room_writes(daemon, monkeypatch):
    writes = Mock(
        local=AsyncMock(return_value={"ok": True, "message_id": "$reply"}),
        matrix=AsyncMock(return_value={"ok": True, "message_id": "$reply"}),
        edit=AsyncMock(),
        delete=AsyncMock(),
        typing=AsyncMock(),
        matrix_configured=Mock(return_value=False),
    )
    monkeypatch.setattr(daemon.beeper, "send_message", writes.local)
    monkeypatch.setattr(daemon.beeper, "edit_message", writes.edit)
    monkeypatch.setattr(daemon.beeper, "delete_message", writes.delete)
    monkeypatch.setattr(daemon.matrix_bot, "is_configured", writes.matrix_configured)
    monkeypatch.setattr(daemon.matrix_bot, "send_message", writes.matrix)
    monkeypatch.setattr(daemon.matrix_bot, "edit_message", writes.edit)
    monkeypatch.setattr(daemon.matrix_bot, "set_typing", writes.typing)
    return writes


@pytest.mark.parametrize("use_matrix", [False, True], ids=["local", "matrix"])
def test_room_publishes_only_the_final_model_reply(daemon, monkeypatch, room_writes, use_matrix):
    room_writes.matrix_configured.return_value = use_matrix
    final_reply = "Native composer support shipped."

    async def run():
        in_progress = asyncio.Event()
        finish = asyncio.Event()
        typing_started = asyncio.Event()

        async def typing(_slug, _chat_id, *, typing):
            if typing:
                typing_started.set()

        if use_matrix:
            monkeypatch.setattr(agent_daemon, "TYPING_DELAY", 0.01)
            room_writes.typing.side_effect = typing

        async def model(text, *, project_slug):
            assert (text, project_slug) == ("What changed?", "aster")
            yield {"type": "step", "text": "Gathering project context…"}
            yield {"type": "thought_delta", "text": "Private model reasoning"}
            yield {"type": "content_delta", "text": "Provisional details"}
            in_progress.set()
            await finish.wait()
            yield {"type": "done", "reply": final_reply, "thought": "Private final thought"}

        monkeypatch.setattr(daemon.command_room, "stream_handle_command", model)
        task = asyncio.create_task(
            daemon._handle_room_message_streaming("aster", ASTER_COMMAND, "$user", "What changed?"),
        )
        try:
            await asyncio.wait_for(in_progress.wait(), timeout=2)
            # Give any scheduled preview task a chance to run while the answer is held open.
            if use_matrix:
                await asyncio.wait_for(typing_started.wait(), timeout=2)
            else:
                await asyncio.sleep(0.02)
            room_writes.local.assert_not_awaited()
            room_writes.matrix.assert_not_awaited()
            assert not task.done()
        finally:
            finish.set()
            handled = await asyncio.wait_for(task, timeout=2)

        assert handled
        if use_matrix:
            room_writes.matrix.assert_awaited_once()
            slug, chat_id, reply = room_writes.matrix.await_args.args
            assert (slug, chat_id) == ("aster", ASTER_COMMAND)
            room_writes.local.assert_not_awaited()
            assert room_writes.typing.await_args_list == [
                call("aster", ASTER_COMMAND, typing=True), call("aster", ASTER_COMMAND, typing=False),
            ]
        else:
            room_writes.local.assert_awaited_once()
            room_writes.matrix.assert_not_awaited()
            room_writes.typing.assert_not_awaited()
            chat_id, reply = room_writes.local.await_args.args
            assert chat_id == ASTER_COMMAND
        assert f"\n\n{final_reply}\n\n" in reply
        assert not any(text in reply for text in (
            "Gathering project context", "Private model reasoning", "Private final thought", "Provisional details",
            "Thinking", "Reasoning…", "Streaming response…", "▍",
        ))
        with daemon.db.connect() as conn:
            token = conn.execute("SELECT token FROM beeper_reply_cards WHERE project_slug='aster'").fetchone()[0]
        assert reply.endswith(reply_card_marker(token))
        assert "/message-actions" not in reply
        card = find_reply_card(daemon.db, token)
        assert card["message_id"] == "$reply"
        assert card["transport"] == ("matrix" if use_matrix else "beeper")
        assert card["refresh_view"] is None
        room_writes.edit.assert_not_awaited()
        room_writes.delete.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("stream_end", ["silent", "incomplete", "failure"])
def test_room_does_not_publish_partial_or_empty_model_text(daemon, monkeypatch, room_writes, stream_end):
    room_writes.matrix_configured.return_value = True

    async def model(*_, **__):
        yield {"type": "step", "text": "Gathering context"}
        yield {"type": "thought_delta", "text": "Private context"}
        yield {"type": "content_delta", "text": "Provisional answer"}
        await asyncio.sleep(0.02)
        if stream_end == "silent":
            yield {"type": "done", "reply": "", "handled": True}
        if stream_end == "failure":
            raise RuntimeError("Private service details")

    monkeypatch.setattr(daemon, "stream_execute_chat_command", model)
    handled = asyncio.run(daemon._handle_room_message_streaming("aster", ASTER_COMMAND, "$user", "/ask question"))

    room_writes.local.assert_not_awaited()
    room_writes.edit.assert_not_awaited()
    room_writes.delete.assert_not_awaited()
    room_writes.typing.assert_not_awaited()
    if stream_end == "failure":
        assert handled
        room_writes.matrix.assert_awaited_once()
        project_slug, chat_id, reply = room_writes.matrix.await_args.args
        assert (project_slug, chat_id) == ("aster", ASTER_COMMAND)
        assert "失败" in reply
        assert not any(text in reply for text in (
            "Gathering context", "Private context", "Private service details", "Provisional answer",
        ))
    else:
        room_writes.matrix.assert_not_awaited()
        if stream_end == "silent":
            assert handled
