from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator

import httpx

from .db import Database
from .sanitizer import sanitize_for_llm

logger = logging.getLogger(__name__)


class DeepSeekClient:
    """OpenAI-compatible LLM client (agent_01 / DeepSeek) with local PII redaction and rule-based fallback."""

    def __init__(self, database: Database):
        self.db = database
        self._last_error: str | None = None

    def get_config(self) -> tuple[str, str, str]:
        settings = self.db.get_all_settings()
        api_key = settings.get("deepseek_api_key", "").strip()
        base_url = settings.get("deepseek_base_url", "https://api.openai-next.com/v1").rstrip("/")
        model = settings.get("deepseek_model", "gpt-4.1-mini").strip() or "gpt-4.1-mini"
        return api_key, base_url, model

    def get_provider_name(self) -> str:
        settings = self.db.get_all_settings()
        provider = (settings.get("llm_provider") or "").strip()
        if provider:
            return provider
        _, base_url, _ = self.get_config()
        if "openai-next" in base_url:
            return "agent_01"
        return "deepseek"

    @staticmethod
    def _build_chat_url(base_url: str) -> str:
        cleaned = (base_url or "").rstrip("/")
        if cleaned.endswith("/chat/completions"):
            return cleaned
        if "openai-next.com" in cleaned and not cleaned.endswith("/v1"):
            return f"{cleaned}/v1/chat/completions"
        return f"{cleaned}/chat/completions"

    @property
    def last_error(self) -> str | None:
        return self._last_error

    async def test_connection(self) -> dict[str, Any]:
        api_key, base_url, model = self.get_config()
        provider = self.get_provider_name()
        if not api_key:
            return {"ok": False, "mode": "rules_fallback", "provider": provider, "error": "未配置 LLM API Key (agent_01 / dev_02)"}
        url = self._build_chat_url(base_url)
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                        "max_tokens": 8,
                    },
                )
            if resp.status_code == 200:
                self._last_error = None
                return {"ok": True, "mode": provider, "provider": provider, "model": model, "base_url": base_url}
            err_text = resp.text[:240]
            self._last_error = f"HTTP {resp.status_code}: {err_text}"
            return {"ok": False, "mode": "rules_fallback", "provider": provider, "error": self._last_error}
        except Exception as exc:
            self._last_error = str(exc)
            return {"ok": False, "mode": "rules_fallback", "provider": provider, "error": str(exc)}

    async def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 800,
    ) -> dict[str, Any] | None:
        api_key, base_url, model = self.get_config()
        if not api_key:
            return None

        safe_system = sanitize_for_llm(system_prompt)
        safe_user = sanitize_for_llm(user_prompt)
        url = self._build_chat_url(base_url)
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": safe_system},
                            {"role": "user", "content": safe_user},
                        ],
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                    },
                )
            if resp.status_code != 200:
                self._last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning("LLM chat_json failed (%s), falling back to rules", self._last_error)
                return None
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            self._last_error = None
            return json.loads(content)
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("LLM chat_json exception (%s), falling back to rules", exc)
            return None

    async def chat_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.35,
        max_tokens: int = 800,
    ) -> str | None:
        api_key, base_url, model = self.get_config()
        if not api_key:
            return None

        safe_system = sanitize_for_llm(system_prompt)
        safe_user = sanitize_for_llm(user_prompt)
        url = self._build_chat_url(base_url)
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": safe_system},
                            {"role": "user", "content": safe_user},
                        ],
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    },
                )
            if resp.status_code != 200:
                self._last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                return None
            data = resp.json()
            self._last_error = None
            return data["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            self._last_error = str(exc)
            return None

    async def chat_agent_reply(
        self,
        system_prompt: str,
        user_message: str,
        context_text: str = "",
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.35,
        max_tokens: int = 700,
    ) -> str | None:
        """Interactive multi-turn agent reply powered by agent_01 / OpenAI-compatible API with sanitized context."""
        api_key, base_url, model = self.get_config()
        if not api_key:
            return None
        safe_system = sanitize_for_llm(system_prompt)
        if context_text.strip():
            safe_system = f"{safe_system}\n\n[Live Project Context]\n{sanitize_for_llm(context_text.strip())}"
        messages: list[dict[str, str]] = [{"role": "system", "content": safe_system}]
        for turn in (history or [])[-6:]:
            role = turn.get("role", "user")
            content = sanitize_for_llm(turn.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": sanitize_for_llm(user_message.strip())})
        url = self._build_chat_url(base_url)
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    },
                )
            if resp.status_code != 200:
                self._last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                return None
            data = resp.json()
            self._last_error = None
            return data["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            self._last_error = str(exc)
            return None

    async def stream_agent_reply(
        self,
        system_prompt: str,
        user_message: str,
        context_text: str = "",
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.35,
        max_tokens: int = 900,
        enable_cot: bool = True,
    ) -> AsyncIterator[dict[str, str]]:
        """Stream CoT reasoning and answer chunks via SSE (`stream=True`).

        Yields dicts:
          - {"type": "thought_delta", "text": "..."}
          - {"type": "content_delta", "text": "..."}
        Supports both native `delta.reasoning_content` and `<thought>...</thought>` tags.
        """
        api_key, base_url, model = self.get_config()
        if not api_key:
            return
        cot_instruction = (
            "\n\n[Reasoning Format]\n"
            "First think briefly inside <thought>...</thought> tags (2-4 concise bullet steps showing what data you checked and your plan), "
            "then immediately write your crisp, actionable final answer outside the tag. Never mention these tag instructions."
            if enable_cot
            else ""
        )
        safe_system = sanitize_for_llm(system_prompt) + cot_instruction
        if context_text.strip():
            safe_system = f"{safe_system}\n\n[Live Project Context]\n{sanitize_for_llm(context_text.strip())}"
        messages: list[dict[str, str]] = [{"role": "system", "content": safe_system}]
        for turn in (history or [])[-6:]:
            role = turn.get("role", "user")
            content = sanitize_for_llm(turn.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": sanitize_for_llm(user_message.strip())})
        url = self._build_chat_url(base_url)

        # Incremental parser for <thought>...</thought> inside content stream
        open_tag = "<thought>"
        close_tag = "</thought>"
        in_thought = False
        saw_thought_close = False
        buf = ""

        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                async with client.stream(
                    "POST",
                    url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "stream": True,
                    },
                ) as resp:
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode("utf-8", errors="ignore")
                        self._last_error = f"HTTP {resp.status_code}: {body[:200]}"
                        return
                    self._last_error = None
                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        reasoning_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if reasoning_piece:
                            yield {"type": "thought_delta", "text": str(reasoning_piece)}
                        piece = delta.get("content") or ""
                        if not piece:
                            continue
                        if not enable_cot:
                            yield {"type": "content_delta", "text": str(piece)}
                            continue

                        buf += str(piece)
                        while buf:
                            if in_thought:
                                idx = buf.find(close_tag)
                                if idx != -1:
                                    if idx > 0:
                                        yield {"type": "thought_delta", "text": buf[:idx]}
                                    buf = buf[idx + len(close_tag):].lstrip("\r\n")
                                    in_thought = False
                                    saw_thought_close = True
                                    continue
                                # Hold back potential partial close tag
                                safe_len = len(buf) - (len(close_tag) - 1)
                                if safe_len > 0:
                                    yield {"type": "thought_delta", "text": buf[:safe_len]}
                                    buf = buf[safe_len:]
                                break
                            else:
                                if not saw_thought_close:
                                    stripped_lead = buf.lstrip()
                                    if stripped_lead.startswith(open_tag):
                                        lead_idx = buf.find(open_tag)
                                        buf = buf[lead_idx + len(open_tag):].lstrip("\r\n")
                                        in_thought = True
                                        continue
                                    if len(stripped_lead) < len(open_tag) and open_tag.startswith(stripped_lead):
                                        # Might still be receiving <thought>
                                        break
                                    saw_thought_close = True
                                yield {"type": "content_delta", "text": buf}
                                buf = ""
                    if buf:
                        yield {"type": "thought_delta" if in_thought else "content_delta", "text": buf}
        except Exception as exc:
            self._last_error = str(exc)
            return
