from __future__ import annotations

import asyncio
import re
from collections import deque
from datetime import datetime, timezone
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from ..db import Database

RECOMMENDED_SUBREDDITS: list[dict[str, Any]] = [
    {
        "source_type": "reddit_subreddit",
        "identifier": "r/OpenSourceAI",
        "display_name": "r/OpenSourceAI",
        "description": "开源 AI 工具与本地工作流讨论社区，高频出现 hypit / SVML 与开源视频 Agent 对比",
        "url": "https://www.reddit.com/r/OpenSourceAI",
        "keywords_matched": ["hypit", "Video as Code", "open source"],
    },
    {
        "source_type": "reddit_subreddit",
        "identifier": "r/claudeskills",
        "display_name": "r/claudeskills",
        "description": "Claude Code Skills 生态交流区，讨论 hypit skill 编排与爆款视频复刻流水线",
        "url": "https://www.reddit.com/r/claudeskills",
        "keywords_matched": ["hypit-ai", "Claude Code video", "SVML"],
    },
    {
        "source_type": "reddit_subreddit",
        "identifier": "r/vibecoders_",
        "display_name": "r/vibecoders_",
        "description": "AI 编程与内容自动化创作者社区，关注代码生成短视频与批量变体投放",
        "url": "https://www.reddit.com/r/vibecoders_",
        "keywords_matched": ["Video as Code", "Claude Code video"],
    },
    {
        "source_type": "reddit_subreddit",
        "identifier": "r/ClaudeAI",
        "display_name": "r/ClaudeAI",
        "description": "Claude / Claude Code 主社区，大量开发者分享视频自动化与 CLI 工作流经验",
        "url": "https://www.reddit.com/r/ClaudeAI",
        "keywords_matched": ["Claude Code video", "hypit"],
    },
    {
        "source_type": "reddit_subreddit",
        "identifier": "r/LocalLLaMA",
        "display_name": "r/LocalLLaMA",
        "description": "本地开源模型与 BYOK 视频/语音推理讨论核心阵地（WhisperX / Seedance / 本地渲染）",
        "url": "https://www.reddit.com/r/LocalLLaMA",
        "keywords_matched": ["BYOK", "WhisperX", "hypit"],
    },
]

RECOMMENDED_KEYWORDS: list[dict[str, Any]] = [
    {
        "source_type": "reddit_keyword",
        "identifier": "hypit",
        "display_name": "关键词流: hypit",
        "description": "全站追踪提及 hypit 或 hypit-ai 的新帖与评论",
        "url": "https://www.reddit.com/search/?q=hypit",
    },
    {
        "source_type": "reddit_keyword",
        "identifier": "hypit-ai",
        "display_name": "关键词流: hypit-ai",
        "description": "追踪直接贴出 hypit-ai/hypit 仓库链接的评测与吐槽",
        "url": "https://www.reddit.com/search/?q=hypit-ai",
    },
    {
        "source_type": "reddit_keyword",
        "identifier": "SVML video",
        "display_name": "关键词流: SVML video",
        "description": "追踪 SVML 语法、脚本报错、字幕编排相关讨论",
        "url": "https://www.reddit.com/search/?q=SVML+video",
    },
    {
        "source_type": "reddit_keyword",
        "identifier": "Video as Code",
        "display_name": "关键词流: Video as Code",
        "description": "发现竞品对比（Remotion vs hypit）与潜在商业用户需求",
        "url": "https://www.reddit.com/search/?q=%22Video+as+Code%22",
    },
    {
        "source_type": "reddit_keyword",
        "identifier": "Claude Code video",
        "display_name": "关键词流: Claude Code video",
        "description": "追踪使用 Claude Code 驱动视频自动化的高频创作者",
        "url": "https://www.reddit.com/search/?q=Claude+Code+video",
    },
]


_SUBREDDIT = r"[a-z0-9_]{2,21}"
_SCOPED_SEARCH = re.compile(rf"subreddit:({_SUBREDDIT})\s+(.+)", re.IGNORECASE | re.DOTALL)
_THING_ID = r"[a-z0-9]{1,16}"
_THREAD_PATH = re.compile(rf"/r/({_SUBREDDIT})/comments/({_THING_ID})(?:/[a-z0-9_%-]+)?/?", re.IGNORECASE)
_COMMENT_PATH = re.compile(rf"/r/({_SUBREDDIT})/comments/({_THING_ID})/[a-z0-9_%-]+/({_THING_ID})/?", re.IGNORECASE)
_THREAD_LIMIT = 4
_COMMENTS_PER_THREAD = 8


class RedditReadError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class RedditConnector:
    """Read Reddit listings with the workspace's approved OAuth credentials."""

    def __init__(self, database: Database):
        self.db = database
        self._oauth_token: str | None = None
        self._oauth_expires_at = 0.0
        self._oauth_credentials: tuple[str, str] | None = None
        self._oauth_lock = asyncio.Lock()
        self._rate_limited_until = 0.0

    def _user_agent(self) -> str:
        return self.db.get_setting("reddit_user_agent", "SignalFirstBot/1.0 (by /u/signal_first_dev)")

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self._user_agent(), "Accept": "application/json"}

    def _credentials(self) -> tuple[str, str]:
        return (
            self.db.get_setting("reddit_client_id", "").strip(),
            self.db.get_setting("reddit_client_secret", "").strip(),
        )

    def get_status(self) -> dict[str, bool]:
        return {"oauth_configured": all(self._credentials())}

    def _response_json(self, response: httpx.Response, *, oauth: bool = False, expected: type = dict) -> Any:
        status = response.status_code
        if status == 429:
            seconds = response.headers.get("Retry-After") or response.headers.get("X-Ratelimit-Reset") or "60"
            try:
                delay = max(1.0, float(seconds))
            except ValueError:
                delay = 60.0
            self._rate_limited_until = monotonic() + delay
            raise RedditReadError("Reddit 暂时限制读取频率（HTTP 429）。", status_code=status)
        if status in (401, 403):
            raise RedditReadError(
                f"Reddit 拒绝 OAuth 访问（HTTP {status}）。请检查已获批准的应用凭据和读取权限。",
                status_code=status,
            )
        if not response.is_success:
            action = "OAuth 授权" if oauth else "读取来源"
            raise RedditReadError(f"Reddit {action}失败（HTTP {status}）。", status_code=status)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RedditReadError("Reddit 返回的内容不是有效的 JSON。") from exc
        if not isinstance(payload, expected):
            raise RedditReadError("Reddit 返回了无效的响应。")
        return payload

    async def _get_oauth_token(self, client: httpx.AsyncClient, credentials: tuple[str, str]) -> str:
        async with self._oauth_lock:
            if credentials != self._oauth_credentials:
                self._oauth_credentials = credentials
                self._oauth_token = None
                self._rate_limited_until = 0.0
            if monotonic() < self._rate_limited_until:
                raise RedditReadError("Reddit 暂时限制读取频率（HTTP 429）。", status_code=429)
            if self._oauth_token and monotonic() < self._oauth_expires_at:
                return self._oauth_token
            response = await client.post(
                "https://www.reddit.com/api/v1/access_token",
                auth=credentials,
                data={"grant_type": "client_credentials"},
                headers=self._headers(),
            )
            payload = self._response_json(response, oauth=True)
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise RedditReadError("Reddit 未返回 OAuth 令牌。请检查已获批准的应用凭据。")
            expires_in = payload.get("expires_in")
            lifetime = min(expires_in, 3600) if isinstance(expires_in, (int, float)) else 0
            self._oauth_token = token
            self._oauth_expires_at = monotonic() + max(0, lifetime - 30)
            return token

    async def _read(
        self, client: httpx.AsyncClient, path: str, params: dict[str, Any], *, expected: type = dict,
    ) -> Any:
        credentials = self._credentials()
        if not all(credentials):
            raise RedditReadError("Reddit 需要已获批准的 OAuth 凭据。请在设置中填写 Client ID 和 Client Secret。")
        url = f"https://oauth.reddit.com{path}"
        try:
            headers = self._headers()
            token = await self._get_oauth_token(client, credentials)
            headers["Authorization"] = f"Bearer {token}"
            response = await client.get(url, params=params, headers=headers)
            if response.status_code == 401:
                if token == self._oauth_token:
                    self._oauth_token = None
                token = await self._get_oauth_token(client, credentials)
                headers["Authorization"] = f"Bearer {token}"
                response = await client.get(url, params=params, headers=headers)
            return self._response_json(response, expected=expected)
        except httpx.RequestError as exc:
            raise RedditReadError("暂时无法连接 Reddit。") from exc

    async def _reddit_posts(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if not all(self._credentials()):
            raise RedditReadError("Reddit 需要已获批准的 OAuth 凭据。请在设置中填写 Client ID 和 Client Secret。")
        async with httpx.AsyncClient(timeout=8.0) as client:
            payload = await self._read(client, path, params)
        data = payload.get("data")
        children = data.get("children") if isinstance(data, dict) else None
        if not isinstance(children, list):
            raise RedditReadError("Reddit 返回了无效的帖子列表。")
        posts = []
        for child in children:
            post = child.get("data") if isinstance(child, dict) and child.get("kind", "t3") == "t3" else None
            if not isinstance(post, dict) or not post.get("id") or not post.get("title"):
                continue
            permalink = post.get("permalink")
            if not isinstance(permalink, str) or not permalink.startswith("/r/") or "/comments/" not in permalink:
                continue
            if post.get("removed_by_category") or post.get("selftext") in ("[deleted]", "[removed]"):
                continue
            posts.append(post)
        return posts

    async def _search_posts(self, query: str, sort: str, limit: int) -> list[dict[str, Any]]:
        params = {"q": query, "sort": sort, "limit": limit, "type": "link", "raw_json": 1}
        scope = _SCOPED_SEARCH.fullmatch(query)
        if not scope:
            return await self._reddit_posts("/search", params)
        subreddit, params["q"] = scope.groups()
        params["restrict_sr"] = True
        posts = await self._reddit_posts(f"/r/{subreddit}/search", params)
        return [post for post in posts if self._subreddit(post).lower() == f"r/{subreddit.lower()}"]

    @staticmethod
    def _subreddit(post: dict[str, Any]) -> str:
        subreddit = post.get("subreddit") or post["permalink"].split("/")[2]
        return f"r/{subreddit}"

    async def discover(self, query: str = "hypit") -> dict[str, Any]:
        """Suggest Reddit subscriptions for the requested query."""
        query = query.strip() or "hypit"
        is_hypit = query.lower() == "hypit"
        live_posts: dict[str, dict[str, Any]] = {}
        discovered_subs = {s["identifier"].lower(): dict(s) for s in RECOMMENDED_SUBREDDITS} if is_hypit else {}
        keywords = RECOMMENDED_KEYWORDS if is_hypit else [{
            "source_type": "reddit_keyword",
            "identifier": query,
            "display_name": f"关键词流: {query}",
            "description": f"追踪 Reddit 上符合 {query} 的新帖。",
            "url": f"https://www.reddit.com/search/?{urlencode({'q': query})}",
        }]
        live_reachable = False
        note = "已连接 Reddit 实时检索。"

        search_terms = [query, "Video as Code"] if is_hypit else [query]
        for term in search_terms:
            try:
                posts = await self._search_posts(term, "relevance", 8)
            except RedditReadError as exc:
                note = str(exc)
                break
            live_reachable = True
            for post in posts:
                sub = self._subreddit(post)
                discovered_subs.setdefault(sub.lower(), {
                    "source_type": "reddit_subreddit",
                    "identifier": sub,
                    "display_name": sub,
                    "description": f"通过关键词 '{term}' 实时发现的讨论板块",
                    "url": f"https://www.reddit.com/{sub}",
                    "keywords_matched": [term],
                })
                live_posts.setdefault(post["id"], {
                    "id": post["id"],
                    "subreddit": sub,
                    "title": post["title"],
                    "author": post.get("author") or "unknown",
                    "url": f"https://www.reddit.com{post['permalink']}",
                    "num_comments": post.get("num_comments", 0),
                    "created_utc": post.get("created_utc", 0),
                })

        return {
            "live_reachable": live_reachable,
            "subreddits": list(discovered_subs.values()),
            "keywords": keywords,
            "live_posts": list(live_posts.values()),
            "note": note,
        }

    async def fetch_subreddit_posts(self, subreddit: str, limit: int = 10) -> list[dict[str, Any]]:
        sub_clean = subreddit.strip()
        if sub_clean.lower().startswith("r/"):
            sub_clean = sub_clean[2:]
        if not re.fullmatch(_SUBREDDIT, sub_clean, re.IGNORECASE):
            raise RedditReadError("Reddit subreddit 名称无效。")
        posts = await self._reddit_posts(f"/r/{sub_clean}/new", {"limit": limit, "raw_json": 1})
        return [self._message(post, f"r/{sub_clean}") for post in posts
                if self._subreddit(post).lower() == f"r/{sub_clean.lower()}"]

    async def fetch_keyword_posts(self, keyword: str, limit: int = 8) -> list[dict[str, Any]]:
        keyword = keyword.strip()
        posts = await self._search_posts(keyword, "new", limit)
        return [self._message(post, self._subreddit(post), keyword=keyword) for post in posts]

    async def fetch_post_comments(self, posts: list[dict[str, Any]], *, limit: int = 20) -> dict[str, Any]:
        """Read public comments under the posts from a monitored Reddit listing."""
        if not all(self._credentials()):
            return {"status": "needs_credentials", "comments": []}

        threads: dict[tuple[str, str], dict[str, Any]] = {}
        for post in posts:
            try:
                url = urlsplit(str(post.get("url") or ""))
            except ValueError:
                continue
            if url.scheme != "https" or url.netloc != "www.reddit.com" or url.query or url.fragment:
                continue
            match = _THREAD_PATH.fullmatch(url.path)
            if not match:
                continue
            subreddit, post_id = match.groups()
            if post.get("source_type") != "reddit" or post.get("external_id") != f"reddit_{post_id}":
                continue
            if (post.get("metadata") or {}).get("num_comments") == 0:
                continue
            threads.setdefault((subreddit.lower(), post_id), post)
        limit = min(limit, 20)
        if not threads or limit <= 0:
            return {"status": "no_posts", "comments": []}

        comments: dict[str, dict[str, Any]] = {}
        incomplete = len(threads) > _THREAD_LIMIT
        read_count = 0
        note = ""
        async with httpx.AsyncClient(timeout=8.0) as client:
            for (subreddit, post_id), post in list(threads.items())[:_THREAD_LIMIT]:
                remaining = limit - len(comments)
                if not remaining:
                    incomplete = True
                    break
                try:
                    payload = await self._read(
                        client, f"/r/{subreddit}/comments/{post_id}",
                        {"limit": min(_COMMENTS_PER_THREAD, remaining), "depth": 2, "sort": "new", "raw_json": 1},
                        expected=list,
                    )
                    items, has_more = self._thread_comments(
                        payload, post, subreddit, post_id, min(_COMMENTS_PER_THREAD, remaining),
                    )
                except RedditReadError as exc:
                    note = str(exc)
                    incomplete = True
                    if exc.status_code in (401, 403, 429):
                        break
                    continue
                read_count += 1
                incomplete |= has_more
                for item in items:
                    comments[item["external_id"]] = item
        status = "unavailable" if not read_count else "partial" if incomplete else "ok"
        result = {"status": status, "comments": list(comments.values())}
        if note:
            result["note"] = note
        return result

    @staticmethod
    def _listing_children(listing: Any) -> list[Any] | None:
        data = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(data, dict):
            return None
        items = data.get("children")
        return items if isinstance(items, list) else None

    def _thread_comments(
        self, payload: list[Any], post: dict[str, Any], subreddit: str, post_id: str, limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        roots = self._listing_children(payload[0]) if payload else None
        listing = self._listing_children(payload[1]) if len(payload) > 1 else None
        root = roots[0].get("data") if roots and isinstance(roots[0], dict) and roots[0].get("kind") == "t3" else None
        if (
            not isinstance(root, dict) or root.get("id") != post_id
            or str(root.get("subreddit")).lower() != subreddit or listing is None
        ):
            raise RedditReadError("Reddit 未返回此帖子的评论。")

        root_name = f"t3_{post_id}"
        queue = deque((item, root_name) for item in listing)
        items: dict[str, dict[str, Any]] = {}
        has_more = False
        while queue and len(items) < limit:
            child, parent = queue.popleft()
            if not isinstance(child, dict):
                continue
            if child.get("kind") == "more":
                has_more = True
                continue
            comment = child.get("data")
            if child.get("kind") != "t1" or not isinstance(comment, dict):
                continue
            comment_id = str(comment.get("id") or "")
            if (
                not re.fullmatch(_THING_ID, comment_id)
                or comment.get("link_id") != root_name
                or comment.get("parent_id") != parent
                or str(comment.get("subreddit")).lower() != subreddit
            ):
                continue
            children = self._listing_children(comment.get("replies")) or []
            queue.extend((nested, f"t1_{comment_id}") for nested in children)
            item = self._comment_message(comment, post, str(root["subreddit"]), post_id, comment_id)
            if item:
                items[comment_id] = item

        reported_count = root.get("num_comments")
        truncated = isinstance(reported_count, int) and reported_count > len(items)
        return list(items.values()), has_more or bool(queue) or truncated

    @staticmethod
    def _comment_message(
        comment: dict[str, Any], post: dict[str, Any], subreddit: str, post_id: str, comment_id: str,
    ) -> dict[str, Any] | None:
        author = comment.get("author")
        body = comment.get("body")
        created = comment.get("created_utc")
        if (
            not isinstance(author, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", author)
            or author.lower() == "automoderator"
            or not isinstance(body, str) or not body.strip() or body.strip() in {"[deleted]", "[removed]"}
            or comment.get("removed_by_category")
            or not isinstance(created, (float, int)) or isinstance(created, bool) or created <= 0
        ):
            return None
        try:
            created_iso = datetime.fromtimestamp(created, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return None
        permalink = comment.get("permalink")
        link = _COMMENT_PATH.fullmatch(permalink) if isinstance(permalink, str) else None
        if not link or tuple(part.lower() for part in link.groups()) != (subreddit.lower(), post_id, comment_id):
            permalink = f"/r/{subreddit}/comments/{post_id}/_/{comment_id}/"
        content = body.strip()[:1800]
        parent_id = comment["parent_id"]
        metadata = {
            "subreddit": f"r/{subreddit}",
            "is_comment": True,
            "is_reply": True,
            "parent_url": post["url"],
            "parent_post_id": post_id,
            "parent_post_title": post.get("title") or "",
        }
        if parent_id.startswith("t1_"):
            metadata["parent_comment_id"] = parent_id[3:]
        return {
            "source_type": "reddit",
            "external_id": f"reddit_comment_{comment_id}",
            "channel_name": f"r/{subreddit}",
            "url": f"https://www.reddit.com{permalink}",
            "author_handle": f"u/{author}",
            "author_display": f"u/{author}",
            "title": " ".join(content.split())[:90],
            "content": content,
            "created_at": created_iso,
            "metadata": metadata,
        }

    @staticmethod
    def _message(post: dict[str, Any], subreddit: str, *, keyword: str = "") -> dict[str, Any]:
        created = post.get("created_utc")
        created_iso = (
            datetime.fromtimestamp(created, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            if created else ""
        )
        author = f"u/{post.get('author') or 'unknown'}"
        metadata = {"subreddit": subreddit, "num_comments": post.get("num_comments", 0)}
        if keyword:
            metadata["keyword"] = keyword
        else:
            metadata["ups"] = post.get("ups", 0)
        return {
            "source_type": "reddit",
            "external_id": f"reddit_{post['id']}",
            "channel_name": f"{subreddit} (kw:{keyword})" if keyword else subreddit,
            "url": f"https://www.reddit.com{post['permalink']}",
            "author_handle": author,
            "author_display": author,
            "title": post["title"],
            "content": f"{post['title']}\n\n{(post.get('selftext') or '')[:1500]}".strip(),
            "created_at": created_iso,
            "metadata": metadata,
        }
