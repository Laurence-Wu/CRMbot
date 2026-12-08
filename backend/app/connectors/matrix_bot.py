from __future__ import annotations

import html
import logging
import re
import time
import uuid
from typing import Any
from urllib.parse import quote

import httpx

from ..db import Database

logger = logging.getLogger(__name__)


def markdown_to_matrix_html(text: str) -> str:
    """Convert lightweight Markdown into Matrix-compatible HTML for clean Beeper rendering."""
    raw = text or ""
    lines = raw.splitlines()
    out_parts: list[str] = []
    in_code_block = False
    in_list = False

    def _close_list() -> None:
        nonlocal in_list
        if in_list:
            out_parts.append("</ul>")
            in_list = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            _close_list()
            if not in_code_block:
                in_code_block = True
                out_parts.append("<pre><code>")
            else:
                in_code_block = False
                out_parts.append("</code></pre>")
            continue
        if in_code_block:
            out_parts.append(html.escape(line) + "\n")
            continue

        if line.startswith("> "):
            _close_list()
            inner = _format_inline_md(html.escape(line[2:]))
            out_parts.append(f"<blockquote>{inner}</blockquote>")
            continue

        if re.match(r"^\s*[-*]\s+", line):
            if not in_list:
                out_parts.append("<ul>")
                in_list = True
            item_txt = re.sub(r"^\s*[-*]\s+", "", line)
            out_parts.append(f"<li>{_format_inline_md(html.escape(item_txt))}</li>")
            continue

        _close_list()
        if out_parts and not out_parts[-1].endswith(("</ul>", "</blockquote>", "</pre>", "<br>")):
            out_parts.append("<br>")
        out_parts.append(_format_inline_md(html.escape(line)))

    _close_list()
    if in_code_block:
        out_parts.append("</code></pre>")
    return "".join(out_parts)


def _format_inline_md(escaped_text: str) -> str:
    code_spans: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_spans)
        code_spans.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{idx}\x00"

    s = re.sub(r"`([^`]+)`", _stash_code, escaped_text)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)
    for idx, snippet in enumerate(code_spans):
        s = s.replace(f"\x00CODE{idx}\x00", snippet)
    return s


class MatrixBotConnector:
    """Per-bot Matrix Client-Server API connector.

    Gives each bot (hypit, agent-reach, vincentwei1021, etc.) its own Matrix
    identity so replies appear on the LEFT side inside Beeper Desktop with
    native typing indicators, own avatar/display name, and live m.replace
    streaming edits.
    """

    def __init__(self, database: Database):
        self.db = database

    def get_credentials(self, project_slug: str) -> dict[str, str]:
        return self.db.get_group_matrix_credentials(project_slug)

    def is_configured(self, project_slug: str) -> bool:
        creds = self.get_credentials(project_slug)
        return bool(creds.get("homeserver") and creds.get("user_id") and creds.get("access_token"))

    def get_bot_user_id(self, project_slug: str) -> str:
        return self.get_credentials(project_slug).get("user_id", "")

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    @staticmethod
    def _txn_id() -> str:
        return f"crmbot-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"

    async def verify_identity(self, project_slug: str) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not (creds["homeserver"] and creds["access_token"]):
            return {"ok": False, "configured": False, "message": "Matrix bot credentials not configured."}
        url = f"{creds['homeserver']}/_matrix/client/v3/account/whoami"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=self._headers(creds["access_token"]))
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "ok": True,
                    "configured": True,
                    "user_id": data.get("user_id") or creds["user_id"],
                    "device_id": data.get("device_id", ""),
                    "homeserver": creds["homeserver"],
                }
            return {
                "ok": False,
                "configured": True,
                "message": f"Matrix whoami failed: HTTP {resp.status_code} {resp.text[:160]}",
            }
        except Exception as exc:
            return {"ok": False, "configured": True, "message": f"Matrix connection error: {exc}"}

    async def set_display_name(self, project_slug: str, displayname: str) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug):
            return {"ok": False, "message": "Matrix bot not configured"}
        uid = quote(creds["user_id"], safe="")
        url = f"{creds['homeserver']}/_matrix/client/v3/profile/{uid}/displayname"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.put(
                    url,
                    headers=self._headers(creds["access_token"]),
                    json={"displayname": displayname},
                )
            return {"ok": resp.status_code in (200, 204), "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def upload_media(
        self, project_slug: str, image_path: str | Any, content_type: str = "image/png"
    ) -> dict[str, Any]:
        """Upload a local avatar image to the bot's Matrix homeserver media repo."""
        from pathlib import Path

        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug):
            return {"ok": False, "message": "Matrix bot not configured"}
        p = Path(image_path)
        if not p.exists():
            return {"ok": False, "message": f"Avatar file not found: {p}"}
        filename = quote(p.name, safe="")
        url = f"{creds['homeserver']}/_matrix/media/v3/upload?filename={filename}"
        headers = {
            "Authorization": f"Bearer {creds['access_token']}",
            "Content-Type": content_type,
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, headers=headers, content=p.read_bytes())
            if resp.status_code in (200, 201):
                mxc = str(resp.json().get("content_uri") or "")
                return {"ok": bool(mxc), "content_uri": mxc}
            return {"ok": False, "status_code": resp.status_code, "message": resp.text[:160]}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def set_avatar_url(self, project_slug: str, avatar_mxc_url: str) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not avatar_mxc_url:
            return {"ok": False, "message": "Matrix bot not configured or empty avatar_url"}
        uid = quote(creds["user_id"], safe="")
        url = f"{creds['homeserver']}/_matrix/client/v3/profile/{uid}/avatar_url"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.put(
                    url,
                    headers=self._headers(creds["access_token"]),
                    json={"avatar_url": avatar_mxc_url},
                )
            return {"ok": resp.status_code in (200, 204), "status_code": resp.status_code, "avatar_url": avatar_mxc_url}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def set_avatar_from_file(self, project_slug: str, image_path: str | Any) -> dict[str, Any]:
        """Upload a PNG avatar and apply it to the bot's Matrix profile."""
        up = await self.upload_media(project_slug, image_path)
        if not up.get("ok"):
            return up
        return await self.set_avatar_url(project_slug, up["content_uri"])

    async def join_room(self, project_slug: str, room_id: str) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id:
            return {"ok": False, "message": "Matrix bot or room_id missing"}
        rid = quote(room_id, safe="")
        url = f"{creds['homeserver']}/_matrix/client/v3/join/{rid}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, headers=self._headers(creds["access_token"]), json={})
            if resp.status_code in (200, 201):
                return {"ok": True, "room_id": resp.json().get("room_id", room_id)}
            return {"ok": False, "message": f"HTTP {resp.status_code}: {resp.text[:160]}"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def set_typing(
        self, project_slug: str, room_id: str, typing: bool = True, timeout_ms: int = 20000
    ) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id:
            return {"ok": False}
        rid = quote(room_id, safe="")
        uid = quote(creds["user_id"], safe="")
        url = f"{creds['homeserver']}/_matrix/client/v3/rooms/{rid}/typing/{uid}"
        body: dict[str, Any] = {"typing": bool(typing)}
        if typing:
            body["timeout"] = max(3000, int(timeout_ms))
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.put(url, headers=self._headers(creds["access_token"]), json=body)
            return {"ok": resp.status_code in (200, 204)}
        except Exception:
            return {"ok": False}

    async def send_message(self, project_slug: str, room_id: str, markdown_text: str) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id:
            return {"ok": False, "transport": "matrix", "message": "Matrix bot not configured"}
        rid = quote(room_id, safe="")
        txn = self._txn_id()
        url = f"{creds['homeserver']}/_matrix/client/v3/rooms/{rid}/send/m.room.message/{txn}"
        payload = {
            "msgtype": "m.text",
            "body": markdown_text,
            "format": "org.matrix.custom.html",
            "formatted_body": markdown_to_matrix_html(markdown_text),
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.put(url, headers=self._headers(creds["access_token"]), json=payload)
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                return {
                    "ok": True,
                    "transport": "matrix",
                    "event_id": data.get("event_id", ""),
                    "message_id": data.get("event_id", ""),
                    "user_id": creds["user_id"],
                }
            return {
                "ok": False,
                "transport": "matrix",
                "message": f"Matrix send failed: HTTP {resp.status_code} {resp.text[:160]}",
            }
        except Exception as exc:
            logger.warning("Matrix send_message failed for %s: %s", project_slug, exc)
            return {"ok": False, "transport": "matrix", "message": str(exc)}

    async def edit_message(
        self, project_slug: str, room_id: str, event_id: str, markdown_text: str
    ) -> dict[str, Any]:
        """Update an existing Matrix message in place via m.replace (for live streaming)."""
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id or not event_id:
            return {"ok": False, "transport": "matrix", "message": "Missing Matrix config or event_id"}
        rid = quote(room_id, safe="")
        txn = self._txn_id()
        url = f"{creds['homeserver']}/_matrix/client/v3/rooms/{rid}/send/m.room.message/{txn}"
        html_body = markdown_to_matrix_html(markdown_text)
        payload = {
            "msgtype": "m.text",
            "body": f"* {markdown_text}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"* {html_body}",
            "m.new_content": {
                "msgtype": "m.text",
                "body": markdown_text,
                "format": "org.matrix.custom.html",
                "formatted_body": html_body,
            },
            "m.relates_to": {
                "rel_type": "m.replace",
                "event_id": event_id,
            },
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.put(url, headers=self._headers(creds["access_token"]), json=payload)
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                return {"ok": True, "transport": "matrix", "event_id": data.get("event_id", "")}
            return {
                "ok": False,
                "transport": "matrix",
                "message": f"Matrix edit failed: HTTP {resp.status_code} {resp.text[:160]}",
            }
        except Exception as exc:
            return {"ok": False, "transport": "matrix", "message": str(exc)}

    async def react_message(
        self, project_slug: str, room_id: str, event_id: str, emoji: str = "👀"
    ) -> dict[str, Any]:
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id or not event_id:
            return {"ok": False}
        rid = quote(room_id, safe="")
        txn = self._txn_id()
        url = f"{creds['homeserver']}/_matrix/client/v3/rooms/{rid}/send/m.reaction/{txn}"
        payload = {
            "m.relates_to": {
                "rel_type": "m.annotation",
                "event_id": event_id,
                "key": emoji,
            }
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.put(url, headers=self._headers(creds["access_token"]), json=payload)
            return {"ok": resp.status_code in (200, 201)}
        except Exception:
            return {"ok": False}

    async def redact_message(
        self, project_slug: str, room_id: str, event_id: str, reason: str = "ephemeral palette"
    ) -> dict[str, Any]:
        """Redact (delete) a Matrix message event, used to clean up ephemeral command palettes."""
        creds = self.get_credentials(project_slug)
        if not self.is_configured(project_slug) or not room_id or not event_id:
            return {"ok": False}
        rid = quote(room_id, safe="")
        eid = quote(event_id, safe="")
        txn = self._txn_id()
        url = f"{creds['homeserver']}/_matrix/client/v3/rooms/{rid}/redact/{eid}/{txn}"
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.put(
                    url,
                    headers=self._headers(creds["access_token"]),
                    json={"reason": reason},
                )
            return {"ok": resp.status_code in (200, 201)}
        except Exception:
            return {"ok": False}
