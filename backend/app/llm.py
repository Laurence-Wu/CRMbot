from __future__ import annotations

import json
import logging
from typing import Any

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
