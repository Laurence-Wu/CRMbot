from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent_daemon import BeeperAgentDaemon
from app.command_room import CommandRoom
from app.connectors.beeper import BeeperConnector
from app.connectors.github_conn import GitHubConnector
from app.connectors.reddit_conn import RedditConnector
from app.db import Database
from app.engine import SignalEngine
from app.llm import DeepSeekClient
from app.memory import MemoryService
from app.project_gateway import create_project_gateway_router


def make_store(tmp_path):
    store = Database(tmp_path / "gateway.db")
    store.create_project_group(slug="layout-kit", name="Layout Kit", activate=False)
    return store


def make_app(store, engine, daemon):
    app = FastAPI()
    app.include_router(create_project_gateway_router(store, engine, daemon))
    return app


def open_owner(app):
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def bind_channel(client, project, platform, channel_key="support"):
    response = client.post(f"/api/projects/{project}/channels", json={"platform": platform, "channel_key": channel_key})
    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def bearer(channel):
    return {"Authorization": f"Bearer {channel['token']}"}


def test_channel_tokens_are_one_time_project_scoped_and_revocable(tmp_path):
    store = make_store(tmp_path)
    engine = SimpleNamespace(ingest_message=AsyncMock(return_value={"inserted": True, "id": 42}))
    daemon = SimpleNamespace(execute_chat_command=AsyncMock(return_value="Project overview"))
    app = make_app(store, engine, daemon)

    with open_owner(app) as owner, TestClient(app, base_url="https://adapter.example", client=("203.0.113.5", 50000)) as adapter:
        slack = bind_channel(owner, "hypit", "slack")
        other = bind_channel(owner, "layout-kit", "slack")
        assert slack["token"] != other["token"]
        assert owner.post(
            "/api/projects/hypit/channels", json={"platform": "slack", "channel_key": "support"}
        ).status_code == 409
        assert owner.post(
            "/api/projects/hypit/channels", json={"platform": "wechat", "channel_key": "private"}
        ).status_code == 422
        assert adapter.post(
            "/api/projects/hypit/channels", json={"platform": "slack", "channel_key": "external"}
        ).status_code == 403
        assert owner.post(
            "/api/projects/hypit/channels",
            json={"platform": "slack", "channel_key": "external"},
            headers={"Origin": "https://untrusted.example"},
        ).status_code == 403

        listed = owner.get("/api/projects/hypit/channels").json()["channels"]
        assert [item["id"] for item in listed] == [slack["id"]]
        assert "token" not in listed[0] and "token_hash" not in listed[0]
        with store.connect() as conn:
            stored = conn.execute("SELECT token_hash FROM project_channel_bindings WHERE id = ?", (slack["id"],)).fetchone()
            assert len(stored["token_hash"]) == 64 and stored["token_hash"] != slack["token"]

        route = f"/api/project-channels/{slack['id']}"
        payload = {"event_id": "signal-1", "channel_key": "support", "text": "Suggest a shorter export workflow."}
        assert adapter.post(f"{route}/signals", json=payload).status_code == 401
        assert adapter.post(f"{route}/signals", headers=bearer(other), json=payload).status_code == 401
        assert adapter.post(f"{route}/signals", headers=bearer(slack), json={**payload, "channel_key": "private"}).status_code == 403
        assert adapter.post(f"{route}/signals", headers=bearer(slack), json={**payload, "project_slug": "layout-kit"}).status_code == 422
        assert adapter.post(
            f"{route}/signals", headers=bearer(slack),
            json={**payload, "attachments": [{"url": "https://user:token@example.test/file"}]},
        ).status_code == 422
        assert adapter.post(
            f"{route}/commands", headers=bearer(slack), json={"channel_key": "support", "command": "/clear"}
        ).status_code == 400
        assert adapter.post(
            f"{route}/commands", headers=bearer(slack), json={"channel_key": "support", "command": "/project create hijack"}
        ).status_code == 400
        assert adapter.post(
            f"{route}/commands", headers=bearer(slack), json={"channel_key": "support", "command": "/briefing"}
        ).status_code == 400
        daemon.execute_chat_command.assert_not_awaited()
        engine.ingest_message.assert_not_awaited()

        allowed = adapter.post(f"{route}/commands", headers=bearer(slack), json={"channel_key": "support", "command": "/project"})
        assert allowed.json() == {"project_slug": "hypit", "bot_id": "hypit", "platform": "slack", "reply": "Project overview"}
        daemon.execute_chat_command.assert_awaited_once_with("/project", project_slug="hypit")

        assert owner.delete(f"/api/projects/layout-kit/channels/{slack['id']}").status_code == 404
        assert owner.delete(f"/api/projects/hypit/channels/{slack['id']}").status_code == 204
        assert adapter.post(f"{route}/signals", headers=bearer(slack), json=payload).status_code == 401


def test_platform_events_reach_the_same_bot_and_stay_in_their_project(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    llm = DeepSeekClient(store)
    monkeypatch.setattr(llm, "chat_json", AsyncMock(return_value=None))
    beeper = BeeperConnector(store)
    send = AsyncMock(side_effect=AssertionError("Cross-platform intake must not send to Beeper"))
    monkeypatch.setattr(beeper, "send_message", send)
    memory = MemoryService(store)
    engine = SignalEngine(store, llm, memory, beeper, GitHubConnector(store), RedditConnector(store))
    daemon = BeeperAgentDaemon(store, beeper, engine, CommandRoom(store, llm, memory, engine))

    with open_owner(make_app(store, engine, daemon)) as owner:
        slack = bind_channel(owner, "hypit", "slack")
        telegram = bind_channel(owner, "hypit", "telegram")
        other = bind_channel(owner, "layout-kit", "slack")
        common = {
            "channel_key": "support",
            "event_id": "001",
            "text": "A reproducible layout problem requires a fix.",
            "author": "maintainer",
            "url": "https://example.test/issues/31",
            "occurred_at": "2026-12-09T08:00:00+08:00",
            "attachments": [{"url": "https://example.test/layout.png", "title": "Layout screenshot", "content_type": "image/png"}],
        }
        for channel, title in ((slack, "Slack layout signal"), (telegram, "Telegram layout signal"), (other, "Private second project")):
            route = f"/api/project-channels/{channel['id']}/signals"
            payload = {**common, "title": title}
            first = owner.post(route, headers=bearer(channel), json=payload)
            assert first.status_code == 200, first.text
            assert first.json()["bot_id"] == channel["project_slug"]
            assert first.json()["inserted"] is True
            repeated = owner.post(route, headers=bearer(channel), json=payload).json()
            assert repeated["inserted"] is False and repeated["id"] == first.json()["id"]

        assert engine.get_daily_briefing(project_slug="hypit")["scanned_total"] == 2
        assert engine.get_daily_briefing(project_slug="layout-kit")["scanned_total"] == 1
        assert set(engine.get_daily_briefing(project_slug="hypit")["by_channel"]) == {"slack", "telegram"}
        with store.connect() as conn:
            row = conn.execute("SELECT chat_id, metadata_json, created_at FROM raw_messages WHERE source_type = 'telegram'").fetchone()
            assert row["chat_id"] == ""
            assert row["created_at"] == "2026-12-09T00:00:00Z"
            assert json.loads(row["metadata_json"])["attachments"] == common["attachments"]
            distinct_users = conn.execute("SELECT COUNT(DISTINCT canonical_user_id) FROM raw_messages").fetchone()[0]
            assert distinct_users == 3  # A display name alone cannot merge identities from separate channels.

        for channel in (slack, telegram, other):
            response = owner.post(
                f"/api/project-channels/{channel['id']}/commands", headers=bearer(channel),
                json={"channel_key": "support", "command": "/search Private second project"},
            )
            assert response.status_code == 200, response.text
            reply = response.json()["reply"]
            if channel is other:
                assert "命中 1 条" in reply
            else:
                assert "未搜索到" in reply
        send.assert_not_awaited()
