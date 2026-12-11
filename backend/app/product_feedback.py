"""Identify reports about the product in collected messages."""

from __future__ import annotations

import json
import re
from sqlite3 import Connection
from typing import Literal
from urllib.parse import urlsplit

from .projects import platform_for_source


_OFFICIAL_HANDLES = {
    "comfyui": {"comfyui"},
    "hypit": {"hypitai"},
    "kestra": {"kestra_io"},
    "vincentwei1021": {"vincentwei93"},
}
_ACCOUNT = re.compile(r"[^a-z0-9]+")
_TRACKER_PREFIX = re.compile(r"^(?:\[[^\]]+\]\s*)?(?:issue|pr) #\d+:\s*", re.I)
_NEWS = re.compile(
    r"^(?:\[(?:announcement|release|changelog|news)\][\s:–-]*|"
    r"(?:announcement|release notes|changelog|devlog|weekly roundup|what's new)\b|"
    r"(?:we(?:'re| are)\s+)?(?:excited|proud|thrilled) to (?:announce|share|release)|"
    r"introducing\b)|"
    r"\b(?:now (?:available|live|shipping|rolling out|supports?)|"
    r"(?:just|officially) (?:launched|released|shipped)|new release is (?:out|live)|is (?:out now|now integrated))\b|"
    r"现已(?:上线|发布|集成)|正式发布|发布公告|功能上新",
    re.I,
)
_ISSUE_CHANNEL = re.compile(r"\b(?:bug[- _]reports?|product[- _]feedback|feature[- _]requests?)\b|问题反馈|功能建议", re.I)
_ISSUE_LABEL = re.compile(r"\b(?:bug|regression|feature|suggestion|enhancement|support)\b", re.I)
_NEWS_LABEL = re.compile(r"\b(?:announcement|changelog|release notes|marketing|newsletter)\b", re.I)
_FIRST_HAND = re.compile(
    r"\b(?:(?:i|we) (?:am |are |keep |still )?(?:getting|seeing|having|encounter(?:ed)?|cannot|can't|"
    r"couldn't|can't get|have been unable|found a bug|hit an? (?:error|issue))|"
    r"(?:for me|on my (?:machine|system)|since (?:upgrading|updating)|steps to reproduce|"
    r"when i (?:run|open|use|try|click|load|save|export)))\b|"
    r"我(?:这边|遇到|无法|不能)|升级后|复现步骤",
    re.I,
)
_PROBLEM = re.compile(
    r"\b(?:crash(?:ed|es|ing)?|regression|hangs?|hung|freez(?:e|es|ing)|froze|"
    r"fail(?:ed|s|ing|ure)?|errors?|traceback|stack trace|broken|breaking|"
    r"(?:does|do)(?:n't| not) (?:work|load|save|render|start|install|support|recogni[sz]e|respond)|"
    r"(?:(?:is|are)(?:n't| not)|(?:was|were)(?:n't| not)) (?:detected|recogni[sz]ed|loaded|saved|supported)|"
    r"(?:cannot|can't|unable to) (?:use|load|save|render|run|open|export|install|connect|find)|"
    r"not working|stuck|out of memory|memory leak|ignored?|ignores|blank (?:screen|image|frame)|"
    r"too slow|slowdown|unusable|feature requests?|please (?:add|support|allow)|"
    r"should (?:support|allow)|(?:would|could) you (?:add|support|allow)|"
    r"(?:incorrect|wrong) (?:output|result|color|size|order)|reproducible (?:bug|issue|test case))\b|"
    r"崩溃|卡死|卡住|报错|失败|无法|打不开|不支持|不生效|黑屏|内存泄漏|闪退|回归问题|功能请求|希望(?:增加|支持)|建议增加",
    re.I,
)
_RESOLVED_ONLY = re.compile(r"\b(?:no longer|no more|fixed|resolves?|fixes|crash[- ]free|error[- ]free)\b|已修复|已解决", re.I)
_BROADCAST_CHANNEL = re.compile(r"\b(?:announcements?|release[- _]notes|changelog|news)\b|公告|发布动态", re.I)
_SOCIAL = {"x", "discord", "reddit", "telegram", "slack", "matrix"}
_REDDIT_COMMENT_PATH = re.compile(
    r"^/(?:r/[a-z0-9_]+/)?comments/[a-z0-9]+/[^/]+/[a-z0-9]+/?$", re.I,
)
EvidenceKind = Literal["report", "comment"]


def evidence_kind_for_source(source_type: str) -> EvidenceKind:
    return "report" if source_type == "github_issue" else "comment"


def _is_reddit_comment(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in {"http", "https"}
        and port in (None, 443 if parts.scheme == "https" else 80)
        and parts.hostname in {"reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com"}
        and parts.username is None
        and bool(_REDDIT_COMMENT_PATH.fullmatch(parts.path))
    )


def _normalized_account(account: str) -> str:
    return _ACCOUNT.sub("", account.lower().removeprefix("u/").removeprefix("/u/"))


def _official_author(project: str, author: str, source: str, url: str) -> bool:
    official = {_normalized_account(project), *map(_normalized_account, _OFFICIAL_HANDLES.get(project, ()))}
    if _normalized_account(author) in official:
        return True
    if source == "x" and url:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        account, _, remainder = parts.path.lstrip("/").partition("/")
        if parts.hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and remainder.startswith("status/"):
            return _normalized_account(account) in official
    return False


def is_product_feedback(
    project: str, source: str, author: str, channel: str, title: str, content: str, url: str, metadata_json: str,
) -> bool:
    """Keep concrete problems and requests. Source history remains available."""
    platform = platform_for_source(source)
    if source == "github_pr" or (platform in _SOCIAL and _official_author(project, author, platform, url)):
        return False
    if platform == "reddit" and not _is_reddit_comment(url):
        return False
    title = _TRACKER_PREFIX.sub("", title or "").replace("’", "'")
    text = f"{title}\n{(content or '')[:1600]}".replace("’", "'")
    first_hand = bool(_FIRST_HAND.search(text))
    if source == "github_issue":
        try:
            metadata = json.loads(metadata_json or "{}")
            labels = metadata.get("labels", []) if isinstance(metadata, dict) else []
            labels_text = " ".join(label for label in labels if isinstance(label, str)) if isinstance(labels, list) else ""
        except (ValueError, TypeError):
            labels_text = ""
        if _NEWS_LABEL.search(labels_text):
            return False
        return first_hand or bool(_ISSUE_LABEL.search(labels_text)) or not _NEWS.search(title)

    if _BROADCAST_CHANNEL.search(channel or "") and not first_hand:
        return False
    if _NEWS.search(text) and not first_hand:
        return False
    if _RESOLVED_ONLY.search(title) and not first_hand:
        return False
    return bool(_ISSUE_CHANNEL.search(channel or "") or _PROBLEM.search(text))


def register_product_feedback(conn: Connection) -> None:
    conn.create_function("is_product_feedback", 8, is_product_feedback, deterministic=True)


def feedback_condition(alias: str, evidence_kind: EvidenceKind | None = None) -> str:
    fields = ("project_slug", "source_type", "author_handle", "channel_name", "title",
              "sanitized_content", "url", "metadata_json")
    expression = f"is_product_feedback({', '.join(f'{alias}.{field}' for field in fields)})"
    if evidence_kind == "report":
        return f"{alias}.source_type = 'github_issue' AND {expression}"
    if evidence_kind == "comment":
        return f"{alias}.source_type != 'github_issue' AND {expression}"
    return expression
