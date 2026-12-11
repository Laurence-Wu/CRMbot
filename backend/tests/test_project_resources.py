import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.db import Database, utcnow_iso
from app.projects import ProjectNotFound, ProjectService, infer_link


def test_project_creation_reuses_the_same_bot_without_replacing_settings(tmp_path):
    db = Database(tmp_path / "projects.sqlite")
    service = ProjectService(db)

    original = service.create_project("Community-Hub", "Community Hub", description="Founder workspace")
    db.update_project_group("community-hub", matrix_access_token="sensitive-matrix-token")
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO project_channel_bindings(project_slug,platform,channel_key,label,token_hash,created_at)
               VALUES (?,?,?,?,?,?)""",
            ("community-hub", "telegram", "chat:42", "Support", "sensitive-binding-token-hash", utcnow_iso()),
        )
    repeated = service.create_project("community-hub", "Temporary retry", activate=True)

    assert original["slug"] == original["bot_id"] == repeated["bot_id"] == "community-hub"
    assert repeated["name"] == "Community Hub"
    assert repeated["description"] == "Founder workspace"
    assert repeated["is_active"]
    assert repeated["platforms"] == ["telegram"]
    assert repeated["channels"][0]["label"] == "Support"
    assert sum(p["bot_id"] == original["bot_id"] for p in service.list_projects()) == 1
    assert "sensitive-matrix-token" not in repr(repeated)
    assert "sensitive-binding-token-hash" not in repr(repeated)
    assert db.get_group_matrix_credentials("community-hub")["access_token"] == "sensitive-matrix-token"
    with pytest.raises(ValueError):
        service.create_project("../community-hub")
    with pytest.raises(ProjectNotFound):
        service.overview("missing")


def test_shared_source_and_reference_lifecycles_are_project_scoped(tmp_path):
    db = Database(tmp_path / "projects.sqlite")
    service = ProjectService(db)
    service.create_project("first")
    service.create_project("second")
    manual = db.upsert_monitored_source("first", "github_repo", "Org/Core", "Core", metadata={"seeded": True})

    first = asyncio.run(service.add_link("first", "https://github.com/ORG/Core.git", label="Release repo"))
    second = asyncio.run(service.add_link("second", "https://github.com/org/core/"))
    repeated = asyncio.run(service.add_link("first", "https://WWW.GITHUB.COM/org/core"))

    assert first["url"] == second["url"] == "https://github.com/org/core"
    assert first["source_id"] == manual["id"] != second["source_id"]
    assert first["id"] == repeated["id"] != second["id"]
    assert repeated["label"] == "Release repo"
    assert repeated["monitoring"]
    assert service.overview("first")["platforms"] == ["github"]
    assert not service.remove_link("first", second["id"])
    assert service.remove_link("first", first["id"])
    assert service.overview("first")["sources"][0]["id"] == manual["id"]
    assert service.list_links("second") == [second]

    with db.connect() as conn:
        conn.execute("DELETE FROM monitored_sources WHERE id = ?", (second["source_id"],))
    assert service.list_links("second")[0]["source_id"] is None
    assert not service.list_links("second")[0]["monitoring"]


def test_assorted_content_references_and_discord_resolution(tmp_path):
    discord = Mock()
    discord.fetch_invite_info = AsyncMock(return_value={
        "guild_id": "1534424077157138452", "guild_name": "Community", "invite_code": "Example",
    })
    service = ProjectService(Database(tmp_path / "projects.sqlite"), discord)
    service.create_project("beta")

    async def link():
        docs = await service.add_link("beta", "https://docs.google.com/document/d/abcd/edit#heading=h.test", label="Roadmap")
        issue = await service.add_link("beta", "https://github.com/org/core/issues/41")
        slack = await service.add_link("beta", "https://workspace.slack.com/archives/channel/p12345")
        reddit = await service.add_link("beta", "https://old.reddit.com/r/CRM/")
        reference = await service.add_link("beta", "https://twitter.com/Example", monitor=False)
        community = await service.add_link("beta", "https://discord.com/invite/Example")
        return docs, issue, slack, reddit, reference, community

    docs, issue, slack, reddit, reference, community = asyncio.run(link())
    assert docs["platform"] == "google_docs" and docs["url"].endswith("#heading=h.test")
    assert issue["platform"] == "github" and not issue["monitoring"]
    assert slack["platform"] == "slack" and not slack["monitoring"]
    assert reddit["source_type"] == "reddit_subreddit" and reddit["source_identifier"] == "r/crm"
    assert reference["platform"] == "x" and not reference["monitoring"]
    assert community["source_type"] == "discord_server" and community["monitoring"]
    discord.fetch_invite_info.assert_awaited_once_with("https://discord.gg/Example")
    assert {item["platform"] for item in service.list_links("beta")} == {"google_docs", "github", "slack", "reddit", "x", "discord"}


@pytest.mark.parametrize("url", [
    "file:///private/notes", "https://user:passwd@example.org/", "https://example.org/?access_token=secret",
    "https://mp.weixin.qq.com/s/story", "https://example.org:bogus/", "https://example.org\\@another.example/",
])
def test_invalid_or_excluded_resource_links(url):
    with pytest.raises(ValueError):
        infer_link(url)
