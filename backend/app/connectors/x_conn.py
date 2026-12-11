from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from html import unescape
from typing import Any

import httpx

from ..db import Database, utcnow_iso

JINA_PREFIX = "https://r.jina.ai/"
X_API_BASE = "https://api.x.com/2"
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
_STATUS_ID = re.compile(r"[0-9]{1,20}")
_REPLY_ROOT_LIMIT = 10
_PUBLIC_REPLY_ROOT_LIMIT = 6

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


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _public_thread_reply(
    post: dict[str, Any], authors: dict[str, dict[str, Any]], roots: set[str], origin: str,
) -> dict[str, Any] | None:
    reply_id = str(post.get("id") or "")
    root_id = str(post.get("conversation_id") or "")
    if root_id not in roots or reply_id in roots or not _STATUS_ID.fullmatch(reply_id):
        return None

    author = authors.get(str(post.get("author_id")), {})
    username = str(author.get("username") or "")
    if not _HANDLE.fullmatch(username) or username.lower() == origin or author.get("protected"):
        return None
    refs = post.get("referenced_tweets") or []
    if not isinstance(refs, list):
        return None
    parent_id = next(
        (str(ref.get("id") or "") for ref in refs if isinstance(ref, dict) and ref.get("type") == "replied_to"),
        "",
    )
    body = str(post.get("text") or "").strip()
    created_at = str(post.get("created_at") or "")
    if not body or not created_at or not _STATUS_ID.fullmatch(parent_id):
        return None
    return {
        "source_type": "x",
        "external_id": f"x_{username.lower()}_{reply_id}",
        "channel_name": f"X replies to @{origin}",
        "url": f"https://x.com/{username}/status/{reply_id}",
        "author_handle": f"@{username}",
        "author_display": str(author.get("name") or username),
        "title": f"[@{username}] {body.splitlines()[0][:96]}",
        "content": body,
        "created_at": created_at,
        "metadata": {
            "x_handle": origin,
            "status_id": reply_id,
            "conversation_id": root_id,
            "in_reply_to_status_id": parent_id,
            "parent_url": f"https://x.com/{origin}/status/{root_id}",
            "is_reply": True,
            "via": "x_api_v2_recent_search",
        },
    }


def _public_packets(html: str) -> Iterator[dict[str, Any]]:
    decoder = json.JSONDecoder()
    for value in re.finditer(r'\bvalue\s*:\s*(?=")', html):
        try:
            encoded, _ = decoder.raw_decode(html, value.end())
            yield _object(_object(json.loads(encoded)).get("data"))
        except (ValueError, TypeError):
            continue


def _public_profile_results(html: str) -> list[dict[str, Any]]:
    results = []
    for data in _public_packets(html):
        result = _object(_object(data.get("user_result_by_screen_name")).get("result"))
        if result.get("id"):
            results.append(result)
    return results


def parse_x_public_profile(html: str, handle: str, *, limit: int = 15) -> dict[str, Any] | None:
    """Read the JSON that X embeds in the public profile page, without executing JavaScript."""
    results = _public_profile_results(html)
    profile_data: dict[str, Any] = {}
    for result in results:
        if str(_object(result.get("core")).get("screen_name", "")).casefold() == handle.casefold():
            profile_data.update(result)
    if not profile_data:
        return None

    display_name = _object(profile_data.get("core")).get("name") or handle
    post_count = _object(profile_data.get("tweet_counts")).get("tweets")
    profile = {
        "handle": handle,
        "display_name": display_name,
        "followers": _object(profile_data.get("relationship_counts")).get("followers"),
        "posts_count": post_count,
        "bio": str(_object(profile_data.get("profile_bio")).get("description") or "")[:240],
        "url": f"https://x.com/{handle}",
    }
    posts: dict[str, dict[str, Any]] = {}
    for result in results:
        if result["id"] != profile_data["id"]:
            continue
        timeline = _object(_object(result.get("profile_user_originals_timeline")).get("timeline"))
        for step in timeline.get("instructions") or []:
            step = _object(step)
            pinned = step.get("__typename") == "TimelinePinEntry"
            entries = [step.get("entry")] if pinned else step.get("entries") or []
            for entry in entries:
                content = _object(_object(entry).get("content"))
                item = _object(content.get("content"))
                tweet = _object(_object(item.get("tweet_results")).get("result"))
                tid = str(tweet.get("rest_id") or "")
                if not re.fullmatch(r"[0-9]{1,20}", tid):
                    continue
                details = _object(tweet.get("details"))
                note = _object(_object(tweet.get("note_tweet")).get("note_tweet_results"))
                body = unescape(str(_object(note.get("result")).get("text") or details.get("full_text") or "")).strip()
                if not body:
                    continue
                try:
                    timestamp = int(details["created_at_ms"]) / 1_000
                    created_at = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                except (KeyError, ValueError, TypeError, OverflowError, OSError):
                    continue
                posts[tid] = {
                    "source_type": "x",
                    "external_id": f"x_{handle.lower()}_{tid}",
                    "channel_name": f"X @{handle}",
                    "chat_id": "",
                    "url": f"https://x.com/{handle}/status/{tid}",
                    "author_handle": f"@{handle}",
                    "author_display": display_name,
                    "title": f"[@{handle}] {body.splitlines()[0][:76]}",
                    "content": body,
                    "created_at": created_at,
                    "metadata": {
                        "x_handle": handle,
                        "status_id": tid,
                        "is_official": True,
                        "is_pinned": pinned or bool(posts.get(tid, {}).get("metadata", {}).get("is_pinned")),
                        "via": "x_public_web",
                    },
                }
    if not posts and post_count != 0:
        return None
    recent = sorted(posts.values(), key=lambda post: post["created_at"], reverse=True)
    return {"profile": profile, "posts": recent[:limit]}


def _embedded_tweet(content: Any) -> dict[str, Any]:
    return _object(_object(_object(content).get("tweet_results")).get("result"))


def _embedded_reply_author(tweet: dict[str, Any]) -> dict[str, Any]:
    user = _object(_object(_object(tweet.get("core")).get("user_results")).get("result"))
    profile = _object(user.get("core"))
    return {**profile, "protected": _object(user.get("privacy")).get("protected", False)}


def _parse_public_replies(html: str, handle: str, root_id: str) -> list[dict[str, Any]] | None:
    """Read only the rendered public conversation and prove each reply's path to its root."""
    timeline_found = False
    root_verified = False
    candidates: dict[str, dict[str, Any]] = {}
    for data in _public_packets(html):
        root = _object(_object(data.get("tweet_result_by_rest_id")).get("result"))
        if root.get("rest_id") == root_id and str(_embedded_reply_author(root).get("screen_name", "")).lower() == handle:
            root_verified = True
        timeline = _object(data.get("threaded_conversation_with_injections_v2"))
        instructions = timeline.get("instructions")
        if not isinstance(instructions, list):
            continue
        timeline_found = True
        for step in instructions:
            entries = _object(step).get("entries")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                entry = _object(entry)
                entry_id = str(entry.get("entry_id") or entry.get("entryId") or "")
                content = _object(entry.get("content"))
                if entry_id == f"tweet-{root_id}":
                    item = _embedded_tweet(content.get("content"))
                    if item.get("rest_id") == root_id and str(_embedded_reply_author(item).get("screen_name", "")).lower() == handle:
                        root_verified = True
                elif entry_id.startswith("conversationthread-"):
                    items = content.get("items")
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        tweet = _embedded_tweet(_object(_object(item).get("item")).get("content"))
                        status_id = str(tweet.get("rest_id") or "")
                        if _STATUS_ID.fullmatch(status_id) and status_id != root_id:
                            candidates[status_id] = tweet
    if not timeline_found or not root_verified:
        return None

    # A public conversation can include promoted or unrelated entries. Follow the
    # recorded parent links, including intermediate replies by the monitored author.
    descendants = {root_id}
    for _ in range(len(candidates)):
        additions = {status_id for status_id, tweet in candidates.items()
                     if str(_object(tweet.get("reply_to_results")).get("rest_id") or "") in descendants}
        if additions.issubset(descendants):
            break
        descendants.update(additions)

    replies = []
    for status_id, tweet in candidates.items():
        if status_id not in descendants:
            continue
        details = _object(tweet.get("details"))
        note = _object(_object(tweet.get("note_tweet")).get("note_tweet_results"))
        body = unescape(str(_object(note.get("result")).get("text") or details.get("full_text") or "")).strip()
        try:
            created_at = datetime.fromtimestamp(int(details["created_at_ms"]) / 1_000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        user = _embedded_reply_author(tweet)
        result = _public_thread_reply(
            {"id": status_id, "conversation_id": root_id, "text": body, "author_id": status_id,
             "created_at": created_at, "referenced_tweets": [
                 {"type": "replied_to", "id": _object(tweet.get("reply_to_results")).get("rest_id")},
             ]},
            {status_id: {"username": user.get("screen_name"), "name": user.get("name"), "protected": user["protected"]}},
            {root_id}, handle,
        )
        if result is not None:
            result["metadata"]["via"] = "x_public_thread"
            replies.append(result)
    return replies


class XPublicConnector:
    """Read public X posts from the API, the public profile, or the Reader fallback."""

    def __init__(self, database: Database):
        self.db = database

    def _bearer_token(self) -> str:
        return self.db.get_setting("x_bearer_token", "").strip()

    async def fetch_post_replies(
        self, handle: str, posts: list[dict[str, Any]], *, limit: int = 20,
    ) -> dict[str, Any]:
        """Read recent public user replies in a bounded set of the monitored author's threads."""
        clean_handle = normalize_x_handle(handle).lower()
        if not _HANDLE.fullmatch(clean_handle) or limit <= 0:
            return {"status": "no_posts", "replies": []}

        roots = set()
        for post in posts:
            metadata = _object(post.get("metadata"))
            if normalize_x_handle(post.get("author_handle", "")).lower() != clean_handle or metadata.get("is_repost"):
                continue
            status_id = str(metadata.get("status_id") or "")
            conversation_id = str(metadata.get("conversation_id") or status_id)
            if _STATUS_ID.fullmatch(status_id) and status_id == conversation_id:
                roots.add(status_id)
                if len(roots) == _REPLY_ROOT_LIMIT:
                    break
        if not roots:
            return {"status": "no_posts", "replies": []}
        token = self._bearer_token()
        if token:
            result = await self._fetch_api_replies(clean_handle, roots, limit, token)
            if result["status"] != "unavailable":
                return result

        result = await self._fetch_public_replies(clean_handle, roots, limit)
        if result is not None:
            return result
        return {"status": "unavailable" if token else "needs_credentials", "replies": []}

    async def _fetch_api_replies(self, clean_handle: str, roots: set[str], limit: int, token: str) -> dict[str, Any]:
        thread_query = " OR ".join(f"conversation_id:{status_id}" for status_id in sorted(roots))
        # Recent Search covers replies published in the past seven days, even when the root is older.
        params = {
            "query": f"({thread_query}) is:reply -from:{clean_handle}",
            "max_results": max(10, min(limit, 50)),
            "tweet.fields": "author_id,conversation_id,created_at,referenced_tweets",
            "expansions": "author_id",
            "user.fields": "name,username,protected",
        }
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(f"{X_API_BASE}/tweets/search/recent", headers=headers, params=params)
                response.raise_for_status()
                payload = _object(response.json())
        except (httpx.HTTPError, ValueError):
            return {"status": "unavailable", "replies": []}

        meta = _object(payload.get("meta"))
        data = payload.get("data", [])
        if not meta or not isinstance(data, list):
            return {"status": "unavailable", "replies": []}
        users = _object(payload.get("includes")).get("users") or []
        authors = {str(user.get("id")): user for user in users if isinstance(user, dict)} if isinstance(users, list) else {}
        replies: dict[str, dict[str, Any]] = {}
        incomplete = bool(meta.get("next_token") or payload.get("errors"))
        for post in data:
            reply = _public_thread_reply(_object(post), authors, roots, clean_handle)
            if reply is None:
                incomplete = True
            else:
                replies[reply["external_id"]] = reply
        return {
            "status": "partial" if incomplete or len(replies) > limit else "ok",
            "replies": list(replies.values())[:min(limit, 50)],
        }

    async def _fetch_public_replies(self, handle: str, roots: set[str], limit: int) -> dict[str, Any] | None:
        headers = {"User-Agent": "SignalFirstCRMbot/1.0", "Accept": "text/html"}
        async with httpx.AsyncClient(
            timeout=6.0, limits=httpx.Limits(max_connections=3), headers=headers, follow_redirects=True, max_redirects=3,
        ) as client:
            async def fetch(root_id: str) -> list[dict[str, Any]] | None:
                try:
                    response = await client.get(f"https://x.com/{handle}/status/{root_id}")
                    response.raise_for_status()
                except httpx.HTTPError:
                    return None
                if response.url.scheme != "https" or response.url.host not in {"x.com", "www.x.com"}:
                    return None
                return _parse_public_replies(response.text, handle, root_id)

            targets = sorted(roots, key=int, reverse=True)[:_PUBLIC_REPLY_ROOT_LIMIT]
            samples = await asyncio.gather(*(fetch(root_id) for root_id in targets))
        if all(sample is None for sample in samples):
            return None
        posts = {reply["external_id"]: reply for sample in samples if sample is not None for reply in sample}
        ordered = sorted(posts.values(), key=lambda reply: reply["created_at"], reverse=True)
        return {"status": "partial", "replies": ordered[:min(limit, 50)]}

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
                    "tweet.fields": "conversation_id,created_at,public_metrics,referenced_tweets",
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
                            "conversation_id": str(tw.get("conversation_id") or tid),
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
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", clean_handle):
            return {"ok": False, "profile": {}, "posts": [], "error": "X 账号名无效。"}

        try:
            api_res = await self._fetch_via_x_api(clean_handle, limit=limit)
        except (httpx.HTTPError, ValueError):
            api_res = None
        if api_res is not None:
            return {"ok": True, "via": "x_api_v2", **api_res}

        profile_url = f"https://x.com/{clean_handle}"
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, headers={"User-Agent": "SignalFirstCRMbot/1.0"}) as client:
            try:
                response = await client.get(profile_url, headers={"Accept": "text/html"})
                if response.is_success:
                    parsed = parse_x_public_profile(response.text, clean_handle, limit=limit)
                    if parsed is not None:
                        return {"ok": True, "via": "x_public_web", **parsed}
            except httpx.HTTPError:
                pass
            try:
                response = await client.get(f"{JINA_PREFIX}{profile_url}", headers={"Accept": "text/plain, text/markdown;q=0.9"})
                response.raise_for_status()
                parsed = parse_jina_x_markdown(response.text, clean_handle, limit=limit)
                if parsed["posts"] or parsed["profile"].get("posts_count") == "0":
                    return {"ok": True, "via": "jina_public", **parsed}
            except httpx.HTTPError:
                pass
        raise RuntimeError(f"暂时无法读取 @{clean_handle} 的公开动态。")

    async def fetch_handle_posts(self, handle: str, limit: int = 15) -> list[dict[str, Any]]:
        bundle = await self.fetch_handle_bundle(handle, limit=limit)
        if bundle.get("ok") is False:
            raise ValueError(bundle["error"])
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
