import asyncio
from unittest.mock import AsyncMock

from app.connectors.beeper import BeeperConnector
from app.main import create_app
from app.message_format import render_matrix_message
from test_api import _make_agent_daemon
from test_beeper_experience import _add_signal, _add_topic
from test_project_gateway import open_owner


def test_model_uses_verified_project_citations_and_labels_updates(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    db = daemon.db
    chat = "!group:beeper.local"
    pr = "https://github.com/example/core/pull/42"
    with db.connect() as conn:
        topic = _add_topic(conn, "hypit", "Open pull request")
        message_id = _add_signal(conn, "hypit", topic, "discord", f"beeper_{chat}_147", chat_id=chat)
        conn.execute("UPDATE raw_messages SET title = 'Export crashes for new users' WHERE id = ?", (message_id,))
        _add_signal(conn, "hypit", topic, "github_pr", "example/core#pr-42", url=pr)
        foreign_topic = _add_topic(conn, "agent-reach", "Other bot")
        unrelated = _add_signal(conn, "agent-reach", foreign_topic, "discord", "other", url="https://example.com/other")
    raw_reply = f"## Updates\n\n- The group reported a fix. [[source:{message_id}]]\n- PR #42 is open. [[source:{unrelated}]]"

    async def model(**kwargs):
        assert "reported changes updates" in kwargs["system_prompt"]
        assert "actions you propose" in kwargs["system_prompt"]
        assert "name the user barrier it removes" in kwargs["system_prompt"]
        assert "who could use the product after the change" in kwargs["system_prompt"]
        assert f"[[source:{message_id}]]" in kwargs["context_text"]
        assert "127.0.0.1" not in kwargs["context_text"]
        yield {"type": "content_delta", "text": raw_reply}

    monkeypatch.setattr(daemon.command_room.llm, "stream_agent_reply", model)
    actual = asyncio.run(daemon.execute_chat_command("/ask What recent advice was posted?", project_slug="hypit"))
    assert actual.startswith("## Updates")
    assert f"[Discord](http://127.0.0.1:8765/open/source/hypit/{message_id})" in actual
    assert f"[PR #42]({pr})" in actual
    assert "[[source:" not in actual and "example.com/other" not in actual


def test_local_group_link_opens_the_exact_message_only_on_navigation(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    db = daemon.db
    chat = "!group:beeper.local"
    with db.connect() as conn:
        topic = _add_topic(conn, "hypit", "Verified source")
        item = _add_signal(conn, "hypit", topic, "discord", f"beeper_{chat}_147", chat_id=chat)
    focus = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(BeeperConnector, "focus_chat", focus)
    monkeypatch.setattr(BeeperConnector, "get_chat", AsyncMock(return_value={"network": "Discord"}))

    with open_owner(create_app(db)) as client:
        path = f"/open/source/hypit/{item}"
        assert "Open original message" in client.get(path).raise_for_status().text
        assert client.get(f"/open/source/agent-reach/{item}").status_code == 404
        focus.assert_not_awaited()
        response = client.get(path, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-User": "?1"}).raise_for_status()
        assert "Original message opened" in response.text
        focus.assert_awaited_once_with(chat, message_id="147")


def test_markdown_reply_keeps_block_formatting_in_beeper(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    chat = "!bot:beeper.local"
    body = "## Updates\n\n- **One** [PR](https://example.com/pull/1)"
    send = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(daemon.beeper, "send_message", send)

    async def reply(*_, **_kwargs):
        yield {"type": "done", "reply": body}

    monkeypatch.setattr(daemon, "stream_execute_chat_command", reply)
    assert asyncio.run(daemon._handle_room_message_streaming("hypit", chat, "$owner", "/ask updates"))
    send.assert_awaited_once_with(chat, "\u200b\n\n" + body)
    rendered = render_matrix_message(send.await_args.args[1])
    assert "<h2>Updates</h2>" in rendered["formatted_body"]
    assert "<li><strong>One</strong>" in rendered["formatted_body"]
    assert "https://example.com/pull/1" in rendered["body"]
