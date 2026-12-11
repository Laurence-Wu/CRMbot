from unittest.mock import AsyncMock

import httpx

from app.connectors.beeper import BeeperConnector
from app.db import Database
from app.main import create_app
from app.reply_cards import reply_card_marker, reply_card_message, reply_card_path, reply_card_token, save_reply_card
from test_project_gateway import open_owner


def test_message_actions_preview_and_update_the_original_card(tmp_path, monkeypatch):
    db = Database(tmp_path / "actions.db")
    chat_id = "!project:beeper.local"
    db.update_project_group_rooms("hypit", demo_chat_id=chat_id)
    token = reply_card_token()
    legacy = f"Old reply\n\n[打开消息操作](http://127.0.0.1:8765{reply_card_path(token)})"
    save_reply_card(db, token, "hypit", chat_id, "pending-12", "beeper", legacy, refresh_view="brief")
    monkeypatch.setattr(BeeperConnector, "get_chat", AsyncMock(return_value={"network": "Beeper", "accountID": "matrix"}))
    read = AsyncMock(return_value=httpx.Response(200, json={
        "id": "confirmed-12", "isSender": True, "text": legacy,
    }))
    edit = AsyncMock(return_value={"ok": True})
    send = AsyncMock(side_effect=AssertionError("An update must not send a new message."))
    monkeypatch.setattr(BeeperConnector, "_room_request", read)
    monkeypatch.setattr(BeeperConnector, "edit_message", edit)
    monkeypatch.setattr(BeeperConnector, "send_message", send)
    client = open_owner(create_app(db))
    path = reply_card_path(token)

    html = client.get(path).raise_for_status().text
    assert "创作者反馈" in html and "更新回复" in html
    embedded = client.get(path, params={"embedded": "1", "view": "original"}).raise_for_status().text
    assert "view=updates&amp;embedded=1" in embedded
    assert all(text not in embedded for text in ("view=sources", "view=topics", "跳到原消息", "/bot-creator"))
    assert client.get(path, params={"view": "clear"}).status_code == 404
    assert client.post(path, data={"action": "update"}).status_code == 403
    read.assert_not_awaited()
    edit.assert_not_awaited()

    origin = {"Origin": "http://127.0.0.1:8765"}
    api_path = f"/api{path}"
    preview = client.get(api_path, params={"view": "x"}).raise_for_status().json()
    assert (preview["view"], preview["refresh_view"], preview["can_update"]) == ("x", "brief", True)
    changed = client.post(api_path, params={"view": "x"}, json={"action": "update"}, headers=origin).raise_for_status()
    assert changed.json()["status"] == "Beeper 原消息已更新。"
    edit.assert_awaited_once()
    assert edit.await_args.args[:2] == (chat_id, "confirmed-12")
    assert reply_card_marker(token) in edit.await_args.args[2] and "跨渠道去重简报" in edit.await_args.args[2]
    assert "原消息已是最新内容" in client.post(path, data={"action": "update"}, headers=origin).raise_for_status().text
    edit.assert_awaited_once()
    send.assert_not_awaited()
    db.update_project_group_rooms("hypit", demo_chat_id="!new:beeper.local")
    assert client.get(path).status_code == 404


def test_conversational_reply_keeps_original_and_drafts_platform_followup(tmp_path, monkeypatch):
    db = Database(tmp_path / "original.db")
    db.create_project_group(slug="comfyui", name="ComfyUI")
    chat_id = "!comfy-project:beeper.local"
    db.update_project_group_rooms("comfyui", demo_chat_id=chat_id)
    token = reply_card_token()
    text = reply_card_message("Original answer", token, slug="comfyui")
    save_reply_card(db, token, "comfyui", chat_id, "$original", "beeper", text)
    monkeypatch.setattr(BeeperConnector, "get_chat", AsyncMock(return_value={"network": "Beeper"}))
    read = AsyncMock(return_value=httpx.Response(200, json={"id": "$original", "isSender": True, "text": text}))
    write = AsyncMock(return_value={"ok": False, "conflict": True, "message": "已保留原草稿。"})
    focus = AsyncMock()
    monkeypatch.setattr(BeeperConnector, "_room_request", read)
    monkeypatch.setattr(BeeperConnector, "write_draft_in_place", write)
    monkeypatch.setattr(BeeperConnector, "focus_chat", focus)
    client = open_owner(create_app(db))
    origin = {"Origin": "http://127.0.0.1:8765"}
    path = f"/api/message-actions/{token}?view=x"
    assert not client.get(path).raise_for_status().json()["can_update"]
    assert client.post(path, json={"action": "update"}, headers=origin).status_code == 409
    assert client.post(path, json={"action": "draft"}, headers={"Origin": "https://example.com"}).status_code == 403
    read.assert_not_awaited()
    result = client.post(path, json={"action": "draft"}, headers=origin).raise_for_status().json()
    assert not result["ok"] and result["status"] == "已保留原草稿。"
    write.assert_awaited_once_with(chat_id, "/brief 结合 X 的用户报告，优先改进哪个工作流或节点？怎样验证更多用户能顺利使用？")
    focus.assert_not_awaited()

    read.return_value = httpx.Response(200, json={"id": "$original", "isSender": False, "text": text})
    write.reset_mock()
    assert client.post(path, json={"action": "draft"}, headers=origin).status_code == 409
    write.assert_not_awaited()


def test_reply_context_is_project_scoped_and_native_card_has_no_browser_controls(tmp_path):
    db = Database(tmp_path / "context.db")
    db.create_project_group(slug="ollama", name="Ollama")
    client = open_owner(create_app(db))
    url = "/api/projects/ollama/reply-context"
    result = client.get(url, params={"view": "brief"}).raise_for_status().json()
    assert result["title"] == "本地模型与运行时"
    assert client.get(url, params={"view": "topic-1"}).status_code == 404
    assert client.get(url, params={"view": "topic-9999999999999999999"}).status_code == 404
    assert client.get(url, params={"view": "clear"}).status_code == 404
    assert client.get("/api/projects/missing/reply-context").status_code == 404
    token = reply_card_token()
    text = reply_card_message("**GitHub 动态** · `/updates github`\n\n- **Topic #42** Subject", token, slug="ollama")
    assert "### 本地模型与运行时" in text
    assert "**GitHub 动态**" in text and "`/updates github`" not in text
    assert "Topic #42" in text and text.endswith(reply_card_marker(token))
    assert "/message-actions" not in text and token not in text


def test_embedded_updates_open_scoped_signal_in_the_same_panel(tmp_path):
    db = Database(tmp_path / "signal-detail.db")
    db.create_project_group(slug="ollama", name="Ollama")
    db.update_project_group_rooms("ollama", demo_chat_id="!ollama:beeper.local")
    token = reply_card_token()
    save_reply_card(db, token, "ollama", "!ollama:beeper.local", "$answer", "beeper",
                    reply_card_message("Recent product reports", token), initial_view="github")
    with db.connect() as conn:
        signal_id = conn.execute("""INSERT INTO raw_messages (
            project_slug, source_type, external_id, title, url, channel_name, author_handle,
            author_display, original_content, sanitized_content, created_at, ingested_at)
            VALUES ('ollama', 'github_issue', 'ollama/ollama#issue-42', 'Model loading fails',
                    'https://github.com/ollama/ollama/issues/42', 'Runtime', 'dev', 'Dev',
                    'Model loading fails on older hardware.', 'Model loading fails on older hardware.', '2026-12-11', '2026-12-11')
            """).lastrowid
        parent = "https://www.reddit.com/r/ollama/comments/abc12/runtime/"
        comment_id = conn.execute("""INSERT INTO raw_messages (
            project_slug, source_type, external_id, title, url, channel_name, author_handle,
            author_display, original_content, sanitized_content, created_at, ingested_at, metadata_json)
            VALUES ('ollama','reddit','reddit-comment-c2','Please add keyboard navigation',?,
                    'r/ollama','u/runtime','runtime','Please add keyboard navigation.',
                    'Please add keyboard navigation.','2026-12-11','2026-12-11', json_object('is_comment',1,'parent_url',?))
            """, (parent + "c2/", parent)).lastrowid
    client = open_owner(create_app(db))
    response = client.get(reply_card_path(token), params={"view": "original", "embedded": "1"}).raise_for_status()
    assert f"view=signal-{signal_id}&amp;embedded=1" in response.text
    report, aside = response.text.split('<aside aria-label="社区评论">', 1)
    assert "Model loading fails" in report and "Please add keyboard navigation" not in report
    assert "Please add keyboard navigation" in aside and f"view=signal-{comment_id}&amp;embedded=1" in aside
    detail = client.get(reply_card_path(token), params={"view": f"signal-{signal_id}", "embedded": "1"}).raise_for_status()
    assert "Model loading fails on older hardware." in detail.text and "https://github.com/ollama/ollama/issues/42" in detail.text
    comment = client.get(reply_card_path(token), params={"view": f"signal-{comment_id}", "embedded": "1"}).raise_for_status()
    assert parent + "c2/" in comment.text and f'href="{parent}"' in comment.text
    assert client.get("/api/projects/hypit/reply-context", params={"view": f"signal-{signal_id}"}).status_code == 404


def test_bot_creator_shows_setup_state_and_keeps_discovery_read_only(tmp_path, monkeypatch):
    db = Database(tmp_path / "creator-route.db")
    monkeypatch.setattr(BeeperConnector, "get_status", AsyncMock(return_value={"reachable": False}))
    discovery = AsyncMock(return_value={"query": "Orchid", "sources": [], "used_gemini": False})
    monkeypatch.setattr("app.main.discover_project_sources", discovery)
    client = open_owner(create_app(db))
    state = client.get("/api/bot-creator/state").raise_for_status().json()
    assert not state["beeper"]["matrix_available"]
    assert all(set(project) >= {"slug", "name", "demo_chat_id"} for project in state["projects"])
    result = client.post("/api/bot-creator/discover", json={"query": "Orchid", "api_key": "test-secret"}).raise_for_status()
    assert result.json()["used_gemini"] is False and "test-secret" not in result.text
    discovery.assert_awaited_once_with("Orchid", api_key="test-secret")
    assert db.get_project_group("orchid") is None
