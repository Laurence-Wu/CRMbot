from __future__ import annotations

import asyncio
import json

import httpx

from app.config import DEFAULT_SETTINGS
from test_api import _make_agent_daemon


FAST = "gpt-4.1-mini"
CAPABLE = "gpt-4.1"


def _llm(tmp_path, monkeypatch):
    monkeypatch.setitem(DEFAULT_SETTINGS, "llm_fast_model", "")
    monkeypatch.setitem(DEFAULT_SETTINGS, "llm_capable_model", "")
    llm = _make_agent_daemon(tmp_path).engine.llm
    llm.db.set_setting("deepseek_api_key", "fixture-key")
    llm.db.set_setting("deepseek_base_url", "https://api.openai-next.com/v1")
    llm.db.set_setting("deepseek_model", FAST)
    return llm


def test_interactive_model_selection_covers_chinese_and_english(tmp_path, monkeypatch):
    llm = _llm(tmp_path, monkeypatch)
    assert llm.get_routing_models() == (FAST, CAPABLE)
    for prompt in (
        "/help", "列出项目来源", "List the open PRs.", "What did Alex say?", "Show GitHub and Discord status.",
    ):
        assert llm.model_for_message(prompt) == FAST
    for prompt in (
        "Compare the releases.", "Diagnose the stream failure.", "What needs attention first?",
        "排查 WebSocket 断开的根因", "对比 GitHub 和 Discord 的反馈，确定优先级",
        "1. Inventory inputs\n2. Show output\n3. Propose checks",
        "Please process this detailed request " * 20,
    ):
        assert llm.model_for_message(prompt) == CAPABLE

    llm.db.set_setting("deepseek_base_url", "https://unknown-provider.local/v1")
    assert llm.get_routing_models() == (FAST, FAST)
    llm.db.set_setting("llm_fast_model", "local-fast")
    llm.db.set_setting("llm_capable_model", "local-strong")
    assert llm.get_routing_models() == ("local-fast", "local-strong")
    assert llm.get_config() == ("fixture-key", "https://unknown-provider.local/v1", FAST)
    assert llm.model_for_message("列出来源") == "local-fast"
    assert llm.model_for_message("诊断失败") == "local-strong"


def test_wired_routing_respects_background_budget_and_does_not_retry_failed_requests(tmp_path, monkeypatch):
    llm = _llm(tmp_path, monkeypatch)
    captured = []

    def respond(request):
        assert request.url.host == "api.openai-next.com"
        payload = json.loads(request.content)
        captured.append(payload)
        if payload["messages"][-1]["content"] == "Short request that fails":
            return httpx.Response(429, json={"error": "rate limited"})
        if payload.get("stream"):
            chunk = json.dumps({"choices": [{"delta": {"content": "Stream fixture"}}]})
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        message = json.dumps({"fixture": True}) if payload.get("response_format") else "Fixture response"
        return httpx.Response(200, json={"choices": [{"message": {"content": message}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))

    async def run():
        assert await llm.chat_agent_reply("System", "List projects", context_text="Extra data " * 400) == "Fixture response"
        assert await llm.chat_agent_reply("System", "Compare GitHub and Discord failure patterns") == "Fixture response"
        assert [event async for event in llm.stream_agent_reply("System", "列出项目", enable_cot=False)] == [
            {"type": "content_delta", "text": "Stream fixture"},
        ]
        assert [event async for event in llm.stream_agent_reply("System", "排查重复投递的根因", enable_cot=False)] == [
            {"type": "content_delta", "text": "Stream fixture"},
        ]
        assert await llm.chat_text("Draft assist", "Compare the wording") == "Fixture response"
        assert await llm.chat_json("Background triage", "Debugging issue") == {"fixture": True}
        assert await llm.chat_agent_reply("System", "Short request that fails") is None
        assert llm.last_error.startswith("HTTP 429")

    asyncio.run(run())
    assert [call["model"] for call in captured] == [FAST, CAPABLE, FAST, CAPABLE, FAST, FAST, FAST]
