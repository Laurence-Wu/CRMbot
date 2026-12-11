from fastapi.testclient import TestClient

from app.connectors.beeper import BeeperConnector
from app.db import Database
from app.main import create_app


def _project_client(tmp_path, monkeypatch):
    db = Database(tmp_path / "project-workflow.sqlite")
    db.set_setting("deepseek_api_key", "")
    rooms = {}

    async def ensure_room(_connector, *, title, setting_key, existing_chat_id=None, **options):
        assert options.get("reuse_named_room") is False
        assert options.get("tag", "").startswith("u.")
        room_id = existing_chat_id or f"!{setting_key}:beeper.local"
        created = room_id not in rooms
        rooms.setdefault(room_id, {
            "id": room_id, "network": "Beeper", "accountID": "matrix", "title": title, "imgURL": options.get("avatar_path"),
        })
        return {"ok": True, "chat_id": room_id, "created": created}

    async def get_chat(_connector, chat_id):
        return rooms.get(chat_id)

    async def get_messages(_connector, _chat_id, **_kwargs):
        return []

    monkeypatch.setattr(BeeperConnector, "ensure_dedicated_room", ensure_room)
    monkeypatch.setattr(BeeperConnector, "get_chat", get_chat)
    monkeypatch.setattr(BeeperConnector, "fetch_chat_messages", get_messages)
    return TestClient(create_app(db)), db, rooms


def test_project_api_provisions_idempotent_bots_and_scoped_links(tmp_path, monkeypatch):
    client, db, rooms = _project_client(tmp_path, monkeypatch)
    first = client.post("/api/projects", json={"slug": "releases", "name": "Releases"})
    assert first.status_code < 300
    data = first.json()
    command_id = data["project"]["demo_chat_id"]
    assert data["ok"] and data["project"]["bot_id"] == "releases"
    assert data["rooms_setup"]["ok"] and command_id and not data["project"]["github_feed_chat_id"]
    assert data["rooms_setup"]["room"]["chat_id"] == command_id
    assert data["rooms_setup"]["github_feed_room"]["chat_id"] == command_id
    assert db.get_active_project_group()["slug"] == "hypit"

    retry = client.post("/api/projects", json={"slug": "RELEASES", "name": "Retry payload"}).json()
    assert retry["project"]["demo_chat_id"] == command_id
    assert not retry["project"]["github_feed_chat_id"]
    assert retry["project"]["name"] == "Releases"
    assert set(rooms) == {command_id}

    second = client.post("/api/projects", json={"slug": "community", "setup_beeper_rooms": False})
    assert second.status_code < 300
    assert second.json()["project"]["bot_id"] == "community"
    assert not second.json()["project"]["demo_chat_id"]
    for slug in ("releases", "community"):
        added = client.post(f"/api/projects/{slug}/links", json={"url": "https://github.com/example/core"})
        assert added.status_code < 300
    left = client.get("/api/projects/releases/links").json()["links"][0]
    right = client.get("/api/projects/community/links").json()["links"][0]
    assert left["url"] == right["url"] and left["source_id"] != right["source_id"]
    assert client.get("/api/projects/releases").json()["bot_id"] == "releases"
    assert client.delete(f"/api/projects/releases/links/{right['id']}").status_code == 404
    assert client.delete(f"/api/projects/releases/links/{left['id']}").status_code < 300
    assert client.get("/api/projects/releases/links").json()["links"] == []
    assert client.get("/api/projects/community/links").json()["links"] == [right]


def test_project_platform_access_separates_readable_channels_from_invite_metadata(tmp_path, monkeypatch):
    client, db, _ = _project_client(tmp_path, monkeypatch)
    db.create_project_group(slug="reader", name="Reader", activate=False)
    db.create_project_group(slug="guest", name="Guest", activate=False)
    db.set_setting("beeper_access_token", "local-fixture-token")
    db.set_setting("discord_bot_token", "discord-fixture-token")
    guild_id, welcome_id = "100000000000000001", "100000000000000002"
    for slug in ("reader", "guest"):
        db.upsert_monitored_source(slug, "discord_server", guild_id, "Community", metadata={
            "guild_name": "Community", "sync_mode": "metadata_and_beeper", "scanned_channels": 1,
            "welcome_channel": "welcome", "welcome_channel_id": welcome_id,
        })
    db.upsert_monitored_source("reader", "beeper_discord", "!general:local", "General", metadata={
        "guild_id": guild_id, "guild_name": "Community",
        "readable_channels": [{"id": "!general:local", "name": "#💬｜general"}],
    })
    db.upsert_monitored_source("reader", "reddit_subreddit", "r/reader", "Reddit")
    with db.connect() as conn:
        conn.execute("UPDATE monitored_sources SET last_synced_at='2026-12-01T12:00:00Z' WHERE project_slug IN ('reader','guest')")
    response = client.post("/api/projects/reader/links", json={"url": "https://t.me/project_reader", "monitor": False})
    response.raise_for_status()

    def access(slug):
        response = client.get(f"/api/projects/{slug}").raise_for_status()
        assert "fixture-token" not in response.text
        return {row["platform"]: row for row in response.json()["platform_access"]}

    reader = access("reader")
    assert reader["discord"]["status"] == "readable"
    assert [(c["name"], c["server"], c["status"]) for c in reader["discord"]["channels"]] == [
        ("#💬｜general", "Community", "readable"),
    ]
    assert reader["reddit"]["status"] == "pending"
    assert reader["telegram"]["status"] == "reference"
    guest = access("guest")
    assert guest["discord"]["status"] == "pending"
    assert guest["discord"]["channels"] == [{
        "name": "#welcome", "server": "Community", "status": "reference", "detail": "邀请频道",
        "url": f"https://discord.com/channels/{guild_id}/{welcome_id}",
    }]
    assert "reddit" not in guest

    db.set_setting("beeper_access_token", "")
    assert access("reader")["discord"]["status"] == "pending"


def test_native_project_commands_link_content_to_only_the_current_bot(tmp_path, monkeypatch):
    client, db, rooms = _project_client(tmp_path, monkeypatch)

    def command(message, slug="hypit"):
        response = client.post("/api/agent/command", json={"project_slug": slug, "message": message})
        assert response.status_code == 200
        return response.json()["reply"]

    assert "Studio Space" in command("/project create studio Studio Space")
    studio = db.get_project_group("studio")
    assert studio and studio["name"] == "Studio Space" and studio["demo_chat_id"] in rooms
    assert not studio["github_feed_chat_id"] and len(rooms) == 1

    url = "https://docs.google.com/document/d/studio-roadmap/edit"
    assert url in command(f"/link {url} Studio Roadmap", "studio")
    assert "Studio Roadmap" in command("/links", "studio")
    assert url not in command("/links")
    assert "studio" in command("/projects")
    with db.connect() as conn:
        link_id, = conn.execute("SELECT id FROM project_links WHERE project_slug = ?", ("studio",)).fetchone()
    command(f"/unlink {link_id}", "studio")
    assert url not in command("/links", "studio")


def test_repeat_setup_keeps_active_room_and_preserves_old_github_history(tmp_path, monkeypatch):
    client, db, rooms = _project_client(tmp_path, monkeypatch)
    active_id, historical_id = "!active:beeper.local", "!historical:beeper.local"
    db.update_project_group_rooms("hypit", demo_chat_id=active_id, github_feed_chat_id=historical_id)
    rooms[active_id] = {"id": active_id, "network": "Beeper", "title": "Hypit", "imgURL": "existing.png"}

    ready = client.post("/api/projects/hypit/beeper").json()
    assert ready["ok"] and ready["room"]["chat_id"] == active_id
    assert ready["legacy_github_feed_chat_id"] == historical_id
    assert set(rooms) == {active_id}

    rooms.clear()
    unavailable = client.post("/api/projects/hypit/beeper").json()
    assert not unavailable["ok"] and rooms == {}
    group = db.get_project_group("hypit")
    assert (group["demo_chat_id"], group["github_feed_chat_id"]) == (active_id, historical_id)


def test_workspace_buttons_open_one_room_and_only_its_own_activity(tmp_path, monkeypatch):
    client, db, rooms = _project_client(tmp_path, monkeypatch)
    opened = []

    async def focus(_connector, chat_id, **_kwargs):
        opened.append(chat_id)
        return {"ok": True}

    monkeypatch.setattr(BeeperConnector, "focus_chat", focus)
    assert client.post("/api/projects", json={"slug": "invalid", "first_source_url": "bad"}).status_code == 400
    assert db.get_project_group("invalid") is None

    created = client.post("/api/projects", json={
        "slug": "workspace", "name": "Workspace", "first_source_url": "https://github.com/example/portal",
    }).json()
    room_id = created["project"]["demo_chat_id"]
    assert set(rooms) == {room_id}
    assert created["project"]["links"][0]["monitoring"]
    assert client.post("/api/projects/workspace/focus").json()["chat_id"] == room_id
    assert opened == [room_id]
    assert client.patch("/api/projects/workspace/notifications", json={"enabled": True}).json()["enabled"]

    with db.connect() as conn:
        activity_id = conn.execute(
            """INSERT INTO raw_messages (
                project_slug, source_type, external_id, channel_name, url, author_handle, author_display,
                title, original_content, sanitized_content, created_at, ingested_at)
               VALUES ('workspace', 'github_issue', 'example/portal#1', 'GitHub', 'https://github.com/example/portal/issues/1',
                       'tester', 'Tester', 'A real issue', '', '', '2025-01-01', '2025-01-01')"""
        ).lastrowid
    workspace = client.get("/api/projects/workspace?include_activity=true").json()
    assert workspace["notifications_enabled"] is True
    assert [(r["id"], r["platform"], r["can_open"]) for r in workspace["activity"]] == [(activity_id, "github", True)]
    assert client.get("/api/projects/hypit?include_activity=true").json()["activity"] == []
    assert client.post(f"/api/projects/hypit/activity/{activity_id}/open").status_code == 404
    opened_item = client.post(f"/api/projects/workspace/activity/{activity_id}/open").json()
    assert opened_item["url"] == "https://github.com/example/portal/issues/1"
