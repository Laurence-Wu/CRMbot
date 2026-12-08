from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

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


class RedditConnector:
    """Reddit connector supporting optional OAuth, public JSON search, and resilient local discovery."""

    def __init__(self, database: Database):
        self.db = database
        self._oauth_token: str | None = None

    def _user_agent(self) -> str:
        return self.db.get_setting("reddit_user_agent", "SignalFirstBot/1.0 (by /u/signal_first_dev)")

    async def _get_oauth_token(self) -> str | None:
        cid = self.db.get_setting("reddit_client_id", "").strip()
        csec = self.db.get_setting("reddit_client_secret", "").strip()
        if not cid or not csec:
            return None
        if self._oauth_token:
            return self._oauth_token
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(
                    "https://www.reddit.com/api/v1/access_token",
                    auth=(cid, csec),
                    data={"grant_type": "client_credentials"},
                    headers={"User-Agent": self._user_agent()},
                )
            if resp.status_code == 200:
                self._oauth_token = resp.json().get("access_token")
                return self._oauth_token
        except Exception:
            pass
        return None

    async def _reddit_get(self, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
        token = await self._get_oauth_token()
        if token:
            url = f"https://oauth.reddit.com{path}"
            headers = {"Authorization": f"Bearer {token}", "User-Agent": self._user_agent()}
        else:
            url = f"https://www.reddit.com{path}.json"
            headers = {"User-Agent": self._user_agent(), "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
        return None

    async def discover(self, query: str = "hypit") -> dict[str, Any]:
        """Search Reddit for hypit/SVML/Video-as-Code posts & return recommended Subreddits + keyword streams."""
        live_posts: list[dict[str, Any]] = []
        discovered_subs: dict[str, dict[str, Any]] = {s["identifier"].lower(): dict(s) for s in RECOMMENDED_SUBREDDITS}
        live_reachable = False

        search_queries = [query] if query and query.lower() != "hypit" else ["hypit", "Video as Code", "Claude Code video"]
        for q in search_queries[:2]:
            data = await self._reddit_get("/search", {"q": q, "sort": "relevance", "limit": 8})
            if data and isinstance(data.get("data"), dict):
                live_reachable = True
                for child in data["data"].get("children", []):
                    p = child.get("data", {})
                    sub = p.get("subreddit_name_prefixed") or f"r/{p.get('subreddit', '')}"
                    if sub and sub.lower() not in discovered_subs:
                        discovered_subs[sub.lower()] = {
                            "source_type": "reddit_subreddit",
                            "identifier": sub,
                            "display_name": sub,
                            "description": f"通过关键词 '{q}' 实时发现的活跃讨论板块",
                            "url": f"https://www.reddit.com/{sub}",
                            "keywords_matched": [q],
                        }
                    live_posts.append(
                        {
                            "id": p.get("id", ""),
                            "subreddit": sub,
                            "title": p.get("title", ""),
                            "author": p.get("author", "unknown"),
                            "url": f"https://www.reddit.com{p.get('permalink', '')}",
                            "num_comments": p.get("num_comments", 0),
                            "created_utc": p.get("created_utc", 0),
                        }
                    )

        return {
            "live_reachable": live_reachable,
            "subreddits": list(discovered_subs.values()),
            "keywords": RECOMMENDED_KEYWORDS,
            "live_posts": live_posts,
            "note": (
                "已连接 Reddit 实时检索。"
                if live_reachable
                else "当前网络直连 Reddit 公开 JSON 受限（403/429），已为你整理 hypit 推荐关注板块与关键词流；添加进本地监控池后，配置 Reddit OAuth 或切换网络即自动持续拉取。"
            ),
        }

    async def fetch_subreddit_posts(self, subreddit: str, limit: int = 10) -> list[dict[str, Any]]:
        sub_clean = subreddit.strip()
        if sub_clean.lower().startswith("r/"):
            sub_clean = sub_clean[2:]
        data = await self._reddit_get(f"/r/{sub_clean}/new", {"limit": limit})
        if not data or not isinstance(data.get("data"), dict):
            return []
        out: list[dict[str, Any]] = []
        for child in data["data"].get("children", []):
            p = child.get("data", {})
            created = p.get("created_utc")
            created_iso = (
                datetime.fromtimestamp(created, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                if created
                else ""
            )
            out.append(
                {
                    "source_type": "reddit",
                    "external_id": f"reddit_{p.get('id', '')}",
                    "channel_name": f"r/{sub_clean}",
                    "url": f"https://www.reddit.com{p.get('permalink', '')}",
                    "author_handle": f"u/{p.get('author', 'unknown')}",
                    "author_display": f"u/{p.get('author', 'unknown')}",
                    "title": p.get("title", ""),
                    "content": f"{p.get('title', '')}\n\n{(p.get('selftext') or '')[:1500]}".strip(),
                    "created_at": created_iso,
                    "metadata": {
                        "subreddit": f"r/{sub_clean}",
                        "num_comments": p.get("num_comments", 0),
                        "ups": p.get("ups", 0),
                    },
                }
            )
        return out

    async def fetch_keyword_posts(self, keyword: str, limit: int = 8) -> list[dict[str, Any]]:
        data = await self._reddit_get("/search", {"q": keyword, "sort": "new", "limit": limit})
        if not data or not isinstance(data.get("data"), dict):
            return []
        out: list[dict[str, Any]] = []
        for child in data["data"].get("children", []):
            p = child.get("data", {})
            sub = p.get("subreddit_name_prefixed") or f"r/{p.get('subreddit', 'reddit')}"
            created = p.get("created_utc")
            created_iso = (
                datetime.fromtimestamp(created, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                if created
                else ""
            )
            out.append(
                {
                    "source_type": "reddit",
                    "external_id": f"reddit_{p.get('id', '')}",
                    "channel_name": f"{sub} (kw:{keyword})",
                    "url": f"https://www.reddit.com{p.get('permalink', '')}",
                    "author_handle": f"u/{p.get('author', 'unknown')}",
                    "author_display": f"u/{p.get('author', 'unknown')}",
                    "title": p.get("title", ""),
                    "content": f"{p.get('title', '')}\n\n{(p.get('selftext') or '')[:1500]}".strip(),
                    "created_at": created_iso,
                    "metadata": {"subreddit": sub, "keyword": keyword, "num_comments": p.get("num_comments", 0)},
                }
            )
        return out
