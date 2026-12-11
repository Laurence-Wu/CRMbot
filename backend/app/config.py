from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PARENT_ROOT = PROJECT_ROOT.parent
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("CRMBOT_DB_PATH", str(DATA_DIR / "crmbot.db")))

# Load project .env first, then fallback to parent workspace .env if present (never override explicit env vars)
for env_candidate in (PROJECT_ROOT / ".env", PARENT_ROOT / ".env"):
    if env_candidate.exists():
        load_dotenv(env_candidate, override=False)


def get_env_agent_01_key() -> str:
    return (
        os.environ.get("AGENT_01_API_KEY")
        or os.environ.get("agent_01")
        or ""
    ).strip()


def get_env_deepseek_key() -> str:
    return (
        get_env_agent_01_key()
        or os.environ.get("DEEPSEEK_API_KEY")
        or os.environ.get("dev_02")
        or os.environ.get("dev_2")
        or ""
    ).strip()


def get_env_llm_base_url() -> str:
    explicit = (
        os.environ.get("AGENT_01_BASE_URL")
        or os.environ.get("DEEPSEEK_BASE_URL")
        or ""
    ).strip()
    if explicit:
        return explicit.rstrip("/")
    if get_env_agent_01_key():
        return "https://api.openai-next.com/v1"
    return "https://api.deepseek.com"


def get_env_llm_model() -> str:
    explicit = (
        os.environ.get("AGENT_01_MODEL")
        or os.environ.get("DEEPSEEK_MODEL")
        or ""
    ).strip()
    if explicit:
        return explicit
    if get_env_agent_01_key():
        return "gpt-4.1-mini"
    return "deepseek-chat"


def get_env_llm_provider() -> str:
    if get_env_agent_01_key():
        return "agent_01"
    return "deepseek"


DEFAULT_SETTINGS: dict[str, Any] = {
    "llm_provider": get_env_llm_provider(),
    "deepseek_api_key": get_env_deepseek_key(),
    "deepseek_base_url": get_env_llm_base_url(),
    "deepseek_model": get_env_llm_model(),
    "llm_fast_model": os.environ.get("CRMBOT_LLM_FAST_MODEL", "").strip(),
    "llm_capable_model": os.environ.get("CRMBOT_LLM_CAPABLE_MODEL", "").strip(),
    "beeper_base_url": os.environ.get("BEEPER_BASE_URL", "http://localhost:23373").rstrip("/"),
    "beeper_access_token": os.environ.get("BEEPER_ACCESS_TOKEN", "").strip(),
    "beeper_demo_chat_id": os.environ.get("BEEPER_DEMO_CHAT_ID", "").strip(),
    "beeper_github_feed_chat_id": os.environ.get("BEEPER_GITHUB_FEED_CHAT_ID", "").strip(),
    "beeper_github_auto_push": os.environ.get("BEEPER_GITHUB_AUTO_PUSH", "false").strip(),
    "github_token": os.environ.get("GITHUB_TOKEN", "").strip(),
    "x_bearer_token": os.environ.get("X_BEARER_TOKEN", "").strip(),
    "discord_bot_token": os.environ.get("DISCORD_BOT_TOKEN", "").strip(),
    "reddit_client_id": os.environ.get("REDDIT_CLIENT_ID", "").strip(),
    "reddit_client_secret": os.environ.get("REDDIT_CLIENT_SECRET", "").strip(),
    "reddit_user_agent": os.environ.get("REDDIT_USER_AGENT", "SignalFirstBot/1.0 (hypit-monitor)"),
    "snooze_mention_threshold": "2",
    "snooze_channel_threshold": "2",
    "promotion_gate_threshold": "2",
    "current_version_focus": "hypit v0.9 — SVML parser stability, Windows worker runtime, caption/audio pipeline",
    "backend_port": os.environ.get("BACKEND_PORT", "8765"),
    "frontend_url": os.environ.get("FRONTEND_URL", "http://localhost:5173").rstrip("/"),
}
