from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.connectors import x_conn
from test_api import _make_agent_daemon


def _public_profile_packet(result):
    payload = {"data": {"user_result_by_screen_name": {"result": result}}}
    return f'<script>queue.push({{value:{json.dumps(json.dumps(payload))}}})</script>'


def _timeline_entry(status_id, timestamp, text, *, note=None):
    tweet = {"rest_id": status_id, "details": {"created_at_ms": timestamp, "full_text": text}}
    if note:
        tweet["note_tweet"] = {"note_tweet_results": {"result": {"text": note}}}
    return {"content": {"content": {"tweet_results": {"result": tweet}}}}


def _public_timeline(profile_id, entries):
    return _public_profile_packet({"id": profile_id, "profile_user_originals_timeline": {
        "timeline": {"instructions": entries},
    }})


def test_x_public_profile_reads_only_requested_account_and_keeps_canonical_ids(monkeypatch):
    settings = Mock()
    settings.get_setting.return_value = ""
    pinned = _timeline_entry("11", 1_760_000_000_000, "Pinned update")
    latest = _timeline_entry("12", 1_760_000_100_000, "Short", note="Full update &amp; details\n第二行")
    html = _public_profile_packet({"id": "user-12", "core": {"screen_name": "HypitAI", "name": "Hypit"},
                                   "relationship_counts": {"followers": 5}, "tweet_counts": {"tweets": 2}})
    html += _public_timeline("user-12", [
        {"__typename": "TimelinePinEntry", "entry": pinned},
        {"__typename": "TimelineAddEntries", "entries": [pinned, latest]},
    ])
    html += _public_timeline("other-user", [{"entries": [_timeline_entry("13", 1_761_000_000_000, "Unrelated")]}])
    requested = []

    def serve(request):
        requested.append(str(request.url))
        return httpx.Response(200, text=html)

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(x_conn.httpx, "AsyncClient", lambda **kwargs: client_cls(transport=httpx.MockTransport(serve), **kwargs))
    result = asyncio.run(x_conn.XPublicConnector(settings).fetch_handle_bundle("@hypitai"))

    assert requested == ["https://x.com/hypitai"]
    assert (result["via"], result["profile"]["display_name"], result["profile"]["followers"]) == ("x_public_web", "Hypit", 5)
    assert [post["external_id"] for post in result["posts"]] == ["x_hypitai_12", "x_hypitai_11"]
    assert [post["url"] for post in result["posts"]] == ["https://x.com/hypitai/status/12", "https://x.com/hypitai/status/11"]
    assert result["posts"][0]["content"] == "Full update & details\n第二行"
    assert result["posts"][0]["created_at"] == "2025-10-09T08:55:00Z"
    assert result["posts"][1]["metadata"]["is_pinned"] is True


def test_x_unreadable_public_sources_report_failure(monkeypatch):
    settings = Mock()
    settings.get_setting.return_value = ""
    requested = []

    def serve(request):
        requested.append(request.url.host)
        return httpx.Response(200, text="Something went wrong. Try again.")

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(x_conn.httpx, "AsyncClient", lambda **kwargs: client_cls(transport=httpx.MockTransport(serve), **kwargs))
    with pytest.raises(RuntimeError, match="@hypitai"):
        asyncio.run(x_conn.XPublicConnector(settings).fetch_handle_bundle("hypitai"))
    assert requested == ["x.com", "r.jina.ai"]


def test_hypit_sync_reads_explicit_discord_and_ignores_unrelated_x_dms(tmp_path, monkeypatch):
    engine = _make_agent_daemon(tmp_path).engine
    explicit = "!general:bridge.local"
    bound = engine.db.upsert_monitored_source("hypit", "beeper_discord", explicit, "general")
    with engine.db.connect() as conn:
        conn.execute("UPDATE monitored_sources SET enabled = 0 WHERE project_slug = 'hypit' AND source_type NOT IN (?, ?, ?)",
                     ("beeper_discord", "beeper_x", "discord_server"))
    discover = AsyncMock(return_value={"authenticated": True, "items": [
        {"channel": "x", "identifier": "!personal:bridge.local", "display_name": "Personal conversation"},
        {"channel": "discord", "identifier": explicit, "display_name": "general", "description": "Hypit General"},
    ]})
    fetch = AsyncMock(return_value=[
        {"id": "live", "text": "I have feedback about the Hypit next release."},
        {"id": "pending", "text": "pending", "isPending": True},
        {"id": "deleted", "text": "deleted", "isDeleted": True},
        {"text": "missing ID"},
    ])
    get_chat = AsyncMock(return_value={"network": "Discord", "title": "general"})
    ingest = AsyncMock(return_value={"inserted": True})
    monkeypatch.setattr(engine.beeper, "discover_chats", discover)
    monkeypatch.setattr(engine.beeper, "get_chat", get_chat)
    monkeypatch.setattr(engine.beeper, "fetch_chat_messages", fetch)
    monkeypatch.setattr(engine.discord, "fetch_server_bundle", AsyncMock(return_value={"ok": False, "note": "Missing permission"}))
    monkeypatch.setattr(engine, "ingest_message", ingest)

    result = asyncio.run(engine.sync_monitored_sources(project_slug="hypit", push_github_feed=False))

    discover.assert_awaited_once_with(query="hypit")
    get_chat.assert_awaited_once_with(explicit)
    fetch.assert_awaited_once_with(explicit, limit=25, require_read=True)
    assert ingest.await_count == 1
    message = ingest.await_args.args[0]
    assert (message["source_type"], message["external_id"], message["channel_name"]) == ("discord", f"beeper_{explicit}_live", "general")
    assert ingest.await_args.kwargs == {"is_sandbox": False, "project_slug": "hypit"}
    assert result["inserted"] == 1
    assert result["platforms"] == {"discord": {"fetched": 1, "inserted": 1}, "x": {"fetched": 0, "inserted": 0}}
    assert [error["error"] for error in result["errors"]] == ["Missing permission"]
    with engine.db.connect() as conn:
        sources = conn.execute("SELECT id, source_type, last_synced_at FROM monitored_sources WHERE project_slug = 'hypit'").fetchall()
    assert next(s for s in sources if s["id"] == bound["id"])["last_synced_at"]
    assert not next(s for s in sources if s["source_type"] == "discord_server")["last_synced_at"]


def test_reddit_sync_keeps_comments_once_and_reports_limited_coverage(tmp_path, monkeypatch):
    engine = _make_agent_daemon(tmp_path).engine
    engine.db.create_project_group(slug="orchid", name="Orchid")
    subreddit = engine.db.upsert_monitored_source("orchid", "reddit_subreddit", "r/orchid", "Orchid")
    keyword = engine.db.upsert_monitored_source("orchid", "reddit_keyword", "orchid", "Orchid")
    parent_url = "https://www.reddit.com/r/orchid/comments/p12/export_issue/"
    post = {
        "source_type": "reddit", "external_id": "reddit_p12", "url": parent_url,
        "title": "Export fails", "content": "Export fails.", "author_handle": "u/poster",
    }
    comment = {
        "source_type": "reddit", "external_id": "reddit_c24", "url": f"{parent_url}c24/",
        "title": "Export fails when I use a preset", "content": "Export fails when I use a preset.",
        "author_handle": "u/tester", "metadata": {"is_comment": True, "parent_url": parent_url},
    }
    read_subreddit = AsyncMock(return_value=[post])
    read_keyword = AsyncMock(return_value=[post])
    read_comments = AsyncMock(return_value={"status": "partial", "comments": [comment]})
    monkeypatch.setattr(engine.reddit, "fetch_subreddit_posts", read_subreddit)
    monkeypatch.setattr(engine.reddit, "fetch_keyword_posts", read_keyword)
    monkeypatch.setattr(engine.reddit, "fetch_post_comments", read_comments)
    monkeypatch.setattr(engine, "triage_message", AsyncMock(return_value={
        "pool": "signal", "reason": "Reported export error", "method": "rules", "is_borderline": False,
    }))

    result = asyncio.run(engine.sync_monitored_sources(project_slug="orchid", push_github_feed=False))

    assert read_comments.await_count == 2
    for request in read_comments.await_args_list:
        assert request.args == ([post],) and request.kwargs == {"limit": 20}
    assert result["inserted"] == 2 and result["errors"] == []
    with engine.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM raw_messages WHERE project_slug = 'orchid'").fetchone()[0] == 2
        for source in (subreddit, keyword):
            row = conn.execute("SELECT metadata_json FROM monitored_sources WHERE id = ?", (source["id"],)).fetchone()
            assert json.loads(row["metadata_json"]) == {"comment_fetch_status": "partial", "comment_fetch_count": 1}
    feedback = engine.list_product_feedback("orchid", platform="reddit")
    assert not feedback["reports"]
    assert len(feedback["comments"]) == 1 and feedback["comments"][0]["parent_url"] == parent_url
