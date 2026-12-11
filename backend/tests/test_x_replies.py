from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import httpx

from app.connectors import x_conn


def _timeline_post(status_id, author="@comfyui", **metadata):
    return {"author_handle": author, "metadata": {"status_id": status_id, **metadata}}


def _reply(status_id, *, root="120", author="2", parent="120"):
    return {
        "id": status_id,
        "text": "ComfyUI crashes on import.",
        "author_id": author,
        "conversation_id": root,
        "created_at": "2026-12-10T10:00:00Z",
        "referenced_tweets": [{"type": "replied_to", "id": parent}],
    }


def _connect(monkeypatch, serve, *, token="test-token"):
    settings = Mock()
    settings.get_setting.return_value = token
    client_cls = httpx.AsyncClient
    monkeypatch.setattr(x_conn.httpx, "AsyncClient",
                        lambda **kwargs: client_cls(transport=httpx.MockTransport(serve), **kwargs))
    return x_conn.XPublicConnector(settings)


def test_x_recent_search_keeps_correct_thread_author_and_parent(monkeypatch):
    def serve(request):
        assert request.url.host == "api.x.com" and request.url.path == "/2/tweets/search/recent"
        assert request.url.params["query"] == "(conversation_id:120) is:reply -from:comfyui"
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(200, json={
            "data": [_reply("121", parent="126"), _reply("122", root="999"),
                     _reply("123", author="1"), _reply("124", author="3")],
            "includes": {"users": [
                {"id": "1", "username": "ComfyUI"},
                {"id": "2", "username": "UserReport", "name": "User"},
                {"id": "3", "username": "PrivateAccount", "protected": True},
            ]},
            "meta": {"result_count": 4},
        })

    connector = _connect(monkeypatch, serve)
    result = asyncio.run(connector.fetch_post_replies("ComfyUI", [
        _timeline_post("120"), _timeline_post("999", "@other"), _timeline_post("119", conversation_id="120"),
    ]))
    assert result["status"] == "partial"
    assert len(result["replies"]) == 1
    post = result["replies"][0]
    assert (post["author_handle"], post["external_id"], post["url"]) == (
        "@UserReport", "x_userreport_121", "https://x.com/UserReport/status/121",
    )
    assert post["metadata"]["parent_url"] == "https://x.com/comfyui/status/120"
    assert post["metadata"]["in_reply_to_status_id"] == "126"


def test_x_recent_search_surfaces_service_unavailability(monkeypatch):
    connector = _connect(monkeypatch, lambda request: httpx.Response(403))
    result = asyncio.run(connector.fetch_post_replies("comfyui", [_timeline_post("120")]))
    assert result == {"status": "unavailable", "replies": []}


def _embedded_tweet(status_id, author, *, parent=None):
    result = {
        "rest_id": status_id,
        "core": {"user_results": {"result": {"core": {"name": author, "screen_name": author}}}},
        "details": {"created_at_ms": 1_797_000_000_000, "full_text": "ComfyUI crashes on import."},
    }
    if parent:
        result["reply_to_results"] = {"rest_id": parent}
    return {"tweet_results": {"result": result}}


def test_public_reply_sample_recovers_nested_community_replies_without_credentials(monkeypatch):
    thread = {
        "threaded_conversation_with_injections_v2": {"instructions": [{"entries": [
            {"entry_id": "tweet-120", "content": {"content": _embedded_tweet("120", "ComfyUI")}},
            {"entry_id": "conversationthread-120", "content": {"items": [
                {"item": {"content": _embedded_tweet("124", "UserReport", parent="121")}},
                {"item": {"content": _embedded_tweet("122", "ForeignThread", parent="999")}},
                {"item": {"content": _embedded_tweet("121", "ComfyUI", parent="120")}},
            ]}},
            {"entry_id": "promoted-123", "content": {"content": _embedded_tweet("123", "Advertiser", parent="120")}},
        ]}]},
    }
    page = f'<script>queue.push({{value:{json.dumps(json.dumps({"data": thread}))}}})</script>'

    def serve(request):
        assert request.url.host == "x.com" and request.url.path == "/comfyui/status/120"
        assert "Authorization" not in request.headers
        if "public" not in request.url.params:
            return httpx.Response(307, headers={"Location": "/comfyui/status/120?public=1"})
        return httpx.Response(200, text=page)

    connector = _connect(monkeypatch, serve, token="")
    result = asyncio.run(connector.fetch_post_replies("comfyui", [_timeline_post("120")]))
    assert result["status"] == "partial"
    assert len(result["replies"]) == 1
    post = result["replies"][0]
    assert post["url"] == "https://x.com/UserReport/status/124"
    assert post["metadata"]["in_reply_to_status_id"] == "121"
    assert post["metadata"]["parent_url"] == "https://x.com/comfyui/status/120"
