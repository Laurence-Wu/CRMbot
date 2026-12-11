from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import quote, urlencode

import httpx

from ..db import Database

_PKCE_SESSIONS: dict[str, dict[str, str]] = {}

HYPIT_KEYWORDS = ("hypit", "svml", "video", "ai", "claude", "agent", "viral", "open source", "开源", "短视频")


def is_wechat_account(account: dict[str, Any]) -> bool:
    """Explicitly ignore WeChat accounts per user requirements."""
    fields = [
        str(account.get("accountID", "")),
        str(account.get("network", "")),
        str(account.get("loginID", "")),
        str((account.get("bridge") or {}).get("id", "")),
        str((account.get("bridge") or {}).get("type", "")),
    ]
    joined = " ".join(fields).lower()
    return "wechat" in joined or "weixin" in joined


def classify_beeper_channel(account_or_chat: dict[str, Any]) -> str | None:
    """Return 'discord' or 'x' for allowed channels; None for WeChat or unsupported."""
    if is_wechat_account(account_or_chat):
        return None
    fields = [
        str(account_or_chat.get("accountID", "")),
        str(account_or_chat.get("network", "")),
        str((account_or_chat.get("bridge") or {}).get("id", "")),
        str((account_or_chat.get("bridge") or {}).get("type", "")),
    ]
    joined = " ".join(fields).lower()
    if "discord" in joined:
        return "discord"
    if "twitter" in joined or "x.com" in joined or joined.strip() == "x" or " x " in f" {joined} ":
        return "x"
    return None


def _is_matrix_native(account_or_chat: dict[str, Any]) -> bool:
    acc_id = str(account_or_chat.get("accountID", "")).lower()
    net = str(account_or_chat.get("network", "")).lower()
    return acc_id == "matrix" or net in ("beeper", "matrix")


class BeeperConnector:
    """Beeper Desktop local Client API v5.0.0 connector with OAuth2 PKCE, Safe-by-Default drafts, and dedicated rooms."""

    def __init__(self, database: Database):
        self.db = database
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._room_client: httpx.AsyncClient | None = None

    def clear_status_cache(self) -> None:
        self._status_cache = None

    def _base_url(self) -> str:
        return self.db.get_setting("beeper_base_url", "http://localhost:23373").rstrip("/")

    def _token(self) -> str:
        return self.db.get_setting("beeper_access_token", "").strip()

    def _headers(self) -> dict[str, str]:
        token = self._token()
        if not token:
            return {"Accept": "application/json"}
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _client(self, timeout: float = 8.0) -> httpx.AsyncClient:
        # Critical on macOS: bypass system HTTP proxies so localhost:23373 never returns 502
        return httpx.AsyncClient(timeout=timeout, trust_env=False)

    @asynccontextmanager
    async def reuse_room_connections(self) -> AsyncIterator[None]:
        """Reuse connections for the daemon's frequent Beeper room requests."""
        async with self._client(timeout=10.0) as client:
            self._room_client = client
            try:
                yield
            finally:
                self._room_client = None

    async def _room_request(
        self, method: str, path: str, *, timeout: float,
        params: dict[str, Any] | None = None, body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url, headers = f"{self._base_url()}{path}", self._headers()
        if self._room_client is not None:
            return await self._room_client.request(method, url, headers=headers, params=params, json=body, timeout=timeout)
        async with self._client(timeout=timeout) as client:
            return await client.request(method, url, headers=headers, params=params, json=body)

    async def get_status(self, *, bypass_cache: bool = False) -> dict[str, Any]:
        if not bypass_cache and self._status_cache and (time.monotonic() - self._status_cache[0]) < 10.0:
            cached = dict(self._status_cache[1])
            cached["demo_chat_id"] = self.db.get_setting("beeper_demo_chat_id", "").strip()
            cached["github_feed_chat_id"] = self.db.get_setting("beeper_github_feed_chat_id", "").strip()
            cached["github_auto_push"] = self.db.get_setting("beeper_github_auto_push", "false").lower() == "true"
            return cached
        base = self._base_url()
        token = self._token()
        info: dict[str, Any] = {
            "base_url": base,
            "reachable": False,
            "authenticated": False,
            "oauth_supported": False,
            "version": "",
            "accounts": [],
            "discord_accounts": 0,
            "x_accounts": 0,
            "discord_status": {
                "connected": False,
                "accounts": 0,
                "handle": "",
                "chat_count": 0,
                "note": "未连接",
            },
            "x_status": {
                "connected": False,
                "accounts": 0,
                "handle": "",
                "chat_count": 0,
                "note": "未连接",
            },
            "matrix_available": False,
            "matrix_user_id": "",
            "ignored_wechat_count": 0,
            "demo_chat_id": self.db.get_setting("beeper_demo_chat_id", "").strip(),
            "github_feed_chat_id": self.db.get_setting("beeper_github_feed_chat_id", "").strip(),
            "github_auto_push": self.db.get_setting("beeper_github_auto_push", "false").lower() == "true",
            "error": None,
        }
        try:
            async with self._client(timeout=4.0) as client:
                info_resp = await client.get(f"{base}/v1/info")
                if info_resp.status_code == 200:
                    info["reachable"] = True
                    payload = info_resp.json()
                    info["version"] = (payload.get("app") or {}).get("version") or info_resp.headers.get(
                        "X-Beeper-Desktop-Version", ""
                    )
                    if (payload.get("endpoints") or {}).get("oauth"):
                        info["oauth_supported"] = True
                else:
                    meta_resp = await client.get(f"{base}/.well-known/oauth-authorization-server")
                    if meta_resp.status_code == 200:
                        info["reachable"] = True
                        info["oauth_supported"] = True
                        info["version"] = meta_resp.headers.get("X-Beeper-Desktop-Version", "")

                if token:
                    acc_resp = await client.get(f"{base}/v1/accounts", headers=self._headers())
                    if acc_resp.status_code == 200:
                        info["authenticated"] = True
                        raw_accounts = acc_resp.json()
                        if isinstance(raw_accounts, dict):
                            raw_accounts = raw_accounts.get("items", [])
                        allowed = []
                        ignored_wechat = 0
                        discord_cnt = 0
                        x_cnt = 0
                        discord_handles: list[str] = []
                        x_handles: list[str] = []
                        account_channel_map: dict[str, str] = {}
                        for acc in raw_accounts:
                            if is_wechat_account(acc):
                                ignored_wechat += 1
                                continue
                            if _is_matrix_native(acc):
                                info["matrix_available"] = True
                                info["matrix_user_id"] = str(
                                    acc.get("loginID") or (acc.get("user") or {}).get("id") or ""
                                )
                            ch = classify_beeper_channel(acc)
                            if ch in ("discord", "x"):
                                user_obj = acc.get("user") or {}
                                handle = (
                                    user_obj.get("displayText")
                                    or user_obj.get("username")
                                    or user_obj.get("fullName")
                                    or ""
                                )
                                if ch == "discord":
                                    discord_cnt += 1
                                    if handle:
                                        discord_handles.append(str(handle))
                                elif ch == "x":
                                    x_cnt += 1
                                    if handle:
                                        x_handles.append(str(handle))
                                aid = str(acc.get("accountID") or "")
                                if aid:
                                    account_channel_map[aid] = ch
                                allowed.append(
                                    {
                                        "accountID": aid,
                                        "network": acc.get("network") or ch.upper(),
                                        "channel": ch,
                                        "status": acc.get("status", "connected"),
                                        "user": user_obj.get("username") or user_obj.get("fullName", ""),
                                        "display_text": handle,
                                    }
                                )

                        discord_chats = 0
                        x_chats = 0
                        if account_channel_map:
                            try:
                                ch_resp = await client.get(
                                    f"{base}/v1/chats",
                                    headers=self._headers(),
                                    params={"limit": 100},
                                )
                                if ch_resp.status_code == 200:
                                    ch_payload = ch_resp.json()
                                    ch_items = ch_payload.get("items", []) if isinstance(ch_payload, dict) else ch_payload
                                    for c_item in ch_items:
                                        ch_kind = account_channel_map.get(str(c_item.get("accountID") or ""))
                                        if ch_kind == "discord":
                                            discord_chats += 1
                                        elif ch_kind == "x":
                                            x_chats += 1
                            except Exception:
                                pass

                        info["accounts"] = allowed
                        info["discord_accounts"] = discord_cnt
                        info["x_accounts"] = x_cnt
                        info["discord_status"] = {
                            "connected": discord_cnt > 0,
                            "accounts": discord_cnt,
                            "handle": discord_handles[0] if discord_handles else "",
                            "chat_count": discord_chats,
                            "note": (
                                f"已连接（{discord_handles[0]} · {discord_chats} 个会话）"
                                if discord_cnt > 0
                                else "未在 Beeper 中绑定 Discord"
                            ),
                        }
                        info["x_status"] = {
                            "connected": x_cnt > 0,
                            "accounts": x_cnt,
                            "handle": x_handles[0] if x_handles else "",
                            "chat_count": x_chats,
                            "note": (
                                f"已连接（{x_handles[0]} · {x_chats} 个私信会话）"
                                if (x_cnt > 0 and x_chats > 0)
                                else (
                                    f"已连接（{x_handles[0]} · 0 条 DM 会话，收到新私信后自动出现）"
                                    if x_cnt > 0
                                    else "未在 Beeper 中绑定 X (Twitter)"
                                )
                            ),
                        }
                        info["ignored_wechat_count"] = ignored_wechat
                    elif acc_resp.status_code == 401:
                        info["error"] = "Beeper Token 无效或已过期，请重新执行 OAuth2 PKCE 授权"
        except Exception as exc:
            info["error"] = f"无法连接本机 Beeper Desktop ({base}): {exc}"
        if info["reachable"] and not info["error"]:
            self._status_cache = (time.monotonic(), dict(info))
        return info

    async def start_oauth_pkce(self, redirect_uri: str) -> dict[str, Any]:
        """Step 1: Register OAuth2 client at /oauth/register and build PKCE S256 /oauth/authorize URL."""
        base = self._base_url()
        code_verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(24)

        async with self._client(timeout=8.0) as client:
            reg_resp = await client.post(
                f"{base}/oauth/register",
                json={
                    "client_name": "Signal-First CRMbot",
                    "client_uri": self.db.get_setting("frontend_url", "http://localhost:5173"),
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                    "redirect_uris": [redirect_uri],
                    "scope": "read write",
                    "token_endpoint_auth_method": "none",
                },
            )
            reg_resp.raise_for_status()
            reg_data = reg_resp.json()

        client_id = reg_data.get("client_id") or reg_data.get("clientId")
        if not client_id:
            raise RuntimeError(f"Beeper /oauth/register 未返回 client_id: {reg_data}")

        _PKCE_SESSIONS[state] = {
            "client_id": client_id,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        }

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "read write",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        authorize_url = f"{base}/oauth/authorize?{urlencode(params)}"
        return {"ok": True, "authorize_url": authorize_url, "state": state, "client_id": client_id}

    async def finish_oauth_pkce(self, code: str, state: str) -> dict[str, Any]:
        """Step 2: Exchange authorization code + PKCE code_verifier at /oauth/token."""
        session = _PKCE_SESSIONS.pop(state, None)
        if not session:
            raise ValueError("无效或已过期的 OAuth state，请重新发起授权")
        base = self._base_url()
        async with self._client(timeout=10.0) as client:
            token_resp = await client.post(
                f"{base}/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": session["code_verifier"],
                    "client_id": session["client_id"],
                    "redirect_uri": session["redirect_uri"],
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_resp.raise_for_status()
            token_data = token_resp.json()

        access_token = token_data.get("access_token", "")
        if not access_token:
            raise RuntimeError(f"Beeper /oauth/token 未返回 access_token: {token_data}")
        self.db.set_setting("beeper_access_token", access_token)
        return {"ok": True, "token_type": token_data.get("token_type", "Bearer"), "scope": token_data.get("scope", "")}

    async def discover_chats(self, query: str = "hypit") -> dict[str, Any]:
        """Scan connected Discord & X chats in Beeper (explicitly ignoring WeChat)."""
        status = await self.get_status()
        if not status["authenticated"]:
            return {
                "authenticated": False,
                "reachable": status["reachable"],
                "ignored_wechat_count": status["ignored_wechat_count"],
                "items": [],
                "message": "Beeper Desktop 已在线，完成 OAuth2 PKCE 授权或填入 Bearer Token 后即可扫描你的 Discord 频道与 X 会话（自动跳过 WeChat）。"
                if status["reachable"]
                else "未检测到本机 Beeper Desktop (http://localhost:23373)。",
            }

        allowed_account_ids = [a["accountID"] for a in status["accounts"] if a.get("accountID")]
        account_channel_map = {a["accountID"]: a["channel"] for a in status["accounts"]}
        if not allowed_account_ids:
            return {
                "authenticated": True,
                "reachable": True,
                "ignored_wechat_count": status["ignored_wechat_count"],
                "items": [],
                "message": "Beeper 中未发现已连接的 Discord 或 X 账号（已跳过 WeChat）。",
            }

        base = self._base_url()
        chats: list[dict[str, Any]] = []
        async with self._client(timeout=10.0) as client:
            resp = await client.get(
                f"{base}/v1/chats",
                headers=self._headers(),
                params={"limit": 80, "accountIDs": allowed_account_ids},
            )
            if resp.status_code == 200:
                payload = resp.json()
                raw_items = payload.get("items", []) if isinstance(payload, dict) else payload
                q_lower = query.lower().strip()
                for chat in raw_items:
                    acc_id = chat.get("accountID", "")
                    if is_wechat_account(chat) or acc_id not in account_channel_map:
                        continue
                    channel = account_channel_map[acc_id]
                    title = chat.get("title") or chat.get("id")
                    desc = chat.get("description") or ""
                    haystack = f"{title} {desc}".lower()
                    matched_kw = [kw for kw in HYPIT_KEYWORDS if kw in haystack]
                    is_match = (bool(q_lower) and q_lower in haystack) or bool(matched_kw)
                    chats.append(
                        {
                            "source_type": "beeper_discord" if channel == "discord" else "beeper_x",
                            "identifier": chat.get("id"),
                            "display_name": title,
                            "description": desc or f"{channel.upper()} · {chat.get('type', 'group')}",
                            "url": "",
                            "channel": channel,
                            "matched": is_match,
                            "matched_hypit": is_match,
                            "matched_keywords": matched_kw,
                            "last_activity": chat.get("lastActivity", ""),
                            "is_archived": bool(chat.get("isArchived", False)),
                            "is_low_priority": bool(chat.get("isLowPriority", False)),
                            "account_id": acc_id,
                        }
                    )

        chats.sort(key=lambda c: (c["matched"], c.get("last_activity") or ""), reverse=True)
        dc_cnt = sum(1 for c in chats if c["channel"] == "discord")
        x_cnt = sum(1 for c in chats if c["channel"] == "x")
        x_st = status.get("x_status") or {}
        x_note = (
            f"X（{x_st.get('handle') or '已连接'}）当前 {x_cnt} 个 DM 会话"
            if x_st.get("connected")
            else "X 未连接"
        )
        return {
            "authenticated": True,
            "reachable": True,
            "ignored_wechat_count": status["ignored_wechat_count"],
            "discord_status": status.get("discord_status"),
            "x_status": status.get("x_status"),
            "accounts": status.get("accounts", []),
            "items": chats,
            "message": f"已扫描 {dc_cnt} 个 Discord 会话、{x_note}（已跳过 {status['ignored_wechat_count']} 个 WeChat 账号）。",
        }

    async def list_native_rooms(self, limit: int = 80) -> list[dict[str, Any]]:
        """List non-WeChat Beeper Matrix/native rooms (for selecting or verifying dedicated bot rooms)."""
        if not self._token():
            return []
        base = self._base_url()
        rooms: list[dict[str, Any]] = []
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.get(
                    f"{base}/v1/chats",
                    headers=self._headers(),
                    params={"limit": limit},
                )
                if resp.status_code != 200:
                    return []
                payload = resp.json()
                raw_items = payload.get("items", []) if isinstance(payload, dict) else payload
                for chat in raw_items:
                    if is_wechat_account(chat):
                        continue
                    if _is_matrix_native(chat):
                        rooms.append(
                            {
                                "id": chat.get("id"),
                                "title": chat.get("title") or chat.get("id"),
                                "description": chat.get("description") or "",
                                "accountID": chat.get("accountID", "matrix"),
                                "isArchived": bool(chat.get("isArchived", False)),
                                "lastActivity": chat.get("lastActivity", ""),
                            }
                        )
        except Exception:
            return []
        return rooms

    async def tag_room(self, room_id: str, tag: str, order: float = 0.1) -> dict[str, Any]:
        """Apply a Matrix room tag (e.g. u.hypit) to group rooms cleanly per project in Beeper."""
        if not self._token() or not room_id or not tag:
            return {"ok": False, "message": "缺少 Beeper Token、房间 ID 或标签名"}
        status = await self.get_status()
        matrix_uid = (status.get("matrix_user_id") or "").strip()
        if not matrix_uid:
            return {"ok": False, "message": "未检测到 Beeper Matrix 用户 ID"}
        clean_tag = tag if tag.startswith("u.") else f"u.{tag}"
        base = self._base_url()
        async with self._client(timeout=8.0) as client:
            url = f"{base}/_matrix/client/v3/user/{quote(matrix_uid, safe='')}/rooms/{quote(room_id, safe='')}/account_data/m.tag"
            resp = await client.put(
                url,
                headers={**self._headers(), "Content-Type": "application/json"},
                json={"tags": {clean_tag: {"order": order}}},
            )
        if resp.status_code in (200, 204):
            return {"ok": True, "tag": clean_tag, "room_id": room_id}
        return {"ok": False, "message": f"设置分组标签失败: HTTP {resp.status_code}"}

    async def set_room_avatar(self, chat_id: str, image_path: str) -> dict[str, Any]:
        """Upload/apply a local PNG avatar image to a Beeper room via PATCH /v1/chats/{chatID}."""
        if not self._token() or not chat_id or not image_path:
            return {"ok": False, "message": "Missing Beeper token, chat_id, or image_path"}
        from pathlib import Path

        p = Path(image_path).expanduser().resolve()
        if not p.exists():
            return {"ok": False, "message": f"Avatar image not found: {p}"}
        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        try:
            async with self._client(timeout=10.0) as client:
                resp = await client.patch(
                    f"{base}/v1/chats/{encoded_id}",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"imgURL": str(p)},
                )
            if resp.status_code in (200, 204):
                return {"ok": True, "chat_id": chat_id, "path": str(p)}
            return {"ok": False, "status_code": resp.status_code, "message": resp.text[:160]}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def update_room_title(self, chat_id: str, title: str) -> dict[str, Any]:
        """Update a Beeper room title via PATCH /v1/chats/{chatID}."""
        if not self._token() or not chat_id or not title:
            return {"ok": False}
        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.patch(
                    f"{base}/v1/chats/{encoded_id}",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"title": title},
                )
            return {"ok": resp.status_code in (200, 204), "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def archive_chat(self, chat_id: str, archived: bool = True) -> dict[str, Any]:
        """Archive or unarchive a Beeper chat via POST /v1/chats/{chatID}/archive."""
        if not self._token() or not chat_id:
            return {"ok": False, "message": "Missing Beeper token or chat_id"}
        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.post(
                    f"{base}/v1/chats/{encoded_id}/archive",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"archived": bool(archived)},
                )
            return {"ok": resp.status_code in (200, 204), "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def leave_room(self, room_id: str) -> dict[str, Any]:
        """Leave a Matrix room so old tombstoned rooms disappear completely from Beeper Desktop."""
        if not self._token() or not room_id:
            return {"ok": False, "message": "Missing Beeper token or room_id"}
        base = self._base_url()
        encoded_id = quote(room_id, safe="")
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.post(
                    f"{base}/_matrix/client/v3/rooms/{encoded_id}/leave",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={},
                )
            return {"ok": resp.status_code in (200, 204), "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def recreate_clean_room(
        self,
        *,
        old_chat_id: str = "",
        title: str,
        topic: str,
        tag: str | None = None,
        avatar_path: str | None = None,
        welcome_message: str | None = None,
        retire_old: bool = True,
    ) -> dict[str, Any]:
        """Create a fresh Matrix room, optionally archiving and leaving its predecessor."""
        if not self._token():
            return {"ok": False, "authenticated": False, "message": "Beeper 未授权"}
        base = self._base_url()
        try:
            async with self._client(timeout=10.0) as client:
                create_resp = await client.post(
                    f"{base}/_matrix/client/v3/createRoom",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={
                        "name": title,
                        "topic": topic,
                        "preset": "private_chat",
                        "visibility": "private",
                    },
                )
                if create_resp.status_code not in (200, 201):
                    return {
                        "ok": False,
                        "message": f"创建干净房间失败: HTTP {create_resp.status_code} {create_resp.text[:160]}",
                    }
                room_id = create_resp.json().get("room_id") or create_resp.json().get("id")
                if not room_id:
                    return {"ok": False, "message": "Beeper 未返回 room_id"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

        try:
            if tag:
                tagged = await self.tag_room(room_id, tag)
                if not tagged.get("ok"):
                    return {"ok": False, "chat_id": room_id, "message": tagged.get("message", "Room tag failed")}
            if avatar_path:
                avatar = await self.set_room_avatar(room_id, avatar_path)
                if not avatar.get("ok"):
                    return {"ok": False, "chat_id": room_id, "message": avatar.get("message", "Room avatar failed")}
            if welcome_message:
                welcome = await self.send_message(room_id, welcome_message)
                if not welcome.get("ok"):
                    return {"ok": False, "chat_id": room_id, "message": welcome.get("message", "Room welcome failed")}
        except Exception as exc:
            return {"ok": False, "chat_id": room_id, "message": str(exc)}

        archived_old = False
        left_old = False
        if retire_old and old_chat_id and old_chat_id != room_id:
            arch_res = await self.archive_chat(old_chat_id, archived=True)
            archived_old = bool(arch_res.get("ok"))
            leave_res = await self.leave_room(old_chat_id)
            left_old = bool(leave_res.get("ok"))

        return {
            "ok": True,
            "rotated": True,
            "chat_id": room_id,
            "old_chat_id": old_chat_id,
            "title": title,
            "tag": tag or "",
            "archived_old": archived_old,
            "left_old": left_old,
            "message": f"已创建全新零墓碑会话：{title}",
        }

    async def ensure_dedicated_room(
        self,
        *,
        title: str,
        topic: str,
        setting_key: str,
        welcome_message: str | None = None,
        existing_chat_id: str | None = None,
        tag: str | None = None,
        save_setting: bool = True,
        avatar_path: str | None = None,
        reuse_named_room: bool = True,
    ) -> dict[str, Any]:
        """Find or create a dedicated isolated Beeper Matrix room (never touches external Discord/X contacts)."""
        if not self._token():
            return {
                "ok": False,
                "authenticated": False,
                "message": "Beeper 尚未完成 OAuth2 PKCE 授权，请先在 Settings 或 Discovery 完成本地授权。",
            }
        base = self._base_url()
        existing_id = (existing_chat_id if existing_chat_id is not None else self.db.get_setting(setting_key, "")).strip()

        async with self._client(timeout=10.0) as client:
            if existing_id:
                chk = await client.get(f"{base}/v1/chats/{quote(existing_id, safe='')}", headers=self._headers())
                if chk.status_code == 200:
                    c = chk.json()
                    if not _is_matrix_native(c) or is_wechat_account(c):
                        return {"ok": False, "message": "The existing chat is outside Beeper's native rooms."}
                    cid = c.get("id") or existing_id
                    cur_title = (c.get("title") or "").strip()
                    if title and cur_title != title.strip():
                        await client.patch(
                            f"{base}/v1/chats/{quote(cid, safe='')}",
                            headers={**self._headers(), "Content-Type": "application/json"},
                            json={"title": title},
                        )
                        cur_title = title
                    if save_setting:
                        self.db.set_setting(setting_key, cid)
                    if tag:
                        await self.tag_room(cid, tag)
                    if avatar_path:
                        await self.set_room_avatar(cid, avatar_path)
                    return {
                        "ok": True,
                        "created": False,
                        "chat_id": cid,
                        "title": cur_title or title,
                        "tag": tag or "",
                        "message": f"已复用专属 Beeper 会话：{cur_title or title}",
                    }

            rooms = await self.list_native_rooms(limit=100) if reuse_named_room else []
            for rm in rooms:
                if (rm.get("title") or "").strip().lower() == title.strip().lower() and not rm.get("isArchived"):
                    cid = rm["id"]
                    if save_setting:
                        self.db.set_setting(setting_key, cid)
                    if tag:
                        await self.tag_room(cid, tag)
                    if avatar_path:
                        await self.set_room_avatar(cid, avatar_path)
                    return {
                        "ok": True,
                        "created": False,
                        "chat_id": cid,
                        "title": rm["title"],
                        "tag": tag or "",
                        "message": f"已绑定已有 Beeper 会话：{rm['title']}",
                    }

            create_resp = await client.post(
                f"{base}/_matrix/client/v3/createRoom",
                headers={**self._headers(), "Content-Type": "application/json"},
                json={
                    "name": title,
                    "topic": topic,
                    "preset": "private_chat",
                    "visibility": "private",
                },
            )
            if create_resp.status_code not in (200, 201):
                return {
                    "ok": False,
                    "created": False,
                    "message": f"创建专属 Beeper 会话失败: HTTP {create_resp.status_code} {create_resp.text[:180]}",
                }
            room_id = create_resp.json().get("room_id") or create_resp.json().get("id")
            if not room_id:
                return {"ok": False, "created": False, "message": "Beeper 未返回 room_id"}

            if save_setting:
                self.db.set_setting(setting_key, room_id)

        if tag:
            await self.tag_room(room_id, tag)

        if avatar_path:
            await self.set_room_avatar(room_id, avatar_path)

        if welcome_message:
            await self.send_message(room_id, welcome_message)

        return {
            "ok": True,
            "created": True,
            "chat_id": room_id,
            "title": title,
            "tag": tag or "",
            "message": f"已在 Beeper 中创建独立会话：{title}",
        }

    async def send_message(self, chat_id: str, markdown_text: str) -> dict[str, Any]:
        """Post a rich Markdown message strictly to a dedicated internal bot room (Demo Room / GitHub Feed Room)."""
        if not self._token():
            return {"ok": False, "simulated": True, "message": "Beeper 未授权，无法发送至专属会话"}
        if not chat_id:
            return {"ok": False, "simulated": True, "message": "未配置目标 Beeper 专属会话 ID"}
        encoded_id = quote(chat_id, safe="")
        resp = await self._room_request(
            "POST", f"/v1/chats/{encoded_id}/messages", timeout=10.0, body={"text": markdown_text},
        )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            pending_id = str(data.get("pendingMessageID") or "")
            confirmed_id = str(data.get("messageID") or data.get("id") or "")
            return {
                "ok": True,
                "simulated": False,
                "message_id": confirmed_id or pending_id,
                "pending_message_id": pending_id,
                "chat_id": str(data.get("chatID") or chat_id),
                "message": "已实时推送至 Beeper 专属会话",
            }
        return {
            "ok": False,
            "simulated": False,
            "message": f"推送至 Beeper 失败: HTTP {resp.status_code} {resp.text[:160]}",
        }

    async def resolve_message_id(
        self, chat_id: str, pending_or_id: str, *, retries: int = 5, delay_sec: float = 0.25
    ) -> str:
        """Resolve a Beeper pendingMessageID into its confirmed message id for reliable in-place editing."""
        if not self._token() or not chat_id or not pending_or_id:
            return pending_or_id
        encoded_chat = quote(chat_id, safe="")
        encoded_msg = quote(pending_or_id, safe="")
        for attempt in range(max(1, retries)):
            try:
                resp = await self._room_request("GET", f"/v1/chats/{encoded_chat}/messages/{encoded_msg}", timeout=5.0)
                if resp.status_code == 200:
                    data = resp.json() if resp.content else {}
                    resolved = str(data.get("id") or data.get("messageID") or "")
                    if resolved:
                        return resolved
            except Exception:
                pass
            if attempt < retries - 1:
                await asyncio.sleep(delay_sec)
        return pending_or_id

    async def edit_message(self, chat_id: str, message_id: str, markdown_text: str) -> dict[str, Any]:
        """Edit an existing Beeper message in place."""
        if not self._token() or not chat_id or not message_id:
            return {"ok": False, "simulated": True, "message": "缺少 Beeper token / chat_id / message_id"}
        encoded_chat = quote(chat_id, safe="")
        target_id = message_id
        path = f"/v1/chats/{encoded_chat}/messages/"
        body = {"text": markdown_text}
        try:
            resp = await self._room_request("PUT", path + quote(target_id, safe=""), timeout=10.0, body=body)
            if resp.status_code == 404:
                resolved = await self.resolve_message_id(chat_id, target_id, retries=3, delay_sec=0.2)
                if resolved and resolved != target_id:
                    target_id = resolved
                    resp = await self._room_request("PUT", path + quote(target_id, safe=""), timeout=10.0, body=body)
            if resp.status_code in (200, 201, 204):
                data = resp.json() if resp.content else {}
                if data.get("success") is False:
                    return {"ok": False, "message": "Beeper 未更新消息。"}
                return {"ok": True, "message_id": str(data.get("id") or data.get("messageID") or target_id)}
            return {"ok": False, "message": f"HTTP {resp.status_code}: {resp.text[:140]}"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def add_reaction(self, chat_id: str, message_id: str, reaction_key: str = "👀") -> dict[str, Any]:
        """Add an instant emoji reaction (e.g. 👀) to acknowledge a user message."""
        if not self._token() or not chat_id or not message_id:
            return {"ok": False}
        base = self._base_url()
        encoded_chat = quote(chat_id, safe="")
        encoded_msg = quote(message_id, safe="")
        try:
            async with self._client(timeout=6.0) as client:
                resp = await client.post(
                    f"{base}/v1/chats/{encoded_chat}/messages/{encoded_msg}/reactions",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"reactionKey": reaction_key},
                )
            return {"ok": resp.status_code in (200, 201, 204)}
        except Exception:
            return {"ok": False}

    async def remove_reaction(self, chat_id: str, message_id: str, reaction_key: str = "👀") -> dict[str, Any]:
        if not self._token() or not chat_id or not message_id:
            return {"ok": False}
        base = self._base_url()
        encoded_chat = quote(chat_id, safe="")
        encoded_msg = quote(message_id, safe="")
        encoded_key = quote(reaction_key, safe="")
        try:
            async with self._client(timeout=6.0) as client:
                resp = await client.delete(
                    f"{base}/v1/chats/{encoded_chat}/messages/{encoded_msg}/reactions/{encoded_key}",
                    headers=self._headers(),
                )
            return {"ok": resp.status_code in (200, 204)}
        except Exception:
            return {"ok": False}

    async def invite_matrix_user(self, room_id: str, matrix_user_id: str) -> dict[str, Any]:
        """Invite a separate Matrix bot account into a Beeper Matrix room so it replies on the left."""
        if not self._token() or not room_id or not matrix_user_id:
            return {"ok": False, "message": "Missing Beeper token, room_id, or matrix_user_id"}
        base = self._base_url()
        encoded_room = quote(room_id, safe="")
        try:
            async with self._client(timeout=10.0) as client:
                resp = await client.post(
                    f"{base}/_matrix/client/v3/rooms/{encoded_room}/invite",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"user_id": matrix_user_id.strip()},
                )
            if resp.status_code in (200, 201, 204):
                return {"ok": True, "message": f"Invited {matrix_user_id} to room"}
            return {
                "ok": False,
                "message": (
                    f"Beeper Local API returned HTTP {resp.status_code} for Matrix invite. "
                    f"Invite `{matrix_user_id}` directly in Beeper Desktop room settings."
                ),
            }
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def get_chat(self, chat_id: str) -> dict[str, Any] | None:
        """Fetch chat metadata including live composer `draft` text."""
        if not self._token() or not chat_id:
            return None
        encoded_id = quote(chat_id, safe="")
        try:
            resp = await self._room_request("GET", f"/v1/chats/{encoded_id}", timeout=5.0)
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                return data if isinstance(data, dict) else None
        except Exception:
            pass
        return None

    async def delete_message(self, chat_id: str, message_id: str) -> dict[str, Any]:
        """Delete a message by ID (resolving pendingMessageID if needed)."""
        if not self._token() or not chat_id or not message_id:
            return {"ok": False}
        base = self._base_url()
        encoded_chat = quote(chat_id, safe="")
        target_id = message_id
        try:
            async with self._client(timeout=8.0) as client:
                resp = await client.delete(
                    f"{base}/v1/chats/{encoded_chat}/messages/{quote(target_id, safe='')}",
                    headers=self._headers(),
                )
                if resp.status_code in (400, 404):
                    resolved = await self.resolve_message_id(chat_id, target_id, retries=3, delay_sec=0.2)
                    if resolved and resolved != target_id:
                        target_id = resolved
                        resp = await client.delete(
                            f"{base}/v1/chats/{encoded_chat}/messages/{quote(target_id, safe='')}",
                            headers=self._headers(),
                        )
            return {"ok": resp.status_code in (200, 202, 204), "message_id": target_id}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    async def focus_chat(
        self, chat_id: str, draft_text: str | None = None, *, message_id: str | None = None
    ) -> dict[str, Any]:
        """Focus Beeper Desktop UI onto a specific chat (and optionally pre-fill draft)."""
        if not self._token():
            return {"ok": False, "message": "Beeper 未授权"}
        base = self._base_url()
        body: dict[str, Any] = {}
        if chat_id:
            body["chatID"] = chat_id
        if draft_text is not None:
            body["draftText"] = draft_text
        if message_id:
            body["messageID"] = message_id
        try:
            async with self._client(timeout=6.0) as client:
                resp = await client.post(f"{base}/v1/focus", headers=self._headers(), json=body)
            if resp.is_success and resp.content and resp.headers.get("content-type", "").startswith("application/json"):
                result = resp.json()
                if not isinstance(result, dict) or result.get("success") is False:
                    return {"ok": False, "message": "Beeper 未能打开该位置。"}
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "message": "暂时无法连接 Beeper。"}
        if resp.status_code in (200, 204):
            return {"ok": True, "message": "已在 Beeper Desktop 中聚焦该会话"}
        return {"ok": False, "message": f"Beeper 未能打开该位置（HTTP {resp.status_code}）。"}

    async def fetch_chat_messages(
        self, chat_id: str, limit: int = 30, cursor: str | None = None, *, require_read: bool = False
    ) -> list[dict[str, Any]]:
        """Return recent messages. Strict reads distinguish an empty room from a read failure."""
        if not self._token():
            if require_read:
                raise RuntimeError("Beeper 尚未授权。请在设置中连接 Beeper Desktop。")
            return []
        encoded_id = quote(chat_id, safe="")
        params: dict[str, Any] = {}
        if cursor:
            params["cursor"] = cursor
            params["direction"] = "before"
        try:
            resp = await self._room_request("GET", f"/v1/chats/{encoded_id}/messages", timeout=10.0, params=params or None)
        except httpx.RequestError as exc:
            if require_read:
                raise RuntimeError("暂时无法连接 Beeper Desktop。请确认 Beeper 已打开。") from exc
            raise
        if resp.status_code != 200:
            if require_read:
                raise RuntimeError(f"Beeper 未能读取此会话（HTTP {resp.status_code}）。请检查连接和会话权限。")
            return []
        try:
            payload = resp.json()
        except ValueError as exc:
            if require_read:
                raise RuntimeError("Beeper 返回了无效的消息列表。请重试同步。") from exc
            raise
        items = payload.get("items", None if require_read else []) if isinstance(payload, dict) else payload
        if require_read and (not isinstance(items, list) or any(not isinstance(item, dict) for item in items)):
            raise RuntimeError("Beeper 返回了无效的消息列表。请重试同步。")
        return items[:limit]

    async def clear_room_messages(self, chat_id: str, max_messages: int = 120) -> dict[str, Any]:
        """Delete messages and clear draft box in a dedicated Beeper internal bot room."""
        if not self._token():
            return {"ok": False, "chat_id": chat_id, "deleted": 0, "skipped": 0, "message": "Beeper 未授权"}
        if not chat_id:
            return {"ok": False, "chat_id": "", "deleted": 0, "skipped": 0, "message": "缺少 chat_id"}

        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        headers = {**self._headers(), "Content-Type": "application/json"}
        deleted = 0
        skipped = 0
        draft_cleared = False
        seen_ids: set[str] = set()
        cursor: str | None = None

        async with self._client(timeout=12.0) as client:
            try:
                d_resp = await client.patch(
                    f"{base}/v1/chats/{encoded_id}",
                    headers=headers,
                    json={"draft": None},
                )
                draft_cleared = d_resp.status_code in (200, 204)
            except Exception:
                draft_cleared = False

            for _page in range(6):
                if deleted + skipped >= max_messages:
                    break
                params: dict[str, Any] = {}
                if cursor:
                    params["cursor"] = cursor
                    params["direction"] = "before"
                resp = await client.get(
                    f"{base}/v1/chats/{encoded_id}/messages",
                    headers=self._headers(),
                    params=params or None,
                )
                if resp.status_code != 200:
                    break
                payload = resp.json()
                items = payload.get("items", []) if isinstance(payload, dict) else payload
                if not items:
                    break
                new_in_page = 0
                for msg in items:
                    mid = str(msg.get("id") or "")
                    if not mid or mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    new_in_page += 1
                    if msg.get("isDeleted"):
                        continue
                    if deleted + skipped >= max_messages:
                        break
                    try:
                        del_resp = await client.delete(
                            f"{base}/v1/chats/{encoded_id}/messages/{quote(mid, safe='')}",
                            headers=self._headers(),
                        )
                        if del_resp.status_code in (200, 202, 204):
                            deleted += 1
                        else:
                            skipped += 1
                    except Exception:
                        skipped += 1
                next_cursor = None
                if isinstance(payload, dict) and payload.get("hasMore") and items:
                    next_cursor = str(items[-1].get("sortKey") or "")
                if not next_cursor or next_cursor == cursor or new_in_page == 0:
                    break
                cursor = next_cursor

        return {
            "ok": True,
            "chat_id": chat_id,
            "deleted": deleted,
            "skipped": skipped,
            "draft_cleared": draft_cleared,
            "message": f"已清理 Beeper 会话历史（删除 {deleted} 条消息，跳过 {skipped} 条系统事件，草稿箱已清空）",
        }

    async def write_draft_in_place(
        self, chat_id: str, draft_text: str, *, fallback_chat_id: str | None = None
    ) -> dict[str, Any]:
        """Fill an empty native composer. Beeper also checks emptiness on PATCH."""
        if not self._token():
            return {"ok": False, "simulated": True, "message": "Beeper 未授权，草稿已保存在本地待确认（未发送）。"}
        target_chat_id = chat_id
        routed_to_demo = False
        if not target_chat_id or target_chat_id.startswith("sandbox_"):
            demo_id = (fallback_chat_id or self.db.get_setting("beeper_demo_chat_id", "")).strip()
            if demo_id:
                target_chat_id = demo_id
                routed_to_demo = True
            else:
                return {"ok": False, "simulated": True, "message": "沙盒会话未绑定真实 Beeper（可先创建独立 Demo Chat 承接草稿），已保存在本地草稿箱。"}

        if not draft_text.strip():
            return {"ok": False, "simulated": False, "message": "草稿内容为空。"}
        chat_url = f"{self._base_url()}/v1/chats/{quote(target_chat_id, safe='')}"
        occupied = {"ok": False, "simulated": False, "conflict": True, "message": "已保留输入框中的原草稿。新草稿见预览。"}
        headers = self._headers()
        try:
            async with self._client(timeout=8.0) as client:
                detail = await client.get(chat_url, headers=headers, params={"maxParticipantCount": 0})
                chat = detail.json() if detail.is_success else None
                if not isinstance(chat, dict) or is_wechat_account(chat) or chat.get("isReadOnly"):
                    return {"ok": False, "simulated": False, "message": "当前会话无法预填。草稿见预览。"}
                draft = chat.get("draft")
                if isinstance(draft, dict) and (draft.get("text") or draft.get("attachments")):
                    return occupied
                resp = await client.patch(chat_url, headers=headers, json={"draft": {"text": draft_text}})
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "simulated": False, "message": "暂时无法连接 Beeper。草稿见预览。"}
        if resp.status_code == 409:
            return occupied
        if resp.status_code in (200, 204):
            location = "项目房间的输入框" if routed_to_demo else "Beeper 输入框"
            return {"ok": True, "simulated": False, "chat_id": target_chat_id, "message": f"已预填到{location}，可编辑后手动发送。"}
        return {"ok": False, "simulated": False, "message": f"Beeper 未能预填（HTTP {resp.status_code}）。草稿见预览。"}

    async def set_chat_reminder(self, chat_id: str, remind_at_iso: str) -> dict[str, Any]:
        if not self._token() or not chat_id or chat_id.startswith("sandbox_"):
            return {"ok": False, "simulated": True, "message": "已记录本地休眠提醒（Beeper 未绑定真实会话）"}
        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        async with self._client(timeout=8.0) as client:
            resp = await client.post(
                f"{base}/v1/chats/{encoded_id}/reminders",
                headers={**self._headers(), "Content-Type": "application/json"},
                json={"reminder": {"remindAt": remind_at_iso}},
            )
        if resp.status_code in (200, 201, 204):
            return {"ok": True, "simulated": False, "message": "已联动写入 Beeper 会话提醒"}
        return {"ok": False, "simulated": False, "message": f"Beeper 提醒接口返回 HTTP {resp.status_code}"}

    async def triage_chat_inbox(
        self, chat_id: str, *, is_low_priority: bool | None = None, is_archived: bool | None = None
    ) -> dict[str, Any]:
        """Physical inbox triage: mark noisy chats as isLowPriority or archived in Beeper v5.0.0."""
        if not self._token():
            return {"ok": False, "simulated": True, "message": "Beeper 未授权，无法执行物理分流"}
        if not chat_id or chat_id.startswith("sandbox_"):
            return {"ok": True, "simulated": True, "message": "已在沙盒模式标记低优/归档"}
        base = self._base_url()
        encoded_id = quote(chat_id, safe="")
        headers = {**self._headers(), "Content-Type": "application/json"}
        async with self._client(timeout=8.0) as client:
            if is_archived is not None:
                arch_resp = await client.post(
                    f"{base}/v1/chats/{encoded_id}/archive",
                    headers=headers,
                    json={"archived": bool(is_archived)},
                )
                if arch_resp.status_code not in (200, 204):
                    return {"ok": False, "simulated": False, "message": f"Beeper 归档失败: HTTP {arch_resp.status_code}"}
            if is_low_priority is not None:
                lp_resp = await client.patch(
                    f"{base}/v1/chats/{encoded_id}",
                    headers=headers,
                    json={"isLowPriority": bool(is_low_priority)},
                )
                if lp_resp.status_code not in (200, 204):
                    return {"ok": False, "simulated": False, "message": f"Beeper 低优标记失败: HTTP {lp_resp.status_code}"}
        return {"ok": True, "simulated": False, "message": "已在 Beeper 中更新会话物理分流状态"}
