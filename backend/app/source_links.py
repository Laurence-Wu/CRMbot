from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from .config import DEFAULT_SETTINGS
from .projects import infer_link

_REPO_ITEM = re.compile(r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)#(pr|issue)-([1-9]\d*)\Z")
_LOCAL_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_BACKEND_PORT = str(DEFAULT_SETTINGS["backend_port"])
if not re.fullmatch(r"[0-9]{1,5}", _BACKEND_PORT) or not 0 < int(_BACKEND_PORT) <= 65535:
    _BACKEND_PORT = "8765"
LOCAL_API_ORIGIN = f"http://127.0.0.1:{_BACKEND_PORT}"


def safe_http_url(url: str) -> bool:
    if not url or any(c.isspace() or ord(c) < 32 or c in '<>\\' for c in url):
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.scheme in ("https", "http") and parts.hostname and parts.username is None)
    except ValueError:
        return False


def native_message_ref(row: Mapping[str, Any]) -> tuple[str, str] | None:
    chat_id = row.get("chat_id") or ""
    if not chat_id or row.get("is_sandbox") or row.get("source_type") not in ("discord", "x"):
        return None
    prefix = f"beeper_{chat_id}_"
    external_id = row.get("external_id") or ""
    if external_id.startswith(prefix) and len(external_id) > len(prefix):
        return chat_id, external_id[len(prefix):]
    return None


def signal_source_url(signal: Mapping[str, Any]) -> str:
    row = dict(signal)
    if row.get("is_sandbox"):
        return ""
    url = str(row.get("url") or "")
    if safe_http_url(url):
        try:
            return infer_link(url).url
        except ValueError:
            pass

    source = row.get("source_type")
    if source in {"github_pr", "github_issue"}:
        match = _REPO_ITEM.fullmatch(str(row.get("external_id") or ""))
        if match and source == f"github_{match[2]}":
            item = "pull" if source == "github_pr" else "issues"
            return f"https://github.com/{match[1]}/{item}/{match[3]}"
    project, signal_id = row.get("project_slug") or "", row.get("id")
    if native_message_ref(row) and _LOCAL_PROJECT.fullmatch(project) and type(signal_id) is int and 0 < signal_id <= 2**63 - 1:
        return f"{LOCAL_API_ORIGIN}/open/source/{project}/{signal_id}"
    return ""


def format_source_link(signal: Mapping[str, Any], label: str = "查看原文") -> str:
    url = signal_source_url(signal)
    if not url:
        return ""
    label = " ".join(label.split()).replace("\\", "\\\\").replace("[", r"\[").replace("]", r"\]")
    destination = quote(url, safe=":/?#[]@!$&'*+,;=%-._~")
    return f"[{label}]({destination})"
