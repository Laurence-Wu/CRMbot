from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ..db import Database, utcnow_iso

JINA_PREFIX = "https://r.jina.ai/"
X_API_BASE = "https://api.x.com/2"

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def normalize_x_handle(raw: str) -> str:
    val = (raw or "").strip()
    val = re.sub(r"^https?://(www\.)?(x\.com|twitter\.com)/", "", val, flags=re.IGNORECASE)
    val = val.split("?")[0].split("/")[0].lstrip("@").strip()
    return val


def _parse_x_date_label(label: str, now: datetime | None = None) -> str:
    """Parse X short date labels like 'Dec 5', 'Nov 9', 'Nov 9, 2025', or '5h' into UTC ISO."""
    ref = now or datetime.now(timezone.utc)
    text = (label or "").strip()
    if not text:
        return ref.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    if re.fullmatch(r"\d+[smh]", text.lower()):
        return ref.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    m_full = re.match(r"^([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{4})$", text)
    if m_full:
        mon = _MONTHS.get(m_full.group(1).lower(), ref.month)
        day = int(m_full.group(2))
        yr = int(m_full.group(3))
        try:
            dt = datetime(yr, mon, day, 12, 0, 0, tzinfo=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except ValueError:
            pass

    m_short = re.match(r"^([A-Za-z]{3})\s+(\d{1,2})$", text)
    if m_short:
        mon = _MONTHS.get(m_short.group(1).lower(), ref.month)
        day = int(m_short.group(2))
        yr = ref.year
        try:
            dt = datetime(yr, mon, day, 12, 0, 0, tzinfo=timezone.utc)
            if dt > ref and (dt - ref).days > 2:
                dt = datetime(yr - 1, mon, day, 12, 0, 0, tzinfo=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except ValueError:
            pass

    return ref.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_markdown_tweet_body(raw_body: str) -> str:
    """Strip image/video markdown artifacts and trailing X engagement counters from Jina tweet text."""
    text = raw_body or ""
    text = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[Video\s*\d*\]\([^)]*\)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\[View media\]\([^)]*\)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[\]\([^)]*\)", " ", text)
    text = re.sub(r"\b\d{2}:\d{2}\b", " ", text)
    text = re.sub(r"\bShow more\b", " ", text)
    text = re.sub(r"(?:\s+\d+(?:\.\d+)?[KMB]?)+\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_jina_x_markdown(markdown_text: str, handle: str, *, limit: int = 15) -> dict[str, Any]:
    """Parse Jina Reader markdown output for https://x.com/<handle> into profile info + normalized posts."""
    clean_handle = normalize_x_handle(handle)
    profile: dict[str, Any] = {
        "handle": clean_handle,
        "display_name": clean_handle,
        "posts_count": None,
        "followers": None,
        "bio": "",
        "url": f"https://x.com/{clean_handle}",
    }

    title_match = re.search(r"^#\s+(.+)$", markdown_text, flags=re.MULTILINE)
    if title_match:
        profile["display_name"] = title_match.group(1).strip()

    posts_match = re.search(r"^\s*([\d,]+)\s+posts\s*$", markdown_text, flags=re.MULTILINE | re.IGNORECASE)
    if posts_match:
        profile["posts_count"] = posts_match.group(1)

    followers_match = re.search(
        r"\[([\d.,]+[KMB]?)\s+Followers\]\(https://x\.com/[^)]+\)",
        markdown_text,
        flags=re.IGNORECASE,
    )
    if followers_match:
        profile["followers"] = followers_match.group(1)

    bio_match = re.search(
        rf"^@{re.escape(clean_handle)}\s*\n+\s*(.+?)\n",
        markdown_text,
        flags=re.MULTILINE | re.IGNORECASE,
    )
    if bio_match:
        profile["bio"] = _clean_markdown_tweet_body(bio_match.group(1))[:240]

    posts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    now_dt = datetime.now(timezone.utc)

    item_pattern = re.compile(
        r"^\*\s+\[\]\(https://x\.com/([^/\s]+)/status/(\d+)\)(.+)$",
        flags=re.MULTILINE,
    )

    for m in item_pattern.finditer(markdown_text):
        author = m.group(1).strip()
        status_id = m.group(2).strip()
        rest = m.group(3).strip()
        if status_id in seen_ids:
            continue
        seen_ids.add(status_id)

        is_pinned = rest.startswith("Pinned")
        has_video = ("amplify_video_thumb" in rest) or ("[Video" in rest)

        date_anchor_pat = re.compile(
            rf"\[([^\]]+)\]\(https://x\.com/{re.escape(author)}/status/{re.escape(status_id)}\)",
            flags=re.IGNORECASE,
        )
        date_match = date_anchor_pat.search(rest)
        date_label = date_match.group(1).strip() if date_match else ""
        created_at = _parse_x_date_label(date_label, now=now_dt)

        body_raw = rest[date_match.end() :].strip() if date_match else rest

        quoted_handle = ""
        quoted_url = ""
        quote_pat = re.search(r"\[\]\(https://x\.com/([^/\s]+)/status/(\d+)\)", body_raw)
        if quote_pat:
            quoted_handle = quote_pat.group(1).strip()
            quoted_id = quote_pat.group(2).strip()
            quoted_url = f"https://x.com/{quoted_handle}/status/{quoted_id}"
            main_part = body_raw[: quote_pat.start()]
            quote_tail = body_raw[quote_pat.end() :]
            q_date_pat = re.search(
                rf"\[([^\]]+)\]\(https://x\.com/{re.escape(quoted_handle)}/status/{re.escape(quoted_id)}\)",
                quote_tail,
                flags=re.IGNORECASE,
            )
            if q_date_pat:
                quote_tail = quote_tail[q_date_pat.end() :]
            main_text = _clean_markdown_tweet_body(main_part)
            quoted_text = _clean_markdown_tweet_body(quote_tail)
            combined_content = main_text
            if quoted_text:
                combined_content = (
                    f"{main_text}\n[Quoted @{quoted_handle}]: {quoted_text}"
                    if main_text
                    else f"[Quoted @{quoted_handle}]: {quoted_text}"
                )
        else:
            combined_content = _clean_markdown_tweet_body(body_raw)

        if not combined_content:
            continue

        is_official = author.lower() == clean_handle.lower()
        display = profile["display_name"] if is_official else f"@{author}"
        first_line = combined_content.splitlines()[0]
        title_snippet = first_line[:76] + ("..." if len(first_line) > 76 else "")

        posts.append(
            {
                "source_type": "x",
                "external_id": f"x_{clean_handle.lower()}_{status_id}",
                "channel_name": f"X @{clean_handle}",
                "chat_id": "",
                "url": f"https://x.com/{author}/status/{status_id}",
                "author_handle": f"@{author}",
                "author_display": display,
                "title": f"[@{author}] {title_snippet}",
                "content": combined_content,
                "created_at": created_at,
                "metadata": {
                    "x_handle": clean_handle,
                    "status_id": status_id,
                    "date_label": date_label,
                    "is_pinned": is_pinned,
                    "is_official": is_official,
                    "is_repost": not is_official,
                    "has_published_video": has_video,
                    "quoted_handle": f"@{quoted_handle}" if quoted_handle else "",
                    "quoted_url": quoted_url,
                    "via": "jina_public",
                },
            }
        )
        if len(posts) >= limit:
            break

    return {"profile": profile, "posts": posts}


class XPublicConnector:
    """Public X (Twitter) handle monitor via Jina Reader Markdown fallback + optional X API v2 Bearer Token."""

    def __init__(self, database: Database):
        self.db = database

    def _bearer_token(self) -> str:
        return self.db.get_setting("x_bearer_token", "").strip()

    async def _fetch_via_x_api(self, handle: str, limit: int = 15) -> dict[str, Any] | None:
        token = self._bearer_token()
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        async with httpx.AsyncClient(timeout=12.0) as client:
            u_resp = await client.get(
                f"{X_API_BASE}/users/by/username/{handle}",
                headers=headers,
                params={"user.fields": "description,public_metrics,name,username"},
            )
            if u_resp.status_code != 200:
                return None
            u_data = (u_resp.json() or {}).get("data") or {}
            uid = u_data.get("id")
            if not uid:
                return None
            t_resp = await client.get(
                f"{X_API_BASE}/users/{uid}/tweets",
                headers=headers,
                params={
                    "max_results": max(5, min(limit, 20)),
                    "tweet.fields": "created_at,public_metrics,referenced_tweets",
                },
            )
            if t_resp.status_code != 200:
                return None
            tweets = (t_resp.json() or {}).get("data") or []
            metrics = u_data.get("public_metrics") or {}
            profile = {
                "handle": handle,
                "display_name": u_data.get("name") or handle,
                "followers": str(metrics.get("followers_count", "")),
                "posts_count": str(metrics.get("tweet_count", "")),
                "bio": (u_data.get("description") or "")[:240],
                "url": f"https://x.com/{handle}",
            }
            posts: list[dict[str, Any]] = []
            for tw in tweets[:limit]:
                tid = str(tw.get("id", ""))
                txt = (tw.get("text") or "").strip()
                if not tid or not txt:
                    continue
                posts.append(
                    {
                        "source_type": "x",
                        "external_id": f"x_{handle.lower()}_{tid}",
                        "channel_name": f"X @{handle}",
                        "chat_id": "",
                        "url": f"https://x.com/{handle}/status/{tid}",
                        "author_handle": f"@{handle}",
                        "author_display": profile["display_name"],
                        "title": f"[@{handle}] {txt.splitlines()[0][:76]}",
                        "content": txt,
                        "created_at": tw.get("created_at") or utcnow_iso(),
                        "metadata": {
                            "x_handle": handle,
                            "status_id": tid,
                            "is_official": True,
                            "is_repost": txt.startswith("RT @"),
                            "via": "x_api_v2",
                        },
                    }
                )
            return {"profile": profile, "posts": posts}

    async def fetch_handle_bundle(self, handle: str, limit: int = 15) -> dict[str, Any]:
        """Fetch both profile metadata and recent public posts for an X handle."""
        clean_handle = normalize_x_handle(handle)
        if not clean_handle:
            return {"ok": False, "profile": {}, "posts": [], "error": "X handle 不能为空"}

        api_res = await self._fetch_via_x_api(clean_handle, limit=limit)
        if api_res is not None:
            return {"ok": True, "via": "x_api_v2", **api_res}

        url = f"{JINA_PREFIX}https://x.com/{clean_handle}"
        headers = {
            "User-Agent": "SignalFirstCRMbot/1.0",
            "Accept": "text/plain, text/markdown;q=0.9, */*;q=0.8",
        }
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            parsed = parse_jina_x_markdown(resp.text, clean_handle, limit=limit)
        return {"ok": True, "via": "jina_public", **parsed}

    async def fetch_handle_posts(self, handle: str, limit: int = 15) -> list[dict[str, Any]]:
        bundle = await self.fetch_handle_bundle(handle, limit=limit)
        return list(bundle.get("posts") or [])

    def get_status(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, identifier, display_name, url, metadata_json, last_synced_at FROM monitored_sources WHERE source_type = 'x_handle' AND enabled = 1"
            ).fetchall()
        handles = []
        for r in rows:
            meta = json.loads(r["metadata_json"] or "{}")
            handles.append(
                {
                    "id": r["id"],
                    "handle": r["identifier"],
                    "display_name": r["display_name"],
                    "url": r["url"],
                    "followers": meta.get("followers"),
                    "posts_count": meta.get("posts_count"),
                    "last_synced_at": r["last_synced_at"],
                }
            )
        return {
            "mode": "x_api_v2" if self._bearer_token() else "public_timeline",
            "bearer_configured": bool(self._bearer_token()),
            "monitored_handles": handles,
            "count": len(handles),
        }
