from __future__ import annotations

import asyncio
from unittest.mock import Mock

import httpx
import pytest

from app.connectors import reddit_conn
from test_api import _make_agent_daemon


def _reddit(settings=None):
    db = Mock()
    values = settings or {}
    db.get_setting.side_effect = lambda key, default: values.get(key, default)
    return reddit_conn.RedditConnector(db)


def _mock_http(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        reddit_conn.httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    )


def _listing(*posts):
    return httpx.Response(200, json={"data": {"children": [{"kind": "t3", "data": post} for post in posts]}})


def _post(post_id, subreddit, **overrides):
    return {
        "id": post_id,
        "subreddit": subreddit,
        "title": "Agent Reach feedback",
        "permalink": f"/r/{subreddit}/comments/{post_id}/agent_reach_feedback/",
        "selftext": "I have a feature request.",
        "author": "example",
        "created_utc": 1_760_000_000,
        "num_comments": 3,
        **overrides,
    }


def test_reddit_discovery_without_oauth_keeps_project_specific_keyword_and_no_live_posts(monkeypatch):
    connector = _reddit()
    client = Mock(side_effect=AssertionError("No Reddit HTTP client should be created without OAuth"))
    monkeypatch.setattr(reddit_conn.httpx, "AsyncClient", client)

    result = asyncio.run(connector.discover("Agent Reach"))

    assert connector.get_status() == {"oauth_configured": False}
    assert result["live_reachable"] is False
    assert "OAuth" in result["note"]
    assert result["subreddits"] == result["live_posts"] == []
    assert [source["identifier"] for source in result["keywords"]] == ["Agent Reach"]
    client.assert_not_called()


def test_reddit_sync_distinguishes_missing_access_from_an_empty_feed(tmp_path):
    engine = _make_agent_daemon(tmp_path).engine
    with engine.db.connect() as conn:
        conn.execute("UPDATE monitored_sources SET enabled = 0")
    source = engine.db.upsert_monitored_source("hypit", "reddit_subreddit", "r/OpenSourceAI", "OpenSourceAI")
    engine.reddit = _reddit()

    result = asyncio.run(engine.sync_monitored_sources(project_slug="hypit", push_github_feed=False))

    assert result["synced_sources"] == []
    assert result["platforms"] == {"reddit": {"fetched": 0, "inserted": 0}}
    assert len(result["errors"]) == 1
    assert result["errors"][0]["source_type"] == "reddit_subreddit"
    assert "OAuth" in result["errors"][0]["error"]
    with engine.db.connect() as conn:
        synced_at = conn.execute("SELECT last_synced_at FROM monitored_sources WHERE id = ?", (source["id"],)).fetchone()
    assert synced_at["last_synced_at"] is None


def test_reddit_scoped_search_uses_oauth_and_only_imports_posts_from_the_selected_community(monkeypatch):
    connector = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.host == "www.reddit.com":
            assert request.url.path == "/api/v1/access_token"
            assert request.content == b"grant_type=client_credentials"
            return httpx.Response(200, json={"access_token": "valid", "expires_in": 3600})
        assert request.url.host == "oauth.reddit.com"
        assert request.headers["Authorization"] == "Bearer valid"
        return _listing(
            _post("one", "OpenSourceAI"),
            _post("two", "OtherSub"),
            _post("three", "OpenSourceAI", selftext="[removed]"),
        )

    _mock_http(monkeypatch, serve)
    keyword = 'subreddit:OpenSourceAI "Agent Reach"'

    async def fetch():
        return await connector.fetch_keyword_posts(keyword), await connector.fetch_subreddit_posts("r/OpenSourceAI")

    keyword_posts, subreddit_posts = asyncio.run(fetch())

    assert [request.url.path for request in requests] == ["/api/v1/access_token", "/r/OpenSourceAI/search", "/r/OpenSourceAI/new"]
    search = requests[1].url.params
    assert (search["q"], search["restrict_sr"], search["sort"], search["type"]) == ('"Agent Reach"', "true", "new", "link")
    assert [item["external_id"] for item in keyword_posts] == ["reddit_one"]
    assert [item["external_id"] for item in subreddit_posts] == ["reddit_one"]
    assert keyword_posts[0]["url"] == "https://www.reddit.com/r/OpenSourceAI/comments/one/agent_reach_feedback/"
    assert keyword_posts[0]["metadata"]["keyword"] == keyword
    assert subreddit_posts[0]["channel_name"] == "r/OpenSourceAI"


def test_reddit_refreshes_rejected_tokens_and_treats_empty_oauth_response_as_success(monkeypatch):
    connector = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    events = []
    tokens = iter(("expired", "current"))

    def serve(request):
        if request.url.path == "/api/v1/access_token":
            events.append("token")
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 3600})
        token = request.headers["Authorization"]
        events.append(token)
        return httpx.Response(401) if token == "Bearer expired" else _listing()

    _mock_http(monkeypatch, serve)

    assert asyncio.run(connector.fetch_keyword_posts("VincentWei1021")) == []
    assert events == ["token", "Bearer expired", "token", "Bearer current"]


@pytest.mark.parametrize("status", (403, 429))
def test_reddit_reports_access_errors_without_anonymous_fallback(monkeypatch, status):
    connector = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    paths = []

    def serve(request):
        paths.append((request.url.host, request.url.path))
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "valid", "expires_in": 3600})
        return httpx.Response(status)

    _mock_http(monkeypatch, serve)

    async def fetch():
        for query in ("Agent Reach", "VincentWei1021"):
            with pytest.raises(reddit_conn.RedditReadError, match=f"HTTP {status}"):
                await connector.fetch_keyword_posts(query)

    asyncio.run(fetch())

    assert paths == [("www.reddit.com", "/api/v1/access_token")] + [("oauth.reddit.com", "/search")] * (1 if status == 429 else 2)


def _comment(comment_id, *, post_id="one", subreddit="OpenSourceAI", **overrides):
    return {"kind": "t1", "data": {
        "id": comment_id,
        "link_id": f"t3_{post_id}",
        "parent_id": f"t3_{post_id}",
        "subreddit": subreddit,
        "body": "The input field does not accept a file path.",
        "author": "tester",
        "permalink": f"/r/{subreddit}/comments/{post_id}/agent_reach_feedback/{comment_id}/",
        "created_utc": 1_760_000_001,
        **overrides,
    }}


def _thread(post, *comments):
    return httpx.Response(200, json=[
        {"data": {"children": [{"kind": "t3", "data": post}]}},
        {"data": {"children": comments}},
    ])


def test_reddit_comments_use_oauth_and_preserve_child_and_root_links(monkeypatch):
    connector = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    root = _post("one", "OpenSourceAI")
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.host == "www.reddit.com":
            assert request.url.path == "/api/v1/access_token"
            return httpx.Response(200, json={"access_token": "valid", "expires_in": 3600})
        assert request.url.host == "oauth.reddit.com"
        assert request.headers["Authorization"] == "Bearer valid"
        assert dict(request.url.params) == {"limit": "8", "depth": "2", "sort": "new", "raw_json": "1"}
        nested = _comment("nested", author="nested_user", parent_id="t1_first", body="I have the same problem.")
        first = _comment("first", replies={"data": {"children": [nested]}})
        return _thread(
            root, first, _comment("elsewhere", post_id="two"), _comment("foreign", subreddit="OtherSub"),
            _comment("deleted", body="[deleted]"), {"kind": "more", "data": {"count": 1}},
        )

    _mock_http(monkeypatch, serve)
    post = connector._message(root, "r/OpenSourceAI")
    result = asyncio.run(connector.fetch_post_comments([
        post, post, {**post, "url": "https://example.test/r/OpenSourceAI/comments/one/"},
    ]))

    assert [request.url.path for request in requests] == ["/api/v1/access_token", "/r/opensourceai/comments/one"]
    assert result["status"] == "partial"
    first, nested = result["comments"]
    assert (first["source_type"], first["external_id"], first["author_handle"]) == ("reddit", "reddit_comment_first", "u/tester")
    assert first["created_at"] == "2025-10-09T08:53:21Z"
    assert first["url"] == post["url"] + "first/"
    assert first["metadata"] == {
        "subreddit": "r/OpenSourceAI",
        "is_comment": True,
        "is_reply": True,
        "parent_url": post["url"],
        "parent_post_id": "one",
        "parent_post_title": post["title"],
    }
    assert (nested["author_handle"], nested["url"]) == ("u/nested_user", post["url"] + "nested/")
    assert nested["metadata"]["parent_comment_id"] == "first"


def test_reddit_comments_require_credentials_and_stop_after_denial(monkeypatch):
    root = _post("one", "OpenSourceAI")
    another = _post("two", "OpenSourceAI")
    posts = [reddit_conn.RedditConnector._message(post, "r/OpenSourceAI") for post in (root, another)]
    denied = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "valid", "expires_in": 3600})
        return httpx.Response(403)

    _mock_http(monkeypatch, serve)
    assert asyncio.run(_reddit().fetch_post_comments(posts)) == {"status": "needs_credentials", "comments": []}
    assert not requests

    result = asyncio.run(denied.fetch_post_comments(posts))
    assert result["status"] == "unavailable" and result["comments"] == [] and "HTTP 403" in result["note"]
    assert [request.url.path for request in requests] == ["/api/v1/access_token", "/r/opensourceai/comments/one"]


def test_reddit_comments_bound_thread_reads_and_reject_mismatched_thread(monkeypatch):
    connector = _reddit({"reddit_client_id": "client", "reddit_client_secret": "secret"})
    roots = {key: _post(key, "OpenSourceAI", num_comments=1) for key in ("one", "two", "three", "four", "five")}
    requests = []

    def serve(request):
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "valid", "expires_in": 3600})
        post_id = request.url.path.rsplit("/", 1)[1]
        requests.append(post_id)
        root = roots["five"] if post_id == "one" else roots[post_id]
        return _thread(root, _comment(f"{post_id}reply", post_id=post_id))

    _mock_http(monkeypatch, serve)
    posts = [connector._message(post, "r/OpenSourceAI") for post in roots.values()]
    result = asyncio.run(connector.fetch_post_comments(posts))

    assert result["status"] == "partial"
    assert requests == ["one", "two", "three", "four"]
    assert [item["external_id"] for item in result["comments"]] == [
        "reddit_comment_tworeply", "reddit_comment_threereply", "reddit_comment_fourreply",
    ]
