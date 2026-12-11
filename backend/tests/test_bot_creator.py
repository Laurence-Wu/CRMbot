from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from app import bot_creator


def _mock_api(monkeypatch, handler):
    factory = httpx.AsyncClient
    monkeypatch.setattr(bot_creator.httpx, "AsyncClient", lambda **kwargs: factory(
        **kwargs, transport=httpx.MockTransport(handler),
    ))
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GITHUB_TOKEN", "BOT_CREATOR_GEMINI_MODEL"):
        monkeypatch.delenv(key, raising=False)


def _readme(text: str) -> httpx.Response:
    data = text.encode()
    return httpx.Response(200, json={
        "encoding": "base64", "content": base64.b64encode(data).decode(), "size": len(data),
        "html_url": "https://github.com/example/project/blob/main/README.md",
    })


def test_public_sources_have_verifiable_provenance_without_a_gemini_key(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        if request.url.path == "/repos/example/project":
            return httpx.Response(200, json={
                "full_name": "example/project", "private": False, "homepage": "https://project.example.org/",
            })
        assert request.url.path == "/repos/example/project/readme"
        return _readme("""[Discord](https://discord.gg/example)
[Twitter](https://twitter.com/example)
<https://x.com/example>
<https://x.com/example/status/1234>
<https://www.reddit.com/r/example/>
<https://t.me/example>
<https://discord.gg/hidden?token=private>
<https://random.example.org/>""")

    _mock_api(monkeypatch, handler)
    result = asyncio.run(bot_creator.discover_project_sources("https://github.com/example/project"))
    assert result["used_gemini"] is False
    assert "Connect Gemini" in result["note"]
    assert {source["url"] for source in result["sources"]} == {
        "https://github.com/example/project", "https://project.example.org/", "https://discord.gg/example",
        "https://x.com/example", "https://www.reddit.com/r/example", "https://t.me/example",
    }
    telegram = next(item for item in result["sources"] if item["platform"] == "telegram")
    assert telegram["monitorable"] is False
    assert telegram["evidence_url"] == "https://github.com/example/project/blob/main/README.md"


def test_neon_can_rank_only_discovered_candidate_ids(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            if request.url.path == "/search/repositories":
                assert request.url.params["q"] == "project in:name,description is:public fork:false"
                return httpx.Response(200, json={"items": [
                    {"full_name": "example/hidden", "private": True},
                    {"full_name": "example/project", "private": False},
                ]})
            assert request.url.path == "/repos/example/project/readme"
            return _readme("[Project community](https://discord.gg/example)")
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path == "/v1beta/interactions"
        assert request.headers["x-goog-api-key"] == "user-entered-key"
        assert request.headers["api-revision"] == "2026-05-20"
        payload = json.loads(request.content)
        assert payload["model"] == "gemini-4-neon" and payload["store"] is False
        assert "tools" not in payload
        assert "https://discord.gg/example" not in payload["input"]
        return httpx.Response(200, json={"status": "completed", "steps": [{
            "type": "model_output", "content": [{"type": "text", "text": json.dumps({
                "ranked_ids": ["s2", "s2", "s3", "https://invented.example", "s1"],
            })}],
        }]})

    _mock_api(monkeypatch, handler)
    result = asyncio.run(bot_creator.discover_project_sources("project", api_key="user-entered-key"))
    assert result["used_gemini"] is True
    assert [source["url"] for source in result["sources"]] == ["https://discord.gg/example", "https://github.com/example/project"]
    assert not bot_creator.gemini_configured()


def test_gemini_failure_keeps_public_sources_and_disallowed_query_never_fetches(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/repos/example/project":
            return httpx.Response(200, json={"full_name": "example/project", "private": False})
        if request.url.path.endswith("/readme"):
            return httpx.Response(404)
        return httpx.Response(503, json={"error": {"message": "Internal response must not be exposed"}})

    _mock_api(monkeypatch, handler)
    monkeypatch.setenv("GOOGLE_API_KEY", "provider-key")
    assert bot_creator.gemini_configured()
    with pytest.raises(bot_creator.BotCreatorError):
        asyncio.run(bot_creator.discover_project_sources("https://localhost/admin"))
    assert not calls
    result = asyncio.run(bot_creator.discover_project_sources("example/project"))
    assert len(result["sources"]) == 1 and result["used_gemini"] is False
    assert "Gemini could not rank" in result["note"]
    assert "Internal response" not in result["note"]
