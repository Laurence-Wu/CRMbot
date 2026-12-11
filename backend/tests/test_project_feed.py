from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from test_api import _make_agent_daemon


ROOM = "!active:beeper.local"
LEGACY = "!legacy:beeper.local"
OTHER = "!other:beeper.local"
NOW = "2026-12-10T01:00:00Z"


def _fixture(tmp_path, monkeypatch):
    daemon = _make_agent_daemon(tmp_path)
    for slug, chat, legacy in (("aster", ROOM, LEGACY), ("birch", OTHER, "")):
        daemon.db.create_project_group(slug=slug, name=slug, activate=False)
        daemon.db.update_project_group_rooms(slug, demo_chat_id=chat, github_feed_chat_id=legacy)
    daemon.db.set_setting("beeper_github_auto_push", "false")
    get_chat = AsyncMock(return_value={"network": "Beeper"})
    monkeypatch.setattr(daemon.beeper, "get_chat", get_chat)
    send = AsyncMock(return_value={"ok": True, "message_id": "$digest"})
    daemon.engine.send_project_message = send
    return daemon, send, get_chat


def _message(kind, key, *, title=None, chat_id="", url=""):
    return {
        "source_type": kind, "external_id": key, "chat_id": chat_id, "title": title or key,
        "url": url, "author_handle": "alex", "author_display": "Alex",
        "created_at": NOW, "content": "Project feedback with a reproducible test case.",
    }


def _stored(engine, slug, item, *, sandbox=False, pool="signal"):
    with engine.db.connect() as conn:
        return conn.execute(
            """
            INSERT INTO raw_messages (
                project_slug, source_type, external_id, channel_name, chat_id, url, author_handle, author_display,
                title, original_content, sanitized_content, triage_pool, is_sandbox, created_at, ingested_at
            ) VALUES (?, ?, ?, 'feedback', ?, ?, ?, ?, ?, ?, 'clean', ?, ?, ?, ?)
            """,
            (slug, item["source_type"], item["external_id"], item["chat_id"], item["url"], item["author_handle"],
             item["author_display"], item["title"], item["content"], pool, sandbox, NOW, NOW),
        ).lastrowid


def test_project_timeline_filters_platform_and_keeps_projects_isolated(tmp_path, monkeypatch):
    daemon, send, _get_chat = _fixture(tmp_path, monkeypatch)
    engine = daemon.engine
    issue = _stored(engine, "aster", _message("github_issue", "issue", url="https://github.com/aster/test/issues/3"))
    github_bridge = _stored(engine, "aster", _message("github", "gateway"))
    chat = "!discord-source:bridge.local"
    native = _stored(engine, "aster", _message("discord", f"beeper_{chat}_events", chat_id=chat, title="<p>Crash 🧩</p>"))
    unsupported = _stored(engine, "aster", _message("reddit", "No link", url="https://user:pass@example.org/"))
    _stored(engine, "aster", _message("x", "Sandbox"), sandbox=True)
    _stored(engine, "aster", _message("x", "Noise"), pool="noise")
    _stored(engine, "birch", _message("discord", "Other project"))

    all_items = engine.list_project_signals("aster")
    assert [row["id"] for row in all_items] == [unsupported, native, github_bridge, issue]
    assert all_items[0]["can_open"] is False and not all_items[0]["url"]
    assert all_items[1]["can_open"] is True and all_items[1]["title"] == "Crash 🧩"
    assert all_items[1]["subtitle"] == "Alex · 2026-12-10" and all_items[1]["state"] == "signal"
    assert [row["id"] for row in engine.list_project_signals("aster", platform="github")] == [github_bridge, issue]
    assert engine.list_project_signals("aster", platform="discord", limit=1) == [all_items[1]]
    send.assert_not_awaited()


def test_project_digest_groups_sources_and_retries_only_undelivered_updates(tmp_path, monkeypatch):
    daemon, send, _get_chat = _fixture(tmp_path, monkeypatch)
    engine = daemon.engine
    daemon.db.upsert_monitored_source("aster", "github_repo", "aster/desktop", "Desktop")
    daemon.db.upsert_monitored_source("aster", "discord_server", "aster-discord", "Desktop feedback")
    pr = _message("github_pr", "aster/desktop#pr-42", title="PR-42")
    issue = _message("github_issue", "aster/desktop#issue-15", title="Export fails")
    feedback_chat = "!desktop-feedback:bridge.local"
    feedback = _message("discord", f"beeper_{feedback_chat}_1561309440748163123", title="Discord crash", chat_id=feedback_chat)
    github = AsyncMock(return_value=[])
    discord = AsyncMock(return_value={"messages": []})
    monkeypatch.setattr(engine.github, "fetch_repo_signals", github)
    monkeypatch.setattr(engine.discord, "fetch_server_bundle", discord)
    monkeypatch.setattr(
        engine, "triage_message",
        AsyncMock(return_value={"pool": "signal", "reason": "Fixture", "method": "rules", "is_borderline": False}),
    )
    _stored(engine, "aster", _message("x", "Old record"))
    _stored(engine, "birch", _message("discord", "Other project"))
    send.side_effect = [
        {"ok": False, "message": "Temporary Beeper failure"},
        {"ok": True, "message_id": "$digest"},
        {"ok": True, "message_id": "$manual"},
    ]

    async def run():
        silent = await engine.sync_monitored_sources(project_slug="aster")
        assert "beeper_project_feed" not in silent
        send.assert_not_awaited()
        engine.set_project_notifications_enabled("aster", enabled=True)
        github.return_value = [pr, issue]
        discord.return_value = {"messages": [feedback]}

        failed = await engine.sync_monitored_sources(project_slug="aster")
        assert failed["inserted"] == 3
        assert not failed["beeper_project_feed"]["ok"]

        retry = await engine.sync_monitored_sources(project_slug="aster")
        assert retry["inserted"] == 0
        assert retry["beeper_project_feed"]["pushed"] == 2
        assert retry["beeper_project_feed"]["chat_id"] == ROOM
        assert retry["beeper_project_feed"] == retry["beeper_github_feed"]

        stable = await engine.sync_monitored_sources(project_slug="aster")
        assert stable["beeper_project_feed"]["pushed"] == 0
        assert send.await_count == 2
        assert send.await_args_list[0] == send.await_args_list[1]
        slug, chat, text = send.await_args.args
        assert (slug, chat) == ("aster", ROOM)
        assert text.startswith("\u200b")
        assert all(value in text for value in ("**GitHub**", "Export fails", "**Discord**", "Discord crash"))
        assert all(value not in text for value in ("PR-42", "Old record", "Other project"))
        issue_line = next(line for line in text.splitlines() if "Export fails" in line)
        group_line = next(line for line in text.splitlines() if "Discord crash" in line)
        with engine.db.connect() as conn:
            feedback_id = conn.execute(
                "SELECT id FROM raw_messages WHERE project_slug = ? AND external_id = ?", ("aster", feedback["external_id"]),
            ).fetchone()[0]
        assert "[查看原文](https://github.com/aster/desktop/issues/15)" in issue_line
        assert f"[查看原文](http://127.0.0.1:8765/open/source/aster/{feedback_id})" in group_line

        manual_prs = await engine.push_github_signals_to_beeper(project_slug="aster")
        assert (manual_prs["pushed"], manual_prs["skipped"]) == (1, 1)

    asyncio.run(run())


def test_legacy_github_delivery_is_preserved_and_new_cards_use_main_room(tmp_path, monkeypatch):
    daemon, send, get_chat = _fixture(tmp_path, monkeypatch)
    engine = daemon.engine
    _stored(engine, "aster", _message("github_issue", "issue-old"))
    _stored(engine, "aster", _message("github_issue", "aster/test#issue-3", title="issue-new"))
    _stored(engine, "aster", _message("github_issue", "sandbox"), sandbox=True)
    _stored(engine, "birch", _message("github_pr", "Other project"))
    with engine.db.connect() as conn:
        conn.execute(
            """INSERT INTO beeper_feed_deliveries (chat_id, feed_type, item_key, beeper_message_id, delivered_at)
               VALUES (?, 'github_feed', 'github_issue:issue-old', '$legacy', ?)""",
            (LEGACY, NOW),
        )

    async def run():
        get_chat.return_value = {"network": "Discord"}
        rejected = await engine.push_github_signals_to_beeper(project_slug="aster")
        assert not rejected["ok"] and rejected["skipped"] == 1
        send.assert_not_awaited()

        get_chat.return_value = {"network": "Beeper"}
        result = await engine.push_github_signals_to_beeper(project_slug="aster")
        assert result["ok"] and (result["pushed"], result["skipped"]) == (1, 1)
        slug, chat, text = send.await_args.args
        assert (slug, chat) == ("aster", ROOM)
        assert text.startswith("\u200b") and "issue-new" in text and "sandbox" not in text
        assert "[查看 Issue](https://github.com/aster/test/issues/3)" in text

        retry = await engine.push_github_signals_to_beeper(project_slug="aster")
        assert (retry["pushed"], retry["skipped"]) == (0, 2)
        assert send.await_count == 1

    asyncio.run(run())
    with engine.db.connect() as conn:
        rows = conn.execute("SELECT chat_id, item_key FROM beeper_feed_deliveries ORDER BY id").fetchall()
        assert [tuple(row) for row in rows] == [(LEGACY, "github_issue:issue-old"), (ROOM, "github_issue:aster/test#issue-3")]
