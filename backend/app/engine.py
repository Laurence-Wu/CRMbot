from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Any, Protocol

from .connectors.beeper import BeeperConnector, _is_matrix_native, classify_beeper_channel, is_wechat_account
from .connectors.discord_conn import DiscordConnector
from .connectors.github_conn import GitHubConnector
from .connectors.reddit_conn import RedditConnector
from .connectors.x_conn import XPublicConnector
from .db import Database, utcnow_iso
from .llm import DeepSeekClient
from .memory import MemoryService
from .product_feedback import EvidenceKind, evidence_kind_for_source, feedback_condition, register_product_feedback
from .projects import infer_link, platform_for_source, source_types_for_platform
from .reply_cards import project_reply_profile
from .sandbox import SANDBOX_MESSAGES, SANDBOX_USERS
from .sanitizer import sanitize_for_llm
from .source_links import format_source_link, signal_source_url

_TOPIC_HAS_SIGNAL = """EXISTS (
    SELECT 1 FROM raw_messages AS signal
    WHERE signal.project_slug = t.project_slug AND signal.topic_id = t.id AND signal.triage_pool = 'signal'
)"""
_TOPIC_BATCH_SIZE = 500
_BOT_MARKER = "\u200b"
_PROJECT_FEED_TYPE = "project_feed"
_GITHUB_FEED_TYPE = "github_feed"
_PLATFORM_LABELS = {"github": "GitHub", "discord": "Discord", "x": "X", "reddit": "Reddit", "slack": "Slack",
                    "telegram": "Telegram", "matrix": "Matrix", "webhook": "Webhook"}
_ENABLED = {"true", "1", "yes", "on"}


class ProjectMessageDelivery(Protocol):
    def __call__(
        self, slug: str, chat_id: str, markdown: str, refresh_view: str | None = None,
    ) -> Awaitable[dict[str, Any]]: ...

MODULE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "runtime-worker": ("windows", "worker", "encodedcommand", ".ps1", "render", "runtime", "crash", "slow", "渲染"),
    "svml-parser": ("svml", "syntax", "line:column", "offset", "parser", "recipe", "script", "行号", "语法"),
    "caption-audio": ("caption", "subtitle", "spanish", "audio", "whisperx", "typography", "paragraph", "字幕", "音频"),
    "byok-providers": ("byok", "seedance", "provider", "api", "model", "draft shot", "wan2.1", "nano banana"),
    "studio-preview": ("studio", "stage", "drag", "resize", "spatial", "preview", "手柄"),
    "cli-publish": ("tiktok", "auto-post", "auto-publish", "oauth", "publish", "cli"),
    "security-deps": ("security", "advisory", "dependency", "cve", "vulnerability"),
}

CLUSTER_SEEDS: list[dict[str, Any]] = [
    {
        "key": "win_worker",
        "keywords": ("encodedcommand", "windows worker", "runtime worker", "windows", ".ps1"),
        "title": "Windows Runtime Worker 启动 8-19s 后异常退出（-EncodedCommand 限制）",
        "summary": "多位 Windows 11 用户反馈批量渲染时本地 Worker 因 PowerShell -EncodedCommand 命令行超限在 8-19 秒内崩溃；社区贡献者已提交 PR #514 改为临时 .ps1 脚本启动。",
        "module": "runtime-worker",
    },
    {
        "key": "svml_line_col",
        "keywords": ("line:column", "character offset", "char offset", "行号", "字符偏移", "syntax error"),
        "title": "SVML 语法错误把字符偏移量输出为行号，导致 Agent 修复循环出错",
        "summary": "Discord 核心开发者与 X 商用创作者均反馈 SVML 报错行号实为字符偏移量，误导 Claude Code 定位；已有 PR #535/#536 修复为标准 line:column 诊断。",
        "module": "svml-parser",
    },
    {
        "key": "byok_draft_provider",
        "keywords": ("seedance", "byok", "draft shot", "draft-shot", "pre-priced", "nano banana", "ai/ml api"),
        "title": "新增低成本 BYOK 草稿镜头 Provider（Seedance Mini / 自定义端点）",
        "summary": "商用与多变体投放用户希望在正式高成本渲染前接入低价 BYOK 草稿模型（如 Seedance Mini / 本地模型）以控制批量试错预算。",
        "module": "byok-providers",
    },
    {
        "key": "tiktok_autopost",
        "keywords": ("tiktok", "auto-publish", "auto-post"),
        "title": "CLI 内置 TikTok 自动发布 OAuth 诉求（单人跨 3 渠道重复提交）",
        "summary": "用户提议在 hypit CLI 中内置 TikTok OAuth 自动上传发布 100 条变体；需注意经 One-ID 去重后仅 1 位独立发言人在 Discord/X/Reddit 重复发帖。",
        "module": "cli-publish",
    },
    {
        "key": "studio_spatial_handles",
        "keywords": ("resize handle", "stage drag", "spatial frame", "缩放手柄", "preview stage"),
        "title": "Studio 预览舞台增加空间框坐标微调手柄（边界议题：非时间轴 GUI）",
        "summary": "用户与 PR #528 提出在静态预览画面上提供轻量级拖拽/缩放手柄以回填 SVML 空间坐标，区别于 NON-GOAL 中的传统时间轴剪辑器。",
        "module": "studio-preview",
    },
]


class SignalEngine:
    """Objective First-Pass Triage, 7 Objective Dimensions (zero black-box score), Cross-Channel Consolidation, Snooze/Re-surface, and Safe Drafts."""

    def __init__(
        self,
        database: Database,
        llm: DeepSeekClient,
        memory: MemoryService,
        beeper: BeeperConnector,
        github: GitHubConnector,
        reddit: RedditConnector,
        x_public: XPublicConnector | None = None,
        discord: DiscordConnector | None = None,
    ):
        self.db = database
        self.llm = llm
        self.memory = memory
        self.beeper = beeper
        self.github = github
        self.reddit = reddit
        self.x_public = x_public or XPublicConnector(database)
        self.discord = discord or DiscordConnector(database)
        self.send_project_message: ProjectMessageDelivery | None = None
        self._beeper_delivery_lock = asyncio.Lock()

    def _detect_module(self, text: str, metadata: dict[str, Any]) -> str:
        if metadata.get("module"):
            return str(metadata["module"])
        low = text.lower()
        for mod, kws in MODULE_KEYWORDS.items():
            if any(k in low for k in kws):
                return mod
        return "core"

    async def triage_message(
        self,
        title: str,
        content: str,
        source_type: str,
        metadata: dict[str, Any],
        project_slug: str = "hypit",
    ) -> dict[str, Any]:
        """Objective 3-pool triage: noise | support_faq | signal. Uses agent_01/LLM if configured, else deterministic rules."""
        active_rules = self.memory.list_rules(include_history=False, project_slug=project_slug)
        combined = f"{title} {content}".strip()
        low = combined.lower()
        similar_cases = self.memory.find_similar_cases(combined, limit=2, project_slug=project_slug)
        group = self.db.get_project_group(project_slug) or self.db.get_active_project_group()
        project_label = group.get("name") or project_slug
        project_desc = group.get("description") or project_label

        # Deterministic hard-rule check first (fast & transparent Constitution enforcement)
        if metadata.get("suspected_ai_slop"):
            return {
                "pool": "noise",
                "reason": "命中规则：疑似 AI 模板批量水 PR（仅改 README/标点且无测试）",
                "method": "rules",
                "is_borderline": False,
                "hit_non_goal": False,
            }

        for rule in active_rules:
            # Only enforce hypit-specific default NON_GOALS on hypit project
            if rule.get("rule_key") == "non_goal_drag_timeline_gui" and project_slug != "hypit":
                continue
            kws = [k.lower() for k in rule.get("pattern_keywords", []) if k]
            matched = [k for k in kws if k in low]
            if not matched:
                continue
            rtype = rule["rule_type"]
            if rtype == "non_goal":
                # Protect explicit disclaimers like 'not asking for a timeline gui'
                if "not asking for" in low or "不是时间轴" in low or "非时间轴" in low:
                    return {
                        "pool": "signal",
                        "reason": f"灰区边界样本：提及 {matched[0]} 但显式声明非时间轴 GUI，保留待主理人抽检",
                        "method": "rules",
                        "is_borderline": True,
                        "hit_non_goal": False,
                    }
                return {
                    "pool": "noise",
                    "reason": f"命中 NON_GOALS 红线（{rule['title']} · 关键词: {matched[0]}）",
                    "method": "rules",
                    "is_borderline": False,
                    "hit_non_goal": True,
                }
            if rtype == "triage_noise":
                return {
                    "pool": "noise",
                    "reason": f"命中拦截规则（{rule['title']} · 关键词: {matched[0]}）",
                    "method": "rules",
                    "is_borderline": False,
                    "hit_non_goal": False,
                }
            if rtype == "triage_faq":
                return {
                    "pool": "support_faq",
                    "reason": f"归入使用支持/FAQ 频次池（{rule['title']} · 关键词: {matched[0]}）",
                    "method": "rules",
                    "is_borderline": False,
                    "hit_non_goal": False,
                }

        # Try LLM triage for non-obvious items (sanitized inside llm.py)
        rules_summary = "\n".join(f"- [{r['rule_type']}] {r['title']}: {r['rule_text']}" for r in active_rules[:10])
        cases_summary = "\n".join(
            f"- 判例({c['founder_verdict']}): {c['sample_text'][:120]} ({c['rationale']})" for c in similar_cases
        )
        sys_prompt = (
            f"You are an objective signal triage filter for project '{project_label}' ({project_desc}). "
            "NEVER give a subjective score or quality rating. "
            "Classify strictly into one of 3 pools: 'noise', 'support_faq', or 'signal'. "
            "Also flag is_borderline=true if it sits on a gray boundary worth a 3-second founder spot check. "
            "Write reason as one short, factual sentence in plain Chinese. Use a concrete fact from the input. "
            "Return JSON: {\"pool\": \"noise|support_faq|signal\", \"reason\": \"Chinese sentence\", \"is_borderline\": bool, \"hit_non_goal\": bool}."
        )
        user_prompt = (
            f"Project: {project_label}\n"
            f"Active Constitution Rules:\n{rules_summary}\n\n"
            f"Similar Episodic Precedents:\n{cases_summary or 'None'}\n\n"
            f"Source: {source_type}\nTitle: {title}\nContent: {content[:1200]}"
        )
        llm_res = await self.llm.chat_json(sys_prompt, user_prompt, max_tokens=220, prose_fields=("reason",))
        if llm_res and llm_res.get("pool") in ("noise", "support_faq", "signal"):
            provider = self.llm.get_provider_name()
            return {
                "pool": llm_res["pool"],
                "reason": str(llm_res.get("reason") or "模型未提供分类理由。"),
                "method": provider,
                "is_borderline": bool(llm_res.get("is_borderline", metadata.get("borderline", False))),
                "hit_non_goal": bool(llm_res.get("hit_non_goal", False)),
            }

        # Deterministic fallback when DeepSeek key is absent or invalid
        is_borderline = bool(metadata.get("borderline", False))
        if len(combined) < 16 and source_type in ("discord", "x"):
            return {
                "pool": "noise",
                "reason": "极短无上下文发言，规则兜底归入纯噪音",
                "method": "rules",
                "is_borderline": True,
                "hit_non_goal": False,
            }
        if any(k in low for k in ("hosted team", "云托管", "enterprise license", "kinda slow")):
            return {
                "pool": "signal",
                "reason": "灰区边界信号：缺乏完整复现或触及定位边界，标记供灰区盲盒抽检",
                "method": "rules",
                "is_borderline": True,
                "hit_non_goal": "hosted" in low,
            }
        return {
            "pool": "signal",
            "reason": "包含具体报错、功能诉求或实质代码/PR 改动，客观保留为有效信号",
            "method": "rules",
            "is_borderline": is_borderline,
            "hit_non_goal": False,
        }

    def _find_or_create_topic(
        self,
        conn: Any,
        title: str,
        content: str,
        module: str,
        created_at: str,
        project_slug: str = "hypit",
    ) -> int:
        low = f"{title} {content}".lower()
        if project_slug == "hypit":
            for seed in CLUSTER_SEEDS:
                if any(kw in low for kw in seed["keywords"]):
                    existing = conn.execute(
                        "SELECT id FROM topics WHERE title = ? AND project_slug = ?",
                        (seed["title"], project_slug),
                    ).fetchone()
                    if existing:
                        return int(existing["id"])
                    now = utcnow_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO topics (project_slug, title, summary, module, status, created_at, updated_at, last_activity_at)
                        VALUES (?, ?, ?, ?, 'active', ?, ?, ?)
                        """,
                        (project_slug, seed["title"], seed["summary"], seed["module"], now, now, created_at or now),
                    )
                    return int(cur.lastrowid)

        # Token Jaccard similarity against existing active/snoozed topics within the same project
        tokens = set(re.findall(r"[a-z0-9_\u4e00-\u9fff]{3,}", low))
        existing_topics = conn.execute(
            "SELECT id, title, summary, module FROM topics WHERE project_slug = ?",
            (project_slug,),
        ).fetchall()
        best_id = None
        best_overlap = 0
        for t in existing_topics:
            t_tokens = set(re.findall(r"[a-z0-9_\u4e00-\u9fff]{3,}", f"{t['title']} {t['summary']}".lower()))
            overlap = len(tokens & t_tokens)
            if overlap >= 4 and overlap > best_overlap:
                best_overlap = overlap
                best_id = int(t["id"])
        if best_id:
            return best_id

        now = utcnow_iso()
        clean_title = (title or content[:72]).strip()
        if len(clean_title) > 90:
            clean_title = clean_title[:87] + "..."
        summary = content.strip().replace("\n", " ")[:220]
        cur = conn.execute(
            """
            INSERT INTO topics (project_slug, title, summary, module, status, created_at, updated_at, last_activity_at)
            VALUES (?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (project_slug, clean_title, summary, module, now, now, created_at or now),
        )
        return int(cur.lastrowid)

    def recompute_topic_dimensions(self, topic_id: int) -> dict[str, Any] | None:
        """Compute the 7 objective dimensions strictly from facts (NEVER a black-box score) and check snooze re-surface."""
        with self.db.connect() as conn:
            topic = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not topic:
                return None
            msgs = conn.execute(
                """
                SELECT rm.*, cu.display_name AS cu_name, cu.role_badges_json, cu.is_priority_watch, cu.aliases_json
                FROM raw_messages rm
                LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id AND rm.project_slug = cu.project_slug
                WHERE rm.topic_id = ? AND rm.project_slug = ? AND rm.triage_pool = 'signal'
                ORDER BY rm.created_at DESC
                """,
                (topic_id, topic["project_slug"]),
            ).fetchall()
            if not msgs:
                return None

            unique_user_ids = {m["canonical_user_id"] or m["author_handle"] for m in msgs}
            channels = sorted({self._norm_channel_label(m["source_type"]) for m in msgs})
            total_mentions = len(msgs)
            unique_users_count = len(unique_user_ids)
            channels_count = len(channels)

            # 1. 证据完整度
            evidence_tags: list[str] = []
            for m in msgs:
                meta = json.loads(m["metadata_json"] or "{}")
                txt = (m["original_content"] or "").lower()
                if meta.get("has_svml") or "svml" in txt or "<" in txt and "/>" in txt:
                    evidence_tags.append("含 SVML/代码")
                if meta.get("has_logs") or "error" in txt or "exit code" in txt or "报错" in txt or "日志" in txt:
                    evidence_tags.append("含报错/日志")
                if meta.get("env_info") or any(os_k in txt for os_k in ("windows 11", "macos", "node 2", "powershell")):
                    evidence_tags.append("含环境信息")
                if m["source_type"] == "github_pr":
                    evidence_tags.append("附可验证代码 Diff")
            evidence_tags = sorted(set(evidence_tags))
            evidence_level = "完整（" + " / ".join(evidence_tags) + "）" if evidence_tags else "缺少复现日志/环境上下文"

            # 2. 独立影响广度 (strict unique users x channels; call out single-user cross-posting!)
            spam_warning = ""
            if unique_users_count == 1 and total_mentions >= 2 and channels_count >= 2:
                spam_warning = f"（防刷屏提示：同 1 人在 {channels_count} 个渠道发了 {total_mentions} 次，按 1 人计）"
            reach_text = f"{unique_users_count} 位独立用户 × {channels_count} 个渠道（共 {total_mentions} 条提及）{spam_warning}"

            # 3. 可处理层级
            mod = topic["module"]
            if mod in ("runtime-worker", "svml-parser", "caption-audio"):
                layer = "核心引擎缺陷 / 稳定性"
            elif mod in ("byok-providers", "cli-publish", "studio-preview"):
                layer = "新需求拓展 / 生态边界"
            elif mod == "docs-skills":
                layer = "文档 / Skill 可解"
            else:
                layer = "环境兼容 / 通用议题"

            # 4. 客观身份证明
            identities: list[str] = []
            has_priority_user = False
            for m in msgs:
                meta = json.loads(m["metadata_json"] or "{}")
                badges = json.loads(m["role_badges_json"] or "[]")
                identities.extend(badges)
                if m["is_priority_watch"]:
                    has_priority_user = True
                if meta.get("author_prior_merged_prs", 0) > 0:
                    identities.append(f"历史 PR 贡献者（已合 {meta['author_prior_merged_prs']} 个 PR）")
                if meta.get("has_published_video"):
                    identities.append("贴过真实成片产出")
                if meta.get("commercial_user"):
                    identities.append("商用场景用户")
            identities = sorted(set(identities)) or ["普通社区反馈者"]
            if has_priority_user and "主理人重点关注" not in identities:
                identities.insert(0, "主理人重点关注")

            # 5. 与现有资产碰撞
            pr_numbers: list[int] = []
            issue_numbers: list[int] = []
            collisions: list[str] = []
            for m in msgs:
                meta = json.loads(m["metadata_json"] or "{}")
                if meta.get("pr_number"):
                    pr_numbers.append(int(meta["pr_number"]))
                if meta.get("issue_number"):
                    issue_numbers.append(int(meta["issue_number"]))
                if "non_goals" in (m["triage_reason"] or "").lower():
                    collisions.append("临近 NON_GOALS 红线")
            pr_numbers = sorted(set(pr_numbers))
            issue_numbers = sorted(set(issue_numbers))
            if pr_numbers:
                collisions.append(f"已关联 Open PR #{', #'.join(str(n) for n in pr_numbers)}")
            if issue_numbers:
                collisions.append(f"已关联 Open Issue #{', #'.join(str(n) for n in issue_numbers)}")
            collision_text = "；".join(collisions) if collisions else "暂无已有 PR/Issue 碰撞（新议题）"

            # 6. PR 客观改动指纹
            pr_fingerprints: list[str] = []
            for m in msgs:
                if m["source_type"] == "github_pr":
                    meta = json.loads(m["metadata_json"] or "{}")
                    add = meta.get("additions", 0)
                    dele = meta.get("deletions", 0)
                    files = meta.get("changed_files", 0)
                    tests = "含测试" if meta.get("has_tests") else "无测试"
                    docs = "仅文档" if meta.get("docs_only") else "含源码改动"
                    slop = "⚠️ 疑似 AI 模板水 PR" if meta.get("suspected_ai_slop") else "非模板水 PR"
                    pr_fingerprints.append(f"PR #{meta.get('pr_number', '?')}: +{add}/-{dele} ({files} 文件, {docs}, {tests}, {slop})")
            pr_fp_text = " | ".join(pr_fingerprints) if pr_fingerprints else "当前无关联 PR 代码改动"

            # 7. 时间节奏特征
            has_regression = any(json.loads(m["metadata_json"] or "{}").get("regression_after_release") for m in msgs)
            if has_regression or (unique_users_count >= 2 and channels_count >= 2):
                rhythm = "发版后多渠道集中爆发 / 回归信号"
            elif total_mentions >= 2:
                rhythm = "持续复现讨论"
            else:
                rhythm = "首次冒头"

            dimensions = {
                "evidence_completeness": {"label": "证据完整度", "value": evidence_level, "tags": evidence_tags, "has_context": bool(evidence_tags)},
                "independent_reach": {
                    "label": "独立影响广度",
                    "value": reach_text,
                    "unique_users": unique_users_count,
                    "channel_count": channels_count,
                    "channels": channels,
                    "total_mentions": total_mentions,
                    "single_user_crosspost": bool(spam_warning),
                },
                "actionability_layer": {"label": "可处理层级", "value": layer},
                "objective_identity": {"label": "客观身份证明", "value": " · ".join(identities), "badges": identities, "has_priority_user": has_priority_user},
                "existing_asset_collision": {"label": "与现有资产碰撞", "value": collision_text, "pr_numbers": pr_numbers, "issue_numbers": issue_numbers},
                "pr_diff_fingerprint": {"label": "PR 客观改动指纹", "value": pr_fp_text, "has_pr": bool(pr_fingerprints)},
                "temporal_rhythm": {"label": "时间节奏特征", "value": rhythm},
            }

            latest_ts = max((m["created_at"] or m["ingested_at"]) for m in msgs)
            status = topic["status"]
            resurface_note = topic["resurface_note"] or ""

            # Check Snooze -> Re-surface threshold wake-up
            if status == "snoozed":
                mention_delta_th = int(self.db.get_setting("snooze_mention_threshold", "2") or "2")
                chan_th = int(self.db.get_setting("snooze_channel_threshold", "2") or "2")
                delta_users = unique_users_count - int(topic["snooze_baseline_users"] or 0)
                delta_chans = channels_count - int(topic["snooze_baseline_channels"] or 0)
                if delta_users >= mention_delta_th or (channels_count >= chan_th and delta_chans >= 1):
                    status = "resurfaced"
                    resurface_note = (
                        f"热度新增长自动唤醒：休眠后新增 +{max(delta_users, 0)} 位独立用户，"
                        f"已扩散至 {channels_count} 个渠道（{', '.join(channels)}）"
                    )

            now = utcnow_iso()
            conn.execute(
                """
                UPDATE topics
                SET dimensions_json = ?, linked_pr_numbers_json = ?, status = ?, resurface_note = ?, updated_at = ?, last_activity_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(dimensions, ensure_ascii=False),
                    json.dumps(pr_numbers),
                    status,
                    resurface_note,
                    now,
                    latest_ts,
                    topic_id,
                ),
            )
            return dimensions

    def _norm_channel_label(self, source_type: str) -> str:
        mapping = {
            "discord": "Discord",
            "x": "X",
            "reddit": "Reddit",
            "github_pr": "GitHub PR",
            "github_issue": "GitHub Issue",
        }
        return mapping.get(source_type, source_type)

    async def ingest_message(
        self, item: dict[str, Any], is_sandbox: bool = False, project_slug: str | None = None
    ) -> dict[str, Any]:
        slug = (project_slug if project_slug is not None else item.get("project_slug") or "hypit").strip().lower()
        source_type = item["source_type"]
        external_id = item["external_id"]
        identity = (slug, source_type, external_id)
        existing_sql = "SELECT id, topic_id FROM raw_messages WHERE project_slug = ? AND source_type = ? AND external_id = ?"
        with self.db.connect() as conn:
            if not conn.execute("SELECT 1 FROM project_groups WHERE slug = ?", (slug,)).fetchone():
                raise ValueError(f"未找到项目组: {slug}")
            exists = conn.execute(existing_sql, identity).fetchone()
            if exists:
                return {"inserted": False, "id": int(exists["id"]), "topic_id": exists["topic_id"]}

        title = item.get("title", "")
        content = item.get("content", "")
        sanitized = sanitize_for_llm(content)
        metadata = item.get("metadata") or {}
        created_at = item.get("created_at") or utcnow_iso()
        now = utcnow_iso()

        role_badges: list[str] = []
        if metadata.get("author_prior_merged_prs", 0) > 0:
            role_badges.append("历史 PR 贡献者")
        if metadata.get("has_published_video"):
            role_badges.append("贴过真实成片产出")
        if metadata.get("commercial_user"):
            role_badges.append("商用场景用户")

        user_id = self.memory.resolve_or_create_user(
            channel=source_type,
            handle=item.get("author_handle", "unknown"),
            display_name=item.get("author_display") or item.get("author_handle", "unknown"),
            role_badges=role_badges,
            project_slug=slug,
        )

        triage = await self.triage_message(title, content, source_type, metadata, project_slug=slug)
        pool = triage["pool"]
        module = self._detect_module(f"{title} {content}", metadata)
        if module == "core" and metadata.get("repo") and "/" in str(metadata["repo"]):
            # For multi-repo monitors like vincentwei1021, use the repo name as module tag
            if slug != "hypit":
                module = str(metadata["repo"]).split("/", 1)[1][:28]

        topic_id: int | None = None
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(existing_sql, identity).fetchone()
            if exists:
                return {"inserted": False, "id": int(exists["id"]), "topic_id": exists["topic_id"]}
            if pool == "signal":
                topic_id = self._find_or_create_topic(
                    conn, title, content, module, created_at, project_slug=slug
                )
            cur = conn.execute(
                """
                INSERT INTO raw_messages
                (project_slug, source_type, external_id, channel_name, chat_id, url, author_handle, author_display,
                 canonical_user_id, title, original_content, sanitized_content, triage_pool, triage_reason,
                 triage_method, is_borderline, topic_id, metadata_json, is_sandbox, created_at, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    source_type,
                    external_id,
                    item.get("channel_name", source_type),
                    item.get("chat_id", ""),
                    item.get("url", ""),
                    item.get("author_handle", "unknown"),
                    item.get("author_display") or item.get("author_handle", "unknown"),
                    user_id,
                    title,
                    content,
                    sanitized,
                    pool,
                    triage["reason"],
                    triage["method"],
                    1 if triage["is_borderline"] else 0,
                    topic_id,
                    json.dumps(metadata, ensure_ascii=False),
                    1 if is_sandbox else 0,
                    created_at,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
            if pool == "signal":
                conn.execute("UPDATE canonical_users SET signal_count = signal_count + 1 WHERE id = ?", (user_id,))
            elif pool == "noise":
                conn.execute("UPDATE canonical_users SET noise_count = noise_count + 1 WHERE id = ?", (user_id,))

        if topic_id is not None:
            self.recompute_topic_dimensions(topic_id)
        return {"inserted": True, "id": msg_id, "pool": pool, "topic_id": topic_id}

    async def load_sandbox(self, *, project_slug: str = "hypit") -> dict[str, Any]:
        """One-click import of high-fidelity hypit 4-channel sandbox dataset (Discord + X + GitHub PR + Reddit)."""
        now = utcnow_iso()
        with self.db.connect() as conn:
            for u in SANDBOX_USERS:
                existing = conn.execute(
                    "SELECT id FROM canonical_users WHERE project_slug = ? AND display_name = ? AND invalidated_at IS NULL",
                    (project_slug, u["display_name"]),
                ).fetchone()
                if not existing:
                    conn.execute(
                        """
                        INSERT INTO canonical_users (project_slug, display_name, aliases_json, role_badges_json, is_priority_watch, valid_from)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project_slug,
                            u["display_name"],
                            json.dumps(u["aliases"], ensure_ascii=False),
                            json.dumps(u["role_badges"], ensure_ascii=False),
                            u["is_priority_watch"],
                            now,
                        ),
                    )

        inserted = 0
        by_pool = {"signal": 0, "support_faq": 0, "noise": 0}
        for msg in SANDBOX_MESSAGES:
            res = await self.ingest_message(msg, is_sandbox=True, project_slug=project_slug)
            if res["inserted"]:
                inserted += 1
                by_pool[res["pool"]] = by_pool.get(res["pool"], 0) + 1
        return {"ok": True, "inserted": inserted, "total_sandbox_items": len(SANDBOX_MESSAGES), "by_pool": by_pool}

    def _beeper_msgs_to_items(
        self,
        raw_msgs: list[dict[str, Any]],
        *,
        channel_type: str,
        chat_id: str,
        channel_name: str,
        now: str,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for m in raw_msgs:
            if m.get("isSender") or m.get("isDeleted") or m.get("isPending") or not m.get("id") or not m.get("text"):
                continue
            items.append(
                {
                    "source_type": channel_type,
                    "external_id": f"beeper_{chat_id}_{m.get('id')}",
                    "channel_name": channel_name,
                    "chat_id": chat_id,
                    "url": "",
                    "author_handle": m.get("senderID") or m.get("senderName") or "unknown",
                    "author_display": m.get("senderName") or m.get("senderID") or "unknown",
                    "title": (m.get("fullTitle") or m.get("text", ""))[:72],
                    "content": m.get("text", ""),
                    "created_at": m.get("timestamp") or now,
                    "metadata": {"beeper_account_id": m.get("accountID", ""), "via": "beeper"},
                }
            )
        return items

    async def sync_monitored_sources(
        self, *, project_slug: str | None = None, push_github_feed: bool = True
    ) -> dict[str, Any]:
        """Sync enabled monitored sources (all projects or a specific project_slug) across GitHub repos/users, X public, Discord server, Reddit, and Beeper (strictly ignoring WeChat)."""
        target_slug = project_slug.strip().lower() if project_slug else None
        with self.db.connect() as conn:
            if target_slug:
                sources = conn.execute(
                    "SELECT * FROM monitored_sources WHERE enabled = 1 AND project_slug = ? ORDER BY id ASC",
                    (target_slug,),
                ).fetchall()
            else:
                sources = conn.execute(
                    "SELECT * FROM monitored_sources WHERE enabled = 1 ORDER BY id ASC"
                ).fetchall()

        all_groups = {g["slug"]: g for g in self.db.list_project_groups()}
        explicit_beeper_chats: dict[tuple[str, str], set[str]] = {}
        for source in sources:
            identifier = (source["identifier"] or "").strip()
            if source["source_type"] in {"beeper_discord", "beeper_x"} and identifier.startswith("!"):
                slug = (source["project_slug"] or "hypit").strip().lower()
                explicit_beeper_chats.setdefault((slug, source["source_type"]), set()).add(identifier)
        beeper_disc_cache: dict[str, dict[str, Any]] = {}
        notifying = [
            slug
            for slug, group in all_groups.items()
            if push_github_feed and group.get("demo_chat_id") and (target_slug is None or target_slug == slug)
            and self.project_notifications_enabled(slug)
        ]
        for slug in notifying:
            self._project_feed_start(slug)

        summary: dict[str, Any] = {
            "project_slug": target_slug or "all",
            "synced_sources": [],
            "inserted": 0,
            "platforms": {},
            "errors": [],
        }
        now = utcnow_iso()
        for src in sources:
            pslug = (src["project_slug"] or "hypit").strip().lower()
            group = all_groups.get(pslug) or self.db.get_active_project_group()
            group_keywords = [k.lower() for k in (group.get("keywords") or []) if k.strip()] or [pslug]

            stype = src["source_type"]
            summary["platforms"].setdefault(platform_for_source(stype), {"fetched": 0, "inserted": 0})
            ident = (src["identifier"] or "").strip()
            src_meta = json.loads(src["metadata_json"] or "{}")
            updated_meta: dict[str, Any] | None = None
            source_note = ""
            fetched: list[dict[str, Any]] = []
            try:
                if stype == "github_repo":
                    fetched = await self.github.fetch_repo_signals(ident, limit_prs=6, limit_issues=8, project_slug=pslug)
                elif stype == "github_user":
                    bundle = await self.github.fetch_user_all_repos_signals(ident, limit=25, enrich_prs=6, project_slug=pslug)
                    fetched = list(bundle.get("items") or [])
                    ov = bundle.get("overview") or {}
                    updated_meta = {
                        **src_meta,
                        "username": ov.get("username", ident),
                        "total_repos": ov.get("total_repos", 0),
                        "non_fork_repos": ov.get("non_fork_repos", 0),
                        "total_stars": ov.get("total_stars", 0),
                        "open_issues_sum": ov.get("open_issues_sum", 0),
                        "total_open_matches": bundle.get("total_open_matches", len(fetched)),
                        "top_repos": ov.get("top_repos", [])[:15],
                    }
                    source_note = (
                        f"全仓库监控：{ov.get('total_repos', 0)} 个仓库（{ov.get('non_fork_repos', 0)} 原创 · "
                        f"{ov.get('total_stars', 0):,}★ · {bundle.get('total_open_matches', len(fetched))} 个 Open Issue/PR）"
                    )
                elif stype == "x_handle":
                    bundle = await self.x_public.fetch_handle_bundle(ident, limit=15)
                    if bundle.get("ok") is False:
                        raise ValueError(bundle["error"])
                    fetched = list(bundle.get("posts") or [])
                    prof = bundle.get("profile") or {}
                    updated_meta = {**src_meta}
                    for pk in ("followers", "posts_count", "bio", "display_name"):
                        if prof.get(pk) not in (None, ""):
                            updated_meta[pk] = prof[pk]
                    updated_meta["via"] = bundle.get("via", "jina_public")
                    source_note = f"@{ident}"
                elif stype == "discord_server":
                    bundle = await self.discord.fetch_server_bundle(ident, metadata=src_meta)
                    if bundle.get("ok") is False:
                        raise RuntimeError(bundle.get("note") or "暂时无法读取 Discord 频道。")
                    fetched = list(bundle.get("messages") or [])
                    updated_meta = {**src_meta, **(bundle.get("metadata") or {})}
                    updated_meta["sync_mode"] = bundle.get("mode", "metadata_and_beeper")
                    source_note = bundle.get("note", "")
                elif stype == "reddit_subreddit":
                    fetched = await self.reddit.fetch_subreddit_posts(ident, limit=8)
                elif stype == "reddit_keyword":
                    fetched = await self.reddit.fetch_keyword_posts(ident, limit=6)
                elif stype in ("beeper_discord", "beeper_x"):
                    channel_type = "discord" if stype == "beeper_discord" else "x"
                    if ident.lower() == "auto":
                        q_key = group_keywords[0]
                        if q_key not in beeper_disc_cache:
                            beeper_disc_cache[q_key] = await self.beeper.discover_chats(query=q_key)
                        discovery = beeper_disc_cache[q_key]
                        if discovery.get("authenticated") is False:
                            raise RuntimeError(discovery.get("message") or "Beeper 尚未连接。")
                        bound = explicit_beeper_chats.get((pslug, stype), set())
                        matched_chats = [
                            c for c in (discovery.get("items") or [])
                            if c.get("channel") == channel_type and c.get("identifier") and c["identifier"] not in bound
                            and any(kw in f"{c.get('display_name', '')} {c.get('description', '')}".lower() for kw in group_keywords)
                        ][:10]
                        readable_channels = []
                        for ch_item in matched_chats:
                            cid = str(ch_item["identifier"])
                            channel_name = ch_item.get("display_name") or src["display_name"]
                            try:
                                raw_msgs = await self.beeper.fetch_chat_messages(cid, limit=20, require_read=True)
                            except RuntimeError as exc:
                                summary["errors"].append({
                                    "project_slug": pslug, "source_type": stype, "source": cid, "error": str(exc),
                                })
                                continue
                            readable_channels.append({"id": cid, "name": channel_name})
                            fetched.extend(
                                self._beeper_msgs_to_items(
                                    raw_msgs,
                                    channel_type=channel_type,
                                    chat_id=cid,
                                    channel_name=channel_name,
                                    now=now,
                                )
                            )
                        updated_meta = {**src_meta, "readable_channels": readable_channels}
                        if matched_chats:
                            source_note = f"读取 {len(readable_channels)} 个新发现的 Beeper {channel_type.upper()} 会话"
                        elif bound:
                            source_note = f"没有新发现的会话。已单独绑定 {len(bound)} 个 Beeper {channel_type.upper()} 会话。"
                        else:
                            source_note = f"Beeper 中暂未找到匹配本项目的 {channel_type.upper()} 会话"
                    elif ident.startswith("!"):
                        chat = await self.beeper.get_chat(ident)
                        if not chat or classify_beeper_channel(chat) != channel_type:
                            raise ValueError(f"Beeper 会话不属于 {channel_type}，无法读取")
                        raw_msgs = await self.beeper.fetch_chat_messages(ident, limit=25, require_read=True)
                        channel_name = chat.get("title") or src_meta.get("discord_channel_name") or src["display_name"]
                        updated_meta = {**src_meta, "readable_channels": [{"id": ident, "name": channel_name}]}
                        fetched.extend(
                            self._beeper_msgs_to_items(
                                raw_msgs,
                                channel_type=channel_type,
                                chat_id=ident,
                                channel_name=src["display_name"],
                                now=now,
                            )
                        )
                    elif stype == "beeper_x":
                        bundle = await self.x_public.fetch_handle_bundle(ident, limit=12)
                        if bundle.get("ok") is False:
                            raise RuntimeError(bundle["error"])
                        fetched = list(bundle.get("posts") or [])
                        source_note = f"@{ident}"
                    else:
                        bundle = await self.discord.fetch_server_bundle(ident, metadata=src_meta)
                        if bundle.get("ok") is False:
                            raise RuntimeError(bundle.get("note") or "暂时无法读取 Discord 频道。")
                        fetched = list(bundle.get("messages") or [])
                        updated_meta = {**src_meta, **(bundle.get("metadata") or {})}
                        updated_meta["sync_mode"] = bundle.get("mode", "metadata_and_beeper")
                        source_note = bundle.get("note", "")

                if stype == "x_handle" or (stype == "beeper_x" and ident.lower() != "auto" and not ident.startswith("!")):
                    reply_result = await self.x_public.fetch_post_replies(ident, fetched, limit=20)
                    replies = reply_result.get("replies") or []
                    status = reply_result.get("status") or "unavailable"
                    fetched = [*fetched, *replies]
                    updated_meta = {
                        **(updated_meta if updated_meta is not None else src_meta),
                        "reply_fetch_status": status,
                        "reply_fetch_count": len(replies),
                    }
                    replies_note = {
                        "ok": f"已读取 {len(replies)} 条用户回复",
                        "partial": f"已读取 {len(replies)} 条用户回复，部分回复暂不可读",
                        "needs_credentials": "读取 X 用户回复需要授权",
                        "no_posts": "暂无可查询回复的帖子",
                    }.get(status, "暂时无法读取 X 用户回复")
                    source_note += f" · {replies_note}"
                elif stype in {"reddit_subreddit", "reddit_keyword"}:
                    comment_result = await self.reddit.fetch_post_comments(fetched, limit=20)
                    comments = comment_result["comments"]
                    status = comment_result["status"]
                    fetched = [*fetched, *comments]
                    updated_meta = {
                        **src_meta,
                        "comment_fetch_status": status,
                        "comment_fetch_count": len(comments),
                    }
                    source_note = {
                        "ok": f"已读取 {len(comments)} 条 Reddit 评论",
                        "partial": f"已读取 {len(comments)} 条 Reddit 评论，读取范围有限",
                        "needs_credentials": "读取 Reddit 评论需要授权",
                        "no_posts": "暂无可读取评论的 Reddit 帖子",
                    }.get(status, "暂时无法读取 Reddit 评论")
            except Exception as exc:
                summary["errors"].append(
                    {"project_slug": pslug, "source_type": stype, "source": ident, "error": str(exc)}
                )
                if src["last_read_ok"] != 0:
                    with self.db.connect() as conn:
                        conn.execute(
                            "UPDATE monitored_sources SET last_read_ok = 0 WHERE id = ?",
                            (src["id"],),
                        )
                continue

            channel_source = updated_meta is not None and (
                stype in ("discord_server", "beeper_discord")
                or (stype == "beeper_x" and (ident.lower() == "auto" or ident.startswith("!")))
            )
            read_ok = not channel_source or bool(updated_meta.get("readable_channels"))

            src_inserted = 0
            for item in fetched:
                platform = platform_for_source(item["source_type"])
                counts = summary["platforms"].setdefault(platform, {"fetched": 0, "inserted": 0})
                counts["fetched"] += 1
                res = await self.ingest_message(item, is_sandbox=False, project_slug=pslug)
                if res["inserted"]:
                    src_inserted += 1
                    summary["inserted"] += 1
                    counts["inserted"] += 1
            with self.db.connect() as conn:
                if updated_meta is not None:
                    conn.execute(
                        "UPDATE monitored_sources SET last_synced_at = ?, last_read_ok = ?, metadata_json = ? WHERE id = ?",
                        (now, read_ok, json.dumps(updated_meta, ensure_ascii=False), src["id"]),
                    )
                else:
                    conn.execute("UPDATE monitored_sources SET last_synced_at = ?, last_read_ok = ? WHERE id = ?",
                                 (now, read_ok, src["id"]))
            entry: dict[str, Any] = {
                "project_slug": pslug,
                "source_type": stype,
                "identifier": ident,
                "fetched": len(fetched),
                "inserted": src_inserted,
            }
            if source_note:
                entry["note"] = source_note
            summary["synced_sources"].append(entry)

        per_project_push = {
            slug: await self._push_project_updates_to_beeper(slug, self._project_feed_start(slug))
            for slug in notifying if self.project_notifications_enabled(slug)
        }
        if per_project_push:
            if target_slug is None:
                summary["beeper_project_feeds"] = per_project_push
                summary["beeper_github_feeds"] = per_project_push
            active_slug = target_slug or self.db.get_active_project_group().get("slug", "hypit")
            if active_slug in per_project_push:
                summary["beeper_project_feed"] = per_project_push[active_slug]
                summary["beeper_github_feed"] = per_project_push[active_slug]
        return summary

    def project_notifications_enabled(self, project_slug: str) -> bool:
        slug = project_slug.strip().lower()
        mode = self.db.get_setting(f"beeper_notify_{slug}", "").strip().lower()
        if not mode:
            mode = self.db.get_setting("beeper_github_auto_push", "false").strip().lower()
        return mode in _ENABLED

    def set_project_notifications_enabled(self, project_slug: str, *, enabled: bool) -> None:
        slug = project_slug.strip().lower()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            key = f"beeper_project_feed_start_{slug}"
            previous = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            updates = {f"beeper_notify_{slug}": "true" if enabled else "false"}
            if not enabled:
                updates[key] = ""
            elif not previous or not previous["value"].isdigit():
                updates[key] = str(conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM raw_messages WHERE project_slug = ?", (slug,),
                ).fetchone()[0])
            self.db._write_settings(conn, updates)

    def _project_feed_start(self, slug: str) -> int:
        key = f"beeper_project_feed_start_{slug}"
        initial = self.db.get_setting(key, "")
        if initial.isdigit():
            return int(initial)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row and row["value"].isdigit():
                return int(row["value"])
            after_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM raw_messages WHERE project_slug = ?", (slug,),
            ).fetchone()[0]
            self.db._write_settings(conn, {key: str(after_id)})
            return after_id

    @staticmethod
    def _present_project_signal(row: dict[str, Any], *, feedback_only: bool = False) -> dict[str, Any]:
        source = row["source_type"]
        platform = platform_for_source(source)
        url = signal_source_url(row)
        chat_id = row["chat_id"] or ""
        native_prefix = f"beeper_{chat_id}_"
        native_message = chat_id and source in {"discord", "x"} and row["external_id"].startswith(native_prefix)
        title = html.unescape(re.sub(r"<[^>]*>", " ", row["title"] or ""))
        title = " ".join(sanitize_for_llm(title).split())[:160] or "未命名信号"
        author = " ".join(sanitize_for_llm(row["author_display"]).split())[:60]
        result = {
            "id": row["id"], "platform": platform, "source_type": source,
            "title": title, "created_at": row["created_at"], "url": url,
            "can_open": bool(url or (native_message and len(row["external_id"]) > len(native_prefix))),
            "subtitle": " · ".join(filter(None, (author, row["created_at"][:10]))),
            "state": row.get("topic_status") or row["triage_pool"],
        }
        if feedback_only:
            result["evidence_kind"] = evidence_kind_for_source(source)
            try:
                metadata = json.loads(row.get("metadata_json") or "{}")
                raw_parent = metadata.get("parent_url") if isinstance(metadata, dict) else None
                parent = infer_link(raw_parent) if isinstance(raw_parent, str) else None
            except ValueError:
                parent = None
            if parent and parent.platform == platform:
                result["parent_url"] = parent.url
        return result

    def list_project_signals(
        self, project_slug: str, *, platform: str | None = None, limit: int = 20,
        balanced: bool = False, include_faq: bool = False, feedback_only: bool = False,
        evidence_kind: EvidenceKind | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent real activity, optionally giving each platform a turn before showing more."""
        params: list[Any] = [project_slug.strip().lower()]
        filter_sql = ""
        platform = (platform or "").strip().lower()
        if platform and platform != "all":
            source_types = source_types_for_platform(platform)
            placeholders = ",".join("?" for _ in source_types)
            filter_sql = f"AND rm.source_type IN ({placeholders})"
            params.extend(source_types)
            balanced = False
        pools = "rm.triage_pool IN ('signal', 'support_faq')" if include_faq else "rm.triage_pool = 'signal'"
        feedback_only = feedback_only or evidence_kind is not None
        feedback_filter = f"AND ({feedback_condition('rm', evidence_kind)})" if feedback_only else ""
        metadata_column = ", rm.metadata_json" if feedback_only else ""
        rank_column = ""
        rank_order = ""
        if balanced:
            rank_column = """, ROW_NUMBER() OVER (
                PARTITION BY project_platform(rm.source_type)
                ORDER BY rm.created_at DESC, rm.id DESC
            ) AS platform_rank"""
            rank_order = "platform_rank, "
        params.append(max(0, min(limit, 50)))
        with self.db.connect() as conn:
            if feedback_only:
                register_product_feedback(conn)
            if balanced:
                conn.create_function("project_platform", 1, platform_for_source, deterministic=True)
            rows = conn.execute(
                f"""SELECT rm.id, rm.project_slug, rm.source_type, rm.external_id, rm.url, rm.chat_id, rm.author_display,
                           rm.title, rm.created_at, rm.triage_pool, t.status AS topic_status {metadata_column} {rank_column}
                    FROM raw_messages rm
                    LEFT JOIN topics t ON t.id = rm.topic_id AND t.project_slug = rm.project_slug
                    WHERE rm.project_slug = ? AND rm.is_sandbox = 0 AND {pools}
                    {filter_sql} {feedback_filter}
                    ORDER BY {rank_order}rm.created_at DESC, rm.id DESC LIMIT ?""",
                params,
            ).fetchall()
        return [self._present_project_signal(dict(row), feedback_only=feedback_only) for row in rows]

    def list_product_feedback(
        self, project_slug: str, *, platform: str | None = None, report_limit: int = 5, comment_limit: int = 3,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return tracked reports and separate community context for this project."""
        platform = (platform or "").strip().lower() or "all"
        reports = self.list_project_signals(
            project_slug, platform=platform, limit=report_limit, include_faq=True, evidence_kind="report",
        ) if report_limit > 0 and platform in {"all", "github"} else []
        comments = self.list_project_signals(
            project_slug, platform=platform, limit=comment_limit, balanced=True, include_faq=True, evidence_kind="comment",
        ) if comment_limit > 0 else []
        return {"reports": reports, "comments": comments}

    def feedback_platform_counts(self, project_slug: str, *, evidence_kind: EvidenceKind | None = None) -> dict[str, int]:
        """Count recorded product reports by platform."""
        counts: dict[str, int] = {}
        with self.db.connect() as conn:
            register_product_feedback(conn)
            rows = conn.execute(
                f"""SELECT rm.source_type, COUNT(*) AS reports
                    FROM raw_messages rm
                    WHERE rm.project_slug = ? AND rm.is_sandbox = 0
                      AND rm.triage_pool IN ('signal', 'support_faq') AND ({feedback_condition('rm', evidence_kind)})
                    GROUP BY rm.source_type""",
                (project_slug.strip().lower(),),
            )
            for source_type, count in rows:
                platform = platform_for_source(source_type)
                counts[platform] = counts.get(platform, 0) + count
        return counts

    def topic_source_rows(
        self, slug: str, topic_ids: list[int], *, limit_per_topic: int = 4, feedback_only: bool = False,
        evidence_kind: EvidenceKind | None = None,
    ) -> dict[int, list[dict[str, Any]]]:
        if not topic_ids or limit_per_topic <= 0:
            return {}
        results: dict[int, list[dict[str, Any]]] = {}
        feedback_only = feedback_only or evidence_kind is not None
        feedback_filter = f"AND ({feedback_condition('rm', evidence_kind)})" if feedback_only else ""
        with self.db.connect() as conn:
            if feedback_only:
                register_product_feedback(conn)
            for start in range(0, len(topic_ids), _TOPIC_BATCH_SIZE):
                ids = topic_ids[start:start + _TOPIC_BATCH_SIZE]
                slots = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"""WITH candidates AS (
                        SELECT id, project_slug, topic_id, source_type, title, channel_name, url, chat_id,
                               external_id, metadata_json, is_sandbox, created_at,
                               ROW_NUMBER() OVER (PARTITION BY topic_id, source_type ORDER BY created_at DESC, id DESC) AS platform_rank
                        FROM raw_messages rm
                        WHERE project_slug = ? AND topic_id IN ({slots}) AND is_sandbox = 0
                          AND triage_pool IN ('signal', 'support_faq') {feedback_filter}
                        ) SELECT * FROM candidates WHERE platform_rank <= ?
                        ORDER BY platform_rank, (source_type != 'github_pr'), created_at DESC, id DESC""",
                    (slug, *ids, limit_per_topic),
                )
                for row in rows:
                    items = results.setdefault(row["topic_id"], [])
                    if len(items) < limit_per_topic and signal_source_url(row):
                        items.append(dict(row))
        return results

    @staticmethod
    def _feed_item_key(row: dict[str, Any]) -> str:
        return f"{row['source_type']}:{row['external_id']}"

    async def _send_project_update(self, slug: str, chat_id: str, text: str, refresh_view: str | None = None) -> dict[str, Any]:
        try:
            room = await self.beeper.get_chat(chat_id)
            if not room or not _is_matrix_native(room) or is_wechat_account(room) or classify_beeper_channel(room):
                return {"ok": False, "message": "未能验证项目的 Beeper 会话。"}
            if self.send_project_message is not None:
                if refresh_view is not None:
                    return await self.send_project_message(slug, chat_id, _BOT_MARKER + text, refresh_view)
                return await self.send_project_message(slug, chat_id, _BOT_MARKER + text)
            return await self.beeper.send_message(chat_id, _BOT_MARKER + text)
        except Exception:
            return {"ok": False, "message": "Beeper 暂时无法接收项目更新。"}

    def _record_feed_deliveries(
        self, chat_id: str, feed_type: str, rows: list[dict[str, Any]], message_id: str,
    ) -> None:
        delivered_at = utcnow_iso()
        with self.db.connect() as conn:
            conn.executemany(
                """INSERT INTO beeper_feed_deliveries (chat_id, feed_type, item_key, beeper_message_id, delivered_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, feed_type, item_key) DO UPDATE SET
                        beeper_message_id = excluded.beeper_message_id, delivered_at = excluded.delivered_at""",
                [(chat_id, feed_type, self._feed_item_key(row), message_id, delivered_at) for row in rows],
            )

    async def _push_project_updates_to_beeper(self, slug: str, after_id: int) -> dict[str, Any]:
        async with self._beeper_delivery_lock:
            group = self.db.get_project_group(slug) or {}
            chat_id = (group.get("demo_chat_id") or "").strip()
            if not chat_id:
                return {"ok": False, "pushed": 0, "skipped": 0, "message": "项目会话待连接。"}
            legacy_id = (group.get("github_feed_chat_id") or "").strip()
            with self.db.connect() as conn:
                register_product_feedback(conn)
                rows = [dict(row) for row in conn.execute(
                    f"""SELECT rm.id, rm.project_slug, rm.source_type, rm.external_id, rm.url, rm.chat_id, rm.author_display,
                               rm.title, rm.created_at, rm.triage_pool
                        FROM raw_messages rm
                        WHERE rm.project_slug = ? AND rm.id > ? AND rm.is_sandbox = 0
                        AND rm.triage_pool IN ('signal', 'support_faq') AND ({feedback_condition('rm')})
                        AND NOT EXISTS (
                            SELECT 1 FROM beeper_feed_deliveries d
                            WHERE d.chat_id IN (?, ?) AND d.feed_type IN (?, ?)
                            AND d.item_key = rm.source_type || ':' || rm.external_id
                        )
                        ORDER BY (rm.source_type = 'github_issue') DESC, rm.id LIMIT 8""",
                    (slug, after_id, chat_id, legacy_id, _PROJECT_FEED_TYPE, _GITHUB_FEED_TYPE),
                )]
            result = {"ok": True, "chat_id": chat_id, "pushed": 0, "skipped": 0, "errors": []}
            if not rows:
                return result
            sections: dict[EvidenceKind, dict[str, list[str]]] = {"report": {}, "comment": {}}
            for row in rows:
                item = self._present_project_signal(row)
                title = re.sub(r"([\\`*_{}\[\]<>|])", r"\\\1", item["title"])
                label = _PLATFORM_LABELS.get(item["platform"], item["platform"].title())
                link = format_source_link(item)
                source = f" · {link}" if link else ""
                section = sections[evidence_kind_for_source(row["source_type"])]
                section.setdefault(label, []).append(f"- {title} · `#{item['id']}`{source}")
            lines = ["**产品问题与反馈**"]
            for kind, heading in (("report", "产品报告"), ("comment", "社区评论")):
                if sections[kind]:
                    lines.extend(("", f"**{heading}**"))
                    for label, entries in sections[kind].items():
                        lines.extend(("", f"**{label}**", *entries))
            lines.extend(("", "用「活动」查看原文。"))
            sent = await self._send_project_update(slug, chat_id, "\n".join(lines))
            if not sent.get("ok"):
                return {**result, "ok": False, "errors": [sent.get("message", "Beeper 推送失败。")]}
            self._record_feed_deliveries(chat_id, _PROJECT_FEED_TYPE, rows, str(sent.get("message_id") or ""))
            return {**result, "pushed": len(rows), "message": f"已汇总 {len(rows)} 条产品反馈。"}

    def _format_github_beeper_message(self, row: dict[str, Any]) -> str:
        meta = json.loads(row.get("metadata_json") or "{}")
        repo = meta.get("repo") or row.get("channel_name") or "hypit-ai/hypit"
        is_pr = row.get("source_type") == "github_pr"
        num = meta.get("pr_number") if is_pr else meta.get("issue_number")
        kind_tag = f"PR #{num}" if is_pr else f"Issue #{num}"
        pool = row.get("triage_pool", "signal")
        pool_badge = {
            "signal": "📥 有效信号",
            "support_faq": "📖 使用支持 / FAQ",
            "noise": "🗑️ 已拦截噪音",
        }.get(pool, pool)

        lines = [
            f"**[GitHub {kind_tag}] {row.get('title') or '(无标题)'}**",
            f"- **仓库**：`{repo}` · **初筛分流**：{pool_badge} · **作者**：`{row.get('author_display') or row.get('author_handle')}`",
        ]
        if row.get("topic_id") and row.get("topic_title"):
            lines.append(
                f"- **归并议题**：Topic #{row['topic_id']}「{row['topic_title']}」（模块：`{row.get('topic_module', 'core')}`）"
            )
        if is_pr:
            add = meta.get("additions", 0)
            dele = meta.get("deletions", 0)
            files = meta.get("changed_files", 0)
            tests = "含测试" if meta.get("has_tests") else "无测试"
            docs = "仅文档" if meta.get("docs_only") else "含源码改动"
            slop = "⚠️ 疑似 AI 模板水 PR" if meta.get("suspected_ai_slop") else "非模板水 PR"
            lines.append(f"- **PR 改动指纹**：`+{add}/-{dele}`（{files} 文件 · {docs} · {tests} · {slop}）")
        else:
            labels = [lb for lb in (meta.get("labels") or []) if lb]
            if labels:
                lines.append(f"- **Labels**：{', '.join(f'`{lb}`' for lb in labels[:6])}")

        reason = (row.get("triage_reason") or "").strip()
        if reason:
            lines.append(f"- **客观初筛摘要**：{reason}")
        link = format_source_link(row, "查看 PR" if is_pr else "查看 Issue")
        if link:
            lines.append(f"- **直达链接**：{link}")
        return "\n".join(lines)

    async def push_github_signals_to_beeper(
        self,
        *,
        limit: int = 10,
        force: bool = False,
        include_sandbox: bool = False,
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        """Deliver GitHub cards requested explicitly inside the project's Beeper room."""
        async with self._beeper_delivery_lock:
            group = (
                self.db.get_project_group(project_slug) if project_slug else self.db.get_active_project_group()
            ) or {}
            slug = (project_slug or group.get("slug") or "hypit").strip().lower()
            chat_id = (group.get("demo_chat_id") or "").strip()
            if not chat_id and not project_slug:
                chat_id = self.db.get_setting("beeper_demo_chat_id", "").strip()
            if not chat_id:
                return {"ok": False, "project_slug": slug, "pushed": 0, "skipped": 0,
                        "message": f"项目 `{slug}` 尚未配置 Beeper 会话。"}

            legacy_id = (group.get("github_feed_chat_id") or "").strip()
            with self.db.connect() as conn:
                rows = [dict(row) for row in conn.execute(
                    """SELECT rm.*, t.title AS topic_title, t.module AS topic_module,
                           EXISTS (
                               SELECT 1 FROM beeper_feed_deliveries d
                               WHERE d.chat_id IN (?, ?) AND d.feed_type IN (?, ?)
                               AND d.item_key = rm.source_type || ':' || rm.external_id
                           ) AS delivered
                        FROM raw_messages rm
                        LEFT JOIN topics t ON rm.topic_id = t.id AND rm.project_slug = t.project_slug
                        WHERE rm.project_slug = ? AND rm.source_type IN ('github_pr', 'github_issue')
                        AND (? OR rm.is_sandbox = 0)
                        ORDER BY rm.created_at DESC, rm.id DESC LIMIT ?""",
                    (chat_id, legacy_id, _PROJECT_FEED_TYPE, _GITHUB_FEED_TYPE, slug,
                     include_sandbox, max(0, min(50, limit))),
                )]
            pushed = skipped = 0
            errors: list[str] = []
            for row in reversed(rows):
                if row["delivered"] and not force:
                    skipped += 1
                    continue
                res = await self._send_project_update(slug, chat_id, self._format_github_beeper_message(row))
                if res.get("ok"):
                    pushed += 1
                    self._record_feed_deliveries(chat_id, _GITHUB_FEED_TYPE, [row], str(res.get("message_id") or ""))
                else:
                    errors.append(res.get("message", "发送失败"))

        return {
            "ok": len(errors) == 0,
            "chat_id": chat_id,
            "pushed": pushed,
            "skipped": skipped,
            "errors": errors,
            "message": f"已实时推送 {pushed} 条 GitHub Issue/PR 过滤卡片至 Beeper（跳过 {skipped} 条已推）",
        }

    async def push_briefing_to_beeper_demo(self, *, project_slug: str | None = None) -> dict[str, Any]:
        """Push a structured Signal-First Daily Briefing into the project's dedicated Beeper Command/Demo Room."""
        group = (
            self.db.get_project_group(project_slug)
            if project_slug
            else self.db.get_active_project_group()
        ) or {}
        slug = (project_slug or group.get("slug") or "hypit").strip().lower()
        group_name = group.get("name") or slug
        chat_id = (group.get("demo_chat_id") or "").strip()
        if not chat_id and not project_slug:
            chat_id = self.db.get_setting("beeper_demo_chat_id", "").strip()
        if not chat_id:
            return {"ok": False, "message": f"项目 `{slug}` 尚未配置 Beeper 独立指令会话"}

        res = await self._send_project_update(slug, chat_id, self.format_briefing(slug, group_name), "brief")
        return {
            "ok": bool(res.get("ok")),
            "chat_id": chat_id,
            "project_slug": slug,
            "message": f"已将 [{group_name}] 今日去重简报推送至 Beeper 会话" if res.get("ok") else res.get("message", "推送失败"),
        }

    def format_briefing(self, slug: str, group_name: str, *, include_comments: bool = True) -> str:
        topics = self.list_topics(
            status="active", project_slug=slug, limit=3, include_quotes=False, evidence_kind="report",
        )
        evidence = self.topic_source_rows(
            slug, [topic["id"] for topic in topics], limit_per_topic=2, evidence_kind="report",
        )
        feedback_counts = self.feedback_platform_counts(slug, evidence_kind=None if include_comments else "report")
        sources_summary = " · ".join(
            f"{_PLATFORM_LABELS.get(platform, platform.title())} {count} 条"
            for platform, count in sorted(feedback_counts.items())
        )
        profile, question = project_reply_profile(slug)
        lines = [
            f"**[{group_name}] {profile} · 跨渠道去重简报**",
            f"- 已收录产品问题与反馈 · {sources_summary}" if sources_summary else "- 暂无已收录的产品问题与反馈。",
        ]

        recent = self.list_product_feedback(slug, report_limit=2, comment_limit=3 if include_comments else 0)
        lines.extend(("", "**产品报告**"))
        if recent["reports"]:
            self._append_briefing_sources(lines, recent["reports"])
        else:
            lines.append("- 暂无已收录的产品报告。")

        lines.extend(("", "**待看议题**"))
        if not topics:
            lines.append("- 当前暂无已归并的产品问题。")
        for t in topics:
            dims = t.get("dimensions", {})
            reach = (dims.get("independent_reach") or {}).get("value", "")
            links = []
            for row in evidence.get(t["id"], []):
                platform = platform_for_source(row["source_type"])
                platform_label = _PLATFORM_LABELS.get(platform, platform.title())
                name = row["title"] if row["source_type"] in ("github_pr", "github_issue") else row["channel_name"]
                label = f"{platform_label} · {name[:45]}" if name else platform_label
                links.append(format_source_link(row, label))
            notes = " · ".join(filter(None, [reach, *links]))
            lines.append(f"- **Topic #{t['id']}｜{t['title']}**（`{t['module']}`）— {notes}")

        if recent["comments"]:
            lines.extend(("", "**社区评论**"))
            self._append_briefing_sources(lines, recent["comments"])

        lines.extend(("", "**继续查看**",
                    "- 最新产品反馈用 `/updates`。查历史记录用 `/search <关键词>`。",
                      f"- 想看行动建议，试试 `/brief {question}`。"))
        return "\n".join(lines)

    @staticmethod
    def _append_briefing_sources(lines: list[str], items: list[dict[str, Any]]) -> None:
        by_platform: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            by_platform.setdefault(item["platform"], []).append(item)
        for platform, reports in by_platform.items():
            label = _PLATFORM_LABELS.get(platform, platform.title())
            lines.extend(("", f"**{label} 反馈** · `/updates {platform}`"))
            for item in reports:
                title = item["title"][:100]
                source = format_source_link(item, title) or title
                lines.append(f"- {source} · {item['created_at'][:10]}")

    def list_topics(
        self,
        *,
        status: str | None = None,
        module: str | None = None,
        with_pr_only: bool = False,
        multi_channel_only: bool = False,
        sort_by: str = "recent",
        project_slug: str | None = None,
        topic_id: int | None = None,
        limit: int | None = None,
        include_quotes: bool = True,
        feedback_only: bool = False,
        evidence_kind: EvidenceKind | None = None,
    ) -> list[dict[str, Any]]:
        """Select matching topics and load source quotes only for the returned rows."""
        if limit is not None and limit <= 0:
            return []
        feedback_only = feedback_only or evidence_kind is not None
        where = [] if feedback_only else [_TOPIC_HAS_SIGNAL]
        params: list[str | int] = []
        if project_slug:
            where.append("t.project_slug = ?")
            params.append(project_slug.strip().lower())
        if topic_id is not None:
            where.append("t.id = ?")
            params.append(topic_id)
        if status == "active":
            where.append("t.status IN ('active', 'resurfaced')")
        elif status and status != "all":
            where.append("t.status = ?")
            params.append(status)
        if module and module != "all":
            where.append("t.module = ?")
            params.append(module)

        # Dimension filters and ranking must run before limiting, but recent
        # views can limit in SQLite without building all project topics.
        recent = sort_by not in ("mentions", "channels")
        order_by = "t.last_activity_at DESC"
        fields, from_sql = "t.*", "topics t"
        if feedback_only:
            fields += ", report.title AS feedback_title, report.sanitized_content AS feedback_summary"
            from_sql += f""" JOIN raw_messages AS report ON report.id = (
                SELECT rm.id FROM raw_messages rm
                WHERE rm.project_slug = t.project_slug AND rm.topic_id = t.id AND rm.is_sandbox = 0
                  AND rm.triage_pool = 'signal' AND ({feedback_condition('rm', evidence_kind)})
                ORDER BY (rm.source_type = 'github_issue') DESC, rm.created_at DESC, rm.id DESC LIMIT 1
            )"""
            order_by = "report.created_at DESC, report.id DESC"
        if recent:
            order_by = "CASE WHEN t.status = 'resurfaced' THEN 1 ELSE 0 END DESC, " + order_by
        filters = " WHERE " + " AND ".join(where) if where else ""
        sql = f"SELECT {fields} FROM {from_sql}{filters} ORDER BY {order_by}"
        if limit is not None and recent and not (with_pr_only or multi_channel_only):
            sql += " LIMIT ?"
            params.append(limit)
        with self.db.connect() as conn:
            if feedback_only:
                register_product_feedback(conn)
            rows = conn.execute(sql, params).fetchall()
            feedback_reach = self._topic_feedback_reach(
                conn, [row["id"] for row in rows], evidence_kind=evidence_kind,
            ) if feedback_only else {}

        topics: list[dict[str, Any]] = []
        missing_reach: list[int] = []
        for row in rows:
            topic = dict(row)
            dimensions = json.loads(topic.pop("dimensions_json", "{}") or "{}")
            linked_prs = json.loads(topic.pop("linked_pr_numbers_json", "[]") or "[]")
            if with_pr_only and not linked_prs:
                continue
            if feedback_only:
                summary = " ".join((topic.pop("feedback_summary") or "").split())[:220]
                topic["title"] = " ".join((topic.pop("feedback_title") or "").split())[:160] or summary or "产品反馈"
                topic["summary"] = summary
                dimensions = {"independent_reach": feedback_reach[topic["id"]]}
            elif not dimensions:
                dimensions = self.recompute_topic_dimensions(topic["id"]) or {}
            reach = dimensions.get("independent_reach", {})
            channel_count = reach.get("channel_count", 1)
            if multi_channel_only and channel_count < 2:
                continue
            topic.update(
                dimensions=dimensions,
                linked_pr_numbers=linked_prs,
                quotes=[],
                unique_users=reach.get("unique_users", 0),
                channel_count=channel_count,
                channels=reach.get("channels", []),
            )
            if "unique_users" not in reach:
                missing_reach.append(topic["id"])
            topics.append(topic)

        # Stored dimensions normally supply this count. Retain compatibility
        # with legacy rows that have dimensions without independent reach.
        if missing_reach:
            counts: dict[int, int] = {}
            with self.db.connect() as conn:
                for start in range(0, len(missing_reach), _TOPIC_BATCH_SIZE):
                    batch = missing_reach[start:start + _TOPIC_BATCH_SIZE]
                    placeholders = ", ".join("?" for _ in batch)
                    counts.update(conn.execute(
                        f"""
                        SELECT t.id, COUNT(DISTINCT rm.author_handle)
                        FROM topics t JOIN raw_messages rm
                          ON rm.topic_id = t.id AND rm.project_slug = t.project_slug
                        WHERE t.id IN ({placeholders}) AND rm.triage_pool = 'signal'
                        GROUP BY t.id
                        """,
                        batch,
                    ).fetchall())
            for topic in topics:
                if topic["id"] in counts:
                    topic["unique_users"] = counts[topic["id"]]

        if sort_by == "mentions":
            topics.sort(key=lambda t: (t["status"] != "resurfaced", -t["unique_users"], -t["channel_count"]))
        elif sort_by == "channels":
            topics.sort(key=lambda t: (t["status"] != "resurfaced", -t["channel_count"], -t["unique_users"]))
        if limit is not None:
            topics = topics[:limit]
        if include_quotes and topics:
            self._load_topic_quotes(topics, feedback_only=feedback_only, evidence_kind=evidence_kind)
        return topics

    @staticmethod
    def _topic_feedback_reach(
        conn: Connection, ids: list[int], *, evidence_kind: EvidenceKind | None = None,
    ) -> dict[int, dict[str, Any]]:
        reach: dict[int, dict[str, Any]] = {}
        for start in range(0, len(ids), _TOPIC_BATCH_SIZE):
            batch = ids[start : start + _TOPIC_BATCH_SIZE]
            placeholders = ", ".join("?" for _ in batch)
            rows = conn.execute(
                f"""SELECT rm.topic_id, COUNT(*) AS mentions, GROUP_CONCAT(DISTINCT rm.source_type) AS sources,
                           COUNT(DISTINCT COALESCE('user:' || rm.canonical_user_id,
                                 rm.source_type || ':' || LOWER(rm.author_handle))) AS users
                    FROM raw_messages rm
                    JOIN topics t ON t.id = rm.topic_id AND t.project_slug = rm.project_slug
                    WHERE rm.topic_id IN ({placeholders}) AND rm.is_sandbox = 0
                      AND rm.triage_pool IN ('signal', 'support_faq') AND ({feedback_condition('rm', evidence_kind)})
                    GROUP BY rm.topic_id""",
                batch,
            )
            for row in rows:
                platforms = sorted({platform_for_source(source) for source in row["sources"].split(",")})
                labels = [_PLATFORM_LABELS.get(platform, platform.title()) for platform in platforms]
                reach[row["topic_id"]] = {
                    "label": "独立影响广度",
                    "value": f"{row['users']} 位反馈者 · {'、'.join(labels)}",
                    "unique_users": row["users"],
                    "channel_count": len(platforms),
                    "channels": labels,
                    "total_mentions": row["mentions"],
                }
        return reach

    def _load_topic_quotes(
        self, topics: list[dict[str, Any]], *, feedback_only: bool = False, evidence_kind: EvidenceKind | None = None,
    ) -> None:
        quotes_by_topic = {topic["id"]: topic["quotes"] for topic in topics}
        ids = list(quotes_by_topic)
        condition = "rm.triage_pool = 'signal'"
        if feedback_only:
            condition = (
                f"rm.is_sandbox = 0 AND rm.triage_pool IN ('signal', 'support_faq') "
                f"AND ({feedback_condition('rm', evidence_kind)})"
            )
        with self.db.connect() as conn:
            if feedback_only:
                register_product_feedback(conn)
            for start in range(0, len(ids), _TOPIC_BATCH_SIZE):
                batch = ids[start:start + _TOPIC_BATCH_SIZE]
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT rm.id, rm.project_slug, rm.topic_id, rm.source_type, rm.channel_name, rm.chat_id, rm.url,
                           rm.external_id, rm.is_sandbox,
                           rm.author_handle, rm.author_display, rm.canonical_user_id, rm.title,
                           rm.original_content, rm.triage_reason, rm.triage_method, rm.metadata_json,
                           rm.created_at, cu.display_name AS canonical_name, cu.is_priority_watch
                    FROM topics t
                    JOIN raw_messages rm ON rm.topic_id = t.id AND rm.project_slug = t.project_slug
                    LEFT JOIN canonical_users cu ON cu.id = rm.canonical_user_id AND cu.project_slug = rm.project_slug
                    WHERE t.id IN ({placeholders}) AND {condition}
                    ORDER BY rm.created_at DESC
                    """,
                    batch,
                )
                for message in rows:
                    quotes_by_topic[message["topic_id"]].append(
                        {
                            "id": message["id"],
                            "project_slug": message["project_slug"],
                            "source_type": message["source_type"],
                            "channel_name": message["channel_name"],
                            "chat_id": message["chat_id"],
                            "url": signal_source_url(message),
                            "external_id": message["external_id"],
                            "is_sandbox": bool(message["is_sandbox"]),
                            "author_handle": message["author_handle"],
                            "author_display": message["canonical_name"] or message["author_display"],
                            "canonical_user_id": message["canonical_user_id"],
                            "is_priority_watch": bool(message["is_priority_watch"]),
                            "title": message["title"],
                            "content": message["original_content"],
                            "triage_reason": message["triage_reason"],
                            "triage_method": message["triage_method"],
                            "metadata": json.loads(message["metadata_json"] or "{}"),
                            "created_at": message["created_at"],
                        }
                    )

    async def snooze_topic(
        self, topic_id: int, reason: str = "暂缓 / 下个版本再看", days: int = 7, *, project_slug: str | None = None
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            topic = conn.execute("SELECT project_slug FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if not topic or (project_slug is not None and topic["project_slug"] != project_slug):
            raise ValueError("Topic not found")
        dims = self.recompute_topic_dimensions(topic_id) or {}
        reach = dims.get("independent_reach", {})
        until_iso = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        now = utcnow_iso()
        beeper_note = ""
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE topics
                SET status = 'snoozed', snooze_reason = ?, snooze_until = ?,
                    snooze_baseline_users = ?, snooze_baseline_channels = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason, until_iso, reach.get("unique_users", 1), reach.get("channel_count", 1), now, topic_id),
            )
            msg = conn.execute(
                """SELECT chat_id, source_type FROM raw_messages WHERE topic_id = ? AND project_slug = ?
                   AND source_type IN ('discord', 'x') AND chat_id LIKE '!%' LIMIT 1""",
                (topic_id, topic["project_slug"]),
            ).fetchone()
        if msg and classify_beeper_channel((await self.beeper.get_chat(msg["chat_id"])) or {}) == msg["source_type"]:
            rem = await self.beeper.set_chat_reminder(msg["chat_id"], until_iso)
            beeper_note = rem.get("message", "")
        return {"ok": True, "topic_id": topic_id, "status": "snoozed", "snooze_until": until_iso, "beeper_reminder": beeper_note}

    async def simulate_resurface_spike(self, topic_id: int, *, project_slug: str | None = None) -> dict[str, Any]:
        """Add 2 new independent users across channels to a snoozed topic so founder can verify threshold re-surface immediately."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not row or (project_slug is not None and row["project_slug"] != project_slug):
                raise ValueError("Topic not found")
            topic = dict(row)

        spike_specs = [
            ("x", "X Mentions & DMs", f"@spike_creator_{topic_id}_a"),
            ("reddit", "r/OpenSourceAI", f"u/spike_builder_{topic_id}_b"),
        ]
        resolved_users = [
            (src, chan, author, self.memory.resolve_or_create_user(src, author, author, ["新发版复现用户"], project_slug=topic["project_slug"]))
            for src, chan, author in spike_specs
        ]

        now = utcnow_iso()
        ts_int = int(datetime.now(timezone.utc).timestamp())
        with self.db.connect() as conn:
            for idx, (src, chan, author, uid) in enumerate(resolved_users, start=1):
                ext_id = f"spike_{topic_id}_{idx}_{ts_int}"
                conn.execute(
                    """
                    INSERT INTO raw_messages
                    (project_slug, source_type, external_id, channel_name, chat_id, url, author_handle, author_display,
                     canonical_user_id, title, original_content, sanitized_content, triage_pool, triage_reason,
                     triage_method, is_borderline, topic_id, metadata_json, is_sandbox, created_at, ingested_at)
                    VALUES (?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, 'signal', '新独立用户补充复现证据', 'rules', 0, ?, ?, 1, ?, ?)
                    """,
                    (
                        topic["project_slug"],
                        src,
                        ext_id,
                        chan,
                        author,
                        author,
                        uid,
                        f"复现补充：{topic['title'][:48]}",
                        f"我也刚刚在最新版本里踩到同样的问题：{topic['title']}，已附环境与复现步骤。",
                        f"我也刚刚在最新版本里踩到同样的问题：{topic['title']}，已附环境与复现步骤。",
                        topic_id,
                        json.dumps({"has_logs": True, "regression_after_release": True}),
                        now,
                        now,
                    ),
                )
        dims = self.recompute_topic_dimensions(topic_id)
        with self.db.connect() as conn:
            updated = dict(conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone())
        return {"ok": True, "status": updated["status"], "resurface_note": updated["resurface_note"], "dimensions": dims}

    async def act_and_draft(
        self,
        topic_id: int,
        action_type: str,
        channel: str,
        reason: str = "",
        push_to_beeper: bool = False,
        *,
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        """Draft a reply, optionally record an explicit decision and prefill Beeper."""
        with self.db.connect() as conn:
            topic = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not topic or (project_slug is not None and topic["project_slug"] != project_slug):
                raise ValueError("Topic not found")
            topic_slug = topic["project_slug"]
            msgs = conn.execute(
                "SELECT * FROM raw_messages WHERE topic_id = ? AND project_slug = ? ORDER BY created_at DESC",
                (topic_id, topic_slug),
            ).fetchall()

        now = utcnow_iso()
        if action_type == "adopt":
            with self.db.connect() as conn:
                conn.execute("UPDATE topics SET status = 'adopted', updated_at = ? WHERE id = ?", (now, topic_id))
                for m in msgs:
                    if m["canonical_user_id"]:
                        conn.execute(
                            "UPDATE canonical_users SET adopted_count = adopted_count + 1 WHERE id = ?",
                            (m["canonical_user_id"],),
                        )
        elif action_type == "snooze":
            await self.snooze_topic(topic_id, reason or "暂缓 / 下个版本再看", project_slug=topic_slug)
        elif action_type == "decline":
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE topics SET status = 'declined', snooze_reason = ?, updated_at = ? WHERE id = ?",
                    (reason or "偏离当前核心定位", now, topic_id),
                )

        tone_map = {
            "github": "Focus on the relevant code, tests, and next step.",
            "discord": "Use a friendly, direct tone.",
            "x": "Use no more than 240 characters.",
            "reddit": "Give a direct, factual answer to the issue raised.",
        }
        if channel == "auto":
            channel = next((m["source_type"] for m in msgs if m["source_type"] in tone_map), "github")
        action_desc = {
            "reply": "感谢反馈并回应目前掌握的信息。只陈述已知内容，保持当前议题状态，不承诺采纳、排期或交付。",
            "adopt": "State that the maintainer accepted the item. Give a schedule or merge plan only if the input confirms it.",
            "snooze": "State that the item is on hold. Give the reason or review condition if known.",
            "decline": "State the decision and give the specific reason if known.",
            "clarify": "Ask for the smallest missing details needed to reproduce the issue.",
        }.get(action_type, action_type)

        quotes_snippet = "\n".join(f"- [{m['source_type']}] {m['author_display']}: {m['sanitized_content'][:220]}" for m in msgs[:4])
        group = self.db.get_project_group(topic_slug) or {}
        project_label = group.get("name") or topic_slug
        project_desc = group.get("description") or project_label
        llm_draft = await self.llm.chat_text(
            system_prompt=(
                f"You draft replies for the maintainer/founder of '{project_label}' ({project_desc}). "
                f"Channel style ({channel}): {tone_map.get(channel, '')} "
                "Use the reporter's language in the evidence unless the maintainer requests another language. "
                "Return the draft text. Use only dates, decisions, and commitments supported by the input."
            ),
            user_prompt=(
                f"Action: {action_desc}\nFounder note/reason: {reason or 'None'}\n"
                f"Topic: {topic['title']}\nSummary: {topic['summary']}\nEvidence:\n{quotes_snippet}"
            ),
        )
        draft_text = llm_draft or self._fallback_draft(topic["title"], action_type, channel, reason, project_name=project_label)

        beeper_chat_id = ""
        for m in msgs:
            if channel in ("discord", "x") and m["source_type"] == channel and (m["chat_id"] or "").startswith("!"):
                beeper_chat_id = m["chat_id"]
                break

        pushed = 0
        push_status = "已保存在本地草稿箱（Safe-by-Default，未自动发送）"
        if push_to_beeper and channel in ("discord", "x", "github"):
            if action_type != "reply" and beeper_chat_id and classify_beeper_channel((await self.beeper.get_chat(beeper_chat_id)) or {}) != channel:
                beeper_chat_id = ""
            target_chat_id = group.get("demo_chat_id") if action_type == "reply" else (beeper_chat_id or group.get("demo_chat_id"))
            if target_chat_id:
                push_res = await self.beeper.write_draft_in_place(target_chat_id, draft_text)
                pushed = 1 if push_res.get("ok") else 0
                push_status = push_res.get("message", push_status)
                if pushed:
                    beeper_chat_id = target_chat_id

        with self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO drafts (project_slug, topic_id, channel, action_type, beeper_chat_id, content, pushed_to_beeper, beeper_push_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (topic_slug, topic_id, channel, action_type, beeper_chat_id, draft_text, pushed, push_status, now),
            )
            draft_row = dict(conn.execute("SELECT * FROM drafts WHERE id = ?", (cur.lastrowid,)).fetchone())
        return {"ok": True, "draft": draft_row}

    def _fallback_draft(self, title: str, action_type: str, channel: str, reason: str, *, project_name: str = "hypit") -> str:
        chinese = bool(re.search(r"[\u3400-\u9fff]", title)) or (
            channel == "discord" and bool(re.search(r"[\u3400-\u9fff]", reason or ""))
        )
        if chinese:
            replies = {
                "reply": f"谢谢你反馈「{title}」。",
                "clarify": f"谢谢你报告「{title}」。请发一下软件版本和能重现问题的最短步骤。也请附上报错日志。",
                "decline": f"我们决定暂不为 {project_name} 做这项改动。",
                "snooze": f"我们暂缓 {project_name} 的这项改动。",
                "adopt": f"我们已将这项改动加入 {project_name} 的计划。",
            }
        else:
            replies = {
                "reply": f"Thank you for your feedback about {title}.",
                "clarify": f"Thank you for the report about {title}. Send the software version and the steps to show the problem. Include the error log.",
                "decline": f"We will not make this change to {project_name} at this time.",
                "snooze": f"We put this change to {project_name} on hold.",
                "adopt": f"We added this change to the plan for {project_name}.",
            }
        reply = replies.get(action_type, replies["reply"])
        note = (reason or "").strip()
        if note and action_type in ("adopt", "snooze", "decline"):
            reply = f"{reply}\n\n{note}"
        return reply

    def get_daily_briefing(
        self, project_slug: str | None = None, *, include_details: bool = True, include_quotes: bool = True
    ) -> dict[str, Any]:
        slug = project_slug.strip().lower() if project_slug else None
        where_sql = "WHERE project_slug = ?" if slug else ""
        and_sql = "AND project_slug = ?" if slug else ""
        topic_scope = "AND t.project_slug = ?" if slug else ""
        params = (slug,) if slug else ()
        faq_rows, noise_rows, spot_checks = [], [], []
        with self.db.connect() as conn:
            channel_rows = conn.execute(
                f"""
                SELECT source_type,
                       COUNT(*) AS total,
                       COUNT(CASE WHEN is_sandbox = 0 THEN 1 END) AS live,
                       COUNT(CASE WHEN triage_pool = 'signal' THEN 1 END) AS signals,
                       COUNT(CASE WHEN triage_pool = 'noise' THEN 1 END) AS noise,
                       COUNT(CASE WHEN triage_pool = 'support_faq' THEN 1 END) AS faq
                FROM raw_messages {where_sql}
                GROUP BY source_type
                """,
                params,
            ).fetchall()
            topic_counts = dict(conn.execute(
                f"""
                SELECT t.status, COUNT(*) FROM topics t
                WHERE t.status IN ('active', 'resurfaced', 'snoozed') {topic_scope}
                  AND {_TOPIC_HAS_SIGNAL}
                GROUP BY t.status
                """,
                params,
            ).fetchall())
            if include_details:
                faq_rows = conn.execute(
                    f"""
                    SELECT id, source_type, channel_name, author_display, title, triage_reason, created_at
                    FROM raw_messages WHERE triage_pool = 'support_faq' {and_sql}
                    ORDER BY created_at DESC LIMIT 12
                    """,
                    params,
                ).fetchall()
                noise_rows = conn.execute(
                    f"""
                    SELECT id, source_type, channel_name, chat_id, author_display, title, original_content, triage_reason, created_at
                    FROM raw_messages WHERE triage_pool = 'noise' {and_sql}
                    ORDER BY created_at DESC LIMIT 12
                    """,
                    params,
                ).fetchall()
                spot_checks = conn.execute(
                    f"""
                    SELECT id, source_type, channel_name, author_display, title, original_content, triage_pool,
                           triage_reason, spot_check_verdict, created_at
                    FROM raw_messages
                    WHERE is_borderline = 1 AND spot_check_verdict = '' {and_sql}
                    ORDER BY created_at DESC LIMIT 3
                    """,
                    params,
                ).fetchall()
        by_channel = {
            row["source_type"]: {key: row[key] for key in ("total", "live", "signals")} for row in channel_rows
        }
        total = sum(row["total"] for row in channel_rows)
        noise = sum(row["noise"] for row in channel_rows)
        resurfaced = topic_counts.get("resurfaced", 0)
        return {
            "project_slug": slug or "all",
            "generated_at": utcnow_iso(),
            "scanned_total": total,
            "noise_blocked": noise,
            "noise_ratio_pct": round((noise / total) * 100) if total else 0,
            "support_faq_count": sum(row["faq"] for row in channel_rows),
            "signal_messages": sum(row["signals"] for row in channel_rows),
            "active_topics_count": topic_counts.get("active", 0) + resurfaced,
            "resurfaced_count": resurfaced,
            "snoozed_count": topic_counts.get("snoozed", 0),
            "faq_items": [dict(row) for row in faq_rows],
            "noise_items": [dict(row) for row in noise_rows],
            "by_channel": by_channel,
            "borderline_spot_checks": [dict(row) for row in spot_checks],
            "top_topics": self.list_topics(status="active", project_slug=slug, limit=6, include_quotes=include_quotes),
        }

    def submit_spot_check(
        self, raw_message_id: int, verdict: str, rationale: str = "", *, project_slug: str | None = None
    ) -> dict[str, Any]:
        """3-second founder spot check: keep_signal | good_drop | move_faq. Updates Episodic Memory & triggers Promotion Gate."""
        if verdict not in ("keep_signal", "good_drop", "move_faq"):
            raise ValueError("verdict must be keep_signal | good_drop | move_faq")
        with self.db.connect() as conn:
            msg = conn.execute("SELECT * FROM raw_messages WHERE id = ?", (raw_message_id,)).fetchone()
            if not msg or (project_slug is not None and msg["project_slug"] != project_slug):
                raise ValueError("Message not found")
            slug = msg["project_slug"]
            orig_pool = msg["triage_pool"]
            new_pool = {"keep_signal": "signal", "good_drop": "noise", "move_faq": "support_faq"}[verdict]
            original_topic_id = topic_id = msg["topic_id"]
            if new_pool == "signal" and not topic_id:
                mod = self._detect_module(f"{msg['title']} {msg['original_content']}", json.loads(msg["metadata_json"] or "{}"))
                topic_id = self._find_or_create_topic(conn, msg["title"], msg["original_content"], mod, msg["created_at"], project_slug=slug)
            elif new_pool != "signal":
                topic_id = None
            conn.execute(
                "UPDATE raw_messages SET triage_pool = ?, topic_id = ?, spot_check_verdict = ? WHERE id = ?",
                (new_pool, topic_id, verdict, raw_message_id),
            )
        for affected_id in {topic_id, original_topic_id} - {None}:
            self.recompute_topic_dimensions(affected_id)

        case = self.memory.record_episodic_case(
            raw_message_id=raw_message_id,
            sample_text=f"{msg['title']} — {msg['original_content']}",
            channel=msg["source_type"],
            original_pool=orig_pool,
            founder_verdict=verdict,
            rationale=rationale or f"主理人灰区抽检判定: {verdict}",
            tags=[msg["source_type"], new_pool],
            project_slug=slug,
        )

        gate_result = None
        if new_pool != orig_pool:
            kws = re.findall(r"[a-zA-Z0-9\u4e00-\u9fff]{3,}", msg["title"] or msg["original_content"])[:3]
            rule_type = "triage_noise" if new_pool == "noise" else ("triage_faq" if new_pool == "support_faq" else "consolidation")
            gate_result = self.memory.add_or_update_rule(
                rule_key=f"spotcheck_{rule_type}_{'_'.join(k.lower() for k in kws[:2])}",
                rule_type=rule_type,
                title=f"灰区纠偏候选规则 ({new_pool})",
                rule_text=rationale or f"将类似「{msg['title'][:40]}」的消息分流至 {new_pool}",
                pattern_keywords=kws,
                explicit_command=False,
                created_by="spot_check",
                project_slug=slug,
            )
        return {"ok": True, "new_pool": new_pool, "episodic_case": case, "promotion_gate": gate_result}

    def merge_topics(
        self, target_topic_id: int, source_topic_id: int, *, project_slug: str | None = None
    ) -> dict[str, Any]:
        if target_topic_id == source_topic_id:
            raise ValueError("不能合并同一个议题")
        with self.db.connect() as conn:
            t1 = conn.execute("SELECT * FROM topics WHERE id = ?", (target_topic_id,)).fetchone()
            t2 = conn.execute("SELECT * FROM topics WHERE id = ?", (source_topic_id,)).fetchone()
            if not t1 or not t2:
                raise ValueError("指定的议题 ID 不存在")
            slug = t1["project_slug"]
            if slug != t2["project_slug"] or (project_slug is not None and slug != project_slug):
                raise ValueError("只能合并同一项目的议题")
            conn.execute("UPDATE raw_messages SET topic_id = ? WHERE topic_id = ? AND project_slug = ?", (target_topic_id, source_topic_id, slug))
            conn.execute("UPDATE drafts SET topic_id = ? WHERE topic_id = ? AND project_slug = ?", (target_topic_id, source_topic_id, slug))
            conn.execute("DELETE FROM topics WHERE id = ?", (source_topic_id,))
        dims = self.recompute_topic_dimensions(target_topic_id)
        return {"ok": True, "merged_into": target_topic_id, "removed": source_topic_id, "dimensions": dims}

    def split_topic(self, topic_id: int, *, project_slug: str | None = None) -> dict[str, Any]:
        with self.db.connect() as conn:
            topic = conn.execute("SELECT project_slug FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not topic or (project_slug is not None and topic["project_slug"] != project_slug):
                raise ValueError("Topic not found")
            msgs = conn.execute(
                "SELECT * FROM raw_messages WHERE topic_id = ? AND project_slug = ? AND triage_pool = 'signal' ORDER BY created_at DESC",
                (topic_id, topic["project_slug"]),
            ).fetchall()
            if len(msgs) < 2:
                raise ValueError("该议题下仅有 1 条原话，无需拆分")
            moved = msgs[0]
            now = utcnow_iso()
            pslug = (moved["project_slug"] if "project_slug" in moved.keys() else "hypit") or "hypit"
            cur = conn.execute(
                "INSERT INTO topics (project_slug, title, summary, module, status, created_at, updated_at, last_activity_at) VALUES (?, ?, ?, 'core', 'active', ?, ?, ?)",
                (pslug, moved["title"] or moved["original_content"][:60], moved["original_content"][:200], now, now, moved["created_at"]),
            )
            new_id = int(cur.lastrowid)
            conn.execute("UPDATE raw_messages SET topic_id = ? WHERE id = ?", (new_id, moved["id"]))
        self.recompute_topic_dimensions(topic_id)
        self.recompute_topic_dimensions(new_id)
        return {"ok": True, "original_topic_id": topic_id, "new_topic_id": new_id}
