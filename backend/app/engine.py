from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .connectors.beeper import BeeperConnector
from .connectors.discord_conn import DiscordConnector
from .connectors.github_conn import GitHubConnector
from .connectors.reddit_conn import RedditConnector
from .connectors.x_conn import XPublicConnector
from .db import Database, utcnow_iso
from .llm import DeepSeekClient
from .memory import MemoryService
from .sandbox import SANDBOX_MESSAGES, SANDBOX_USERS
from .sanitizer import sanitize_for_llm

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
        active_rules = self.memory.list_rules(include_history=False)
        combined = f"{title} {content}".strip()
        low = combined.lower()
        similar_cases = self.memory.find_similar_cases(combined, limit=2)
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
            "Return JSON: {\"pool\": \"noise|support_faq|signal\", \"reason\": \"brief Chinese objective reason\", \"is_borderline\": bool, \"hit_non_goal\": bool}."
        )
        user_prompt = (
            f"Project: {project_label}\n"
            f"Active Constitution Rules:\n{rules_summary}\n\n"
            f"Similar Episodic Precedents:\n{cases_summary or 'None'}\n\n"
            f"Source: {source_type}\nTitle: {title}\nContent: {content[:1200]}"
        )
        llm_res = await self.llm.chat_json(sys_prompt, user_prompt, max_tokens=220)
        if llm_res and llm_res.get("pool") in ("noise", "support_faq", "signal"):
            provider = self.llm.get_provider_name()
            return {
                "pool": llm_res["pool"],
                "reason": str(llm_res.get("reason") or f"{provider} 客观分流"),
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
                LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id
                WHERE rm.topic_id = ? AND rm.triage_pool = 'signal'
                ORDER BY rm.created_at DESC
                """,
                (topic_id,),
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
        self, item: dict[str, Any], is_sandbox: bool = False, project_slug: str = "hypit"
    ) -> dict[str, Any]:
        slug = (item.get("project_slug") or project_slug or "hypit").strip().lower()
        source_type = item["source_type"]
        external_id = item["external_id"]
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
        )

        with self.db.connect() as conn:
            exists = conn.execute(
                "SELECT id, topic_id FROM raw_messages WHERE source_type = ? AND external_id = ?",
                (source_type, external_id),
            ).fetchone()
            if exists:
                return {"inserted": False, "id": int(exists["id"]), "topic_id": exists["topic_id"]}

        triage = await self.triage_message(title, content, source_type, metadata, project_slug=slug)
        pool = triage["pool"]
        module = self._detect_module(f"{title} {content}", metadata)
        if module == "core" and metadata.get("repo") and "/" in str(metadata["repo"]):
            # For multi-repo monitors like vincentwei1021, use the repo name as module tag
            if slug != "hypit":
                module = str(metadata["repo"]).split("/", 1)[1][:28]

        topic_id: int | None = None
        with self.db.connect() as conn:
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

    async def load_sandbox(self) -> dict[str, Any]:
        """One-click import of high-fidelity hypit 4-channel sandbox dataset (Discord + X + GitHub PR + Reddit)."""
        now = utcnow_iso()
        with self.db.connect() as conn:
            for u in SANDBOX_USERS:
                existing = conn.execute(
                    "SELECT id FROM canonical_users WHERE display_name = ? AND invalidated_at IS NULL",
                    (u["display_name"],),
                ).fetchone()
                if not existing:
                    conn.execute(
                        """
                        INSERT INTO canonical_users (display_name, aliases_json, role_badges_json, is_priority_watch, valid_from)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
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
            res = await self.ingest_message(msg, is_sandbox=True)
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
            if m.get("isSender") or not m.get("text"):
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
        beeper_disc_cache: dict[str, dict[str, Any]] = {}

        summary: dict[str, Any] = {
            "project_slug": target_slug or "all",
            "synced_sources": [],
            "inserted": 0,
            "errors": [],
        }
        touched_projects: set[str] = set()
        now = utcnow_iso()
        for src in sources:
            pslug = (src["project_slug"] or "hypit").strip().lower()
            touched_projects.add(pslug)
            group = all_groups.get(pslug) or self.db.get_active_project_group()
            group_keywords = [k.lower() for k in (group.get("keywords") or []) if k.strip()] or [pslug]

            stype = src["source_type"]
            ident = (src["identifier"] or "").strip()
            src_meta = json.loads(src["metadata_json"] or "{}")
            updated_meta: dict[str, Any] | None = None
            source_note = ""
            fetched: list[dict[str, Any]] = []
            try:
                if stype == "github_repo":
                    fetched = await self.github.fetch_repo_signals(ident, limit_prs=6, limit_issues=8)
                elif stype == "github_user":
                    bundle = await self.github.fetch_user_all_repos_signals(ident, limit=25, enrich_prs=6)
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
                    fetched = list(bundle.get("posts") or [])
                    prof = bundle.get("profile") or {}
                    updated_meta = {**src_meta}
                    for pk in ("followers", "posts_count", "bio", "display_name"):
                        if prof.get(pk):
                            updated_meta[pk] = prof[pk]
                    updated_meta["via"] = bundle.get("via", "jina_public")
                    source_note = f"@{ident} ({prof.get('followers') or '?'} followers · {len(fetched)} 条最新动态)"
                elif stype == "discord_server":
                    bundle = await self.discord.fetch_server_bundle(ident, metadata=src_meta)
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
                        chats = [
                            c for c in (beeper_disc_cache[q_key].get("items") or []) if c.get("channel") == channel_type
                        ]
                        matched_chats = (
                            chats
                            if channel_type == "x"
                            else [
                                c
                                for c in chats
                                if any(
                                    kw in f"{c.get('display_name', '')} {c.get('description', '')}".lower()
                                    for kw in group_keywords
                                )
                            ]
                        )
                        for ch_item in matched_chats[:10]:
                            cid = str(ch_item.get("identifier") or "")
                            if not cid:
                                continue
                            raw_msgs = await self.beeper.fetch_chat_messages(cid, limit=20)
                            fetched.extend(
                                self._beeper_msgs_to_items(
                                    raw_msgs,
                                    channel_type=channel_type,
                                    chat_id=cid,
                                    channel_name=ch_item.get("display_name") or src["display_name"],
                                    now=now,
                                )
                            )
                        source_note = f"扫描 Beeper {channel_type.upper()} 会话 {len(matched_chats)}/{len(chats)} 个"
                    elif ident.startswith("!"):
                        raw_msgs = await self.beeper.fetch_chat_messages(ident, limit=25)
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
                        fetched = await self.x_public.fetch_handle_posts(ident, limit=12)
                        source_note = f"已按公开 X 时间线回退拉取 @{ident}"
                    else:
                        bundle = await self.discord.fetch_server_bundle(ident, metadata=src_meta)
                        fetched = list(bundle.get("messages") or [])
                        source_note = bundle.get("note", "")
            except Exception as exc:
                summary["errors"].append(
                    {"project_slug": pslug, "source_type": stype, "source": ident, "error": str(exc)}
                )
                continue

            src_inserted = 0
            for item in fetched:
                res = await self.ingest_message(item, is_sandbox=False, project_slug=pslug)
                if res["inserted"]:
                    src_inserted += 1
                    summary["inserted"] += 1
            with self.db.connect() as conn:
                if updated_meta is not None:
                    conn.execute(
                        "UPDATE monitored_sources SET last_synced_at = ?, metadata_json = ? WHERE id = ?",
                        (now, json.dumps(updated_meta, ensure_ascii=False), src["id"]),
                    )
                else:
                    conn.execute("UPDATE monitored_sources SET last_synced_at = ? WHERE id = ?", (now, src["id"]))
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

        global_auto = self.db.get_setting("beeper_github_auto_push", "false").strip().lower() in ("true", "1", "yes")
        if push_github_feed:
            if target_slug:
                proj_notify = self.db.get_setting(f"beeper_notify_{target_slug}", "").strip().lower()
                should_push = (proj_notify in ("true", "1", "yes", "on")) if proj_notify else global_auto
                if should_push:
                    gh_feed_res = await self.push_github_signals_to_beeper(limit=10, project_slug=target_slug)
                    summary["beeper_github_feed"] = gh_feed_res
            else:
                per_project_push: dict[str, Any] = {}
                for pslug in sorted(touched_projects):
                    proj_notify = self.db.get_setting(f"beeper_notify_{pslug}", "").strip().lower()
                    should_push = (proj_notify in ("true", "1", "yes", "on")) if proj_notify else global_auto
                    g = all_groups.get(pslug)
                    if should_push and g and g.get("github_feed_chat_id"):
                        per_project_push[pslug] = await self.push_github_signals_to_beeper(
                            limit=8, project_slug=pslug
                        )
                if per_project_push:
                    summary["beeper_github_feeds"] = per_project_push
                active_slug = self.db.get_active_project_group().get("slug", "hypit")
                if active_slug in per_project_push:
                    summary["beeper_github_feed"] = per_project_push[active_slug]
        return summary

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
        url = (row.get("url") or "").strip()
        if url:
            lines.append(f"- **直达链接**：{url}")
        return "\n".join(lines)

    async def push_github_signals_to_beeper(
        self,
        *,
        limit: int = 10,
        force: bool = False,
        include_sandbox: bool = False,
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        """Push filtered GitHub Issues & PRs into the project's dedicated Beeper GitHub Live Feed room (deduplicated)."""
        group = (
            self.db.get_project_group(project_slug)
            if project_slug
            else self.db.get_active_project_group()
        ) or self.db.get_active_project_group()
        slug = (project_slug or group.get("slug") or "hypit").strip().lower()
        chat_id = (group.get("github_feed_chat_id") or "").strip()
        if not chat_id and not project_slug:
            chat_id = self.db.get_setting("beeper_github_feed_chat_id", "").strip()
        if not chat_id:
            return {
                "ok": False,
                "project_slug": slug,
                "pushed": 0,
                "skipped": 0,
                "message": f"项目 `{slug}` 尚未配置 Beeper GitHub 实时推送独立会话",
            }

        where_sandbox = "" if include_sandbox else "AND rm.is_sandbox = 0"
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT rm.*, t.title AS topic_title, t.module AS topic_module
                FROM raw_messages rm
                LEFT JOIN topics t ON rm.topic_id = t.id
                WHERE rm.project_slug = ? AND rm.source_type IN ('github_pr', 'github_issue') {where_sandbox}
                ORDER BY rm.created_at DESC
                LIMIT ?
                """,
                (slug, limit),
            ).fetchall()

        if not rows and not include_sandbox:
            with self.db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT rm.*, t.title AS topic_title, t.module AS topic_module
                    FROM raw_messages rm
                    LEFT JOIN topics t ON rm.topic_id = t.id
                    WHERE rm.project_slug = ? AND rm.source_type IN ('github_pr', 'github_issue')
                    ORDER BY rm.created_at DESC
                    LIMIT ?
                    """,
                    (slug, limit),
                ).fetchall()

        pushed = 0
        skipped = 0
        errors: list[str] = []
        for r in reversed(rows):
            row = dict(r)
            item_key = f"{row['source_type']}:{row['external_id']}"
            if not force:
                with self.db.connect() as conn:
                    already = conn.execute(
                        "SELECT id FROM beeper_feed_deliveries WHERE chat_id = ? AND feed_type = 'github_feed' AND item_key = ?",
                        (chat_id, item_key),
                    ).fetchone()
                if already:
                    skipped += 1
                    continue

            text = self._format_github_beeper_message(row)
            res = await self.beeper.send_message(chat_id, text)
            if res.get("ok"):
                pushed += 1
                now = utcnow_iso()
                with self.db.connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO beeper_feed_deliveries (chat_id, feed_type, item_key, beeper_message_id, delivered_at)
                        VALUES (?, 'github_feed', ?, ?, ?)
                        ON CONFLICT(chat_id, feed_type, item_key) DO UPDATE SET
                            beeper_message_id = excluded.beeper_message_id,
                            delivered_at = excluded.delivered_at
                        """,
                        (chat_id, item_key, str(res.get("message_id", "")), now),
                    )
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
        ) or self.db.get_active_project_group()
        slug = (project_slug or group.get("slug") or "hypit").strip().lower()
        group_name = group.get("name") or slug
        chat_id = (group.get("demo_chat_id") or "").strip()
        if not chat_id and not project_slug:
            chat_id = self.db.get_setting("beeper_demo_chat_id", "").strip()
        if not chat_id:
            return {"ok": False, "message": f"项目 `{slug}` 尚未配置 Beeper 独立指令会话"}

        briefing = self.get_daily_briefing(project_slug=slug)
        topics = briefing.get("top_topics", [])[:6]
        by_ch = briefing.get("by_channel") or {}
        gh_cnt = (by_ch.get("github_pr", {}).get("total", 0)) + (by_ch.get("github_issue", {}).get("total", 0))
        gh_live = (by_ch.get("github_pr", {}).get("live", 0)) + (by_ch.get("github_issue", {}).get("live", 0))
        x_cnt = by_ch.get("x", {}).get("total", 0)
        x_live = by_ch.get("x", {}).get("live", 0)
        dc_cnt = by_ch.get("discord", {}).get("total", 0)
        dc_live = by_ch.get("discord", {}).get("live", 0)
        rd_cnt = by_ch.get("reddit", {}).get("total", 0)
        lines = [
            f"**🛡️ [{group_name}] Signal-First 司令部 · 跨渠道去重简报**",
            (
                f"- **扫描总消息**：{briefing.get('scanned_total', 0)} 条 · "
                f"**拦截纯噪音**：{briefing.get('noise_blocked', 0)} 条（{briefing.get('noise_ratio_pct', 0)}%） · "
                f"**剥离 FAQ**：{briefing.get('support_faq_count', 0)} 条 · "
                f"**有效去重议题**：{briefing.get('active_topics_count', 0)} 个"
            ),
            (
                f"- **来源分布**：GitHub {gh_cnt}（实时 {gh_live}） · "
                f"X {x_cnt}（实时 {x_live}） · "
                f"Discord {dc_cnt}（实时 {dc_live}） · Reddit {rd_cnt}"
            ),
            "",
            "**高优先跨渠道有效议题（客观 7 维呈现，无黑盒打分）：**",
        ]
        if not topics:
            lines.append("- 当前暂无已入库议题（发送 `/sync` 立即拉取最新实时信号）。")
        for t in topics:
            dims = t.get("dimensions", {})
            reach = (dims.get("independent_reach") or {}).get("value", "")
            ev = (dims.get("evidence_completeness") or {}).get("value", "")
            prs = t.get("linked_pr_numbers") or []
            pr_str = f" · 关联 PR #{', #'.join(str(p) for p in prs)}" if prs else ""
            lines.append(f"- **Topic #{t['id']}｜{t['title']}**（`{t['module']}`{pr_str}）— {reach} · {ev}")

        lines.append("")
        lines.append("> 💡 Safe-by-Default 已开启：所有外部 Discord / X 回复仅写入原生草稿箱，绝不自动对外发送。")
        res = await self.beeper.send_message(chat_id, "\n".join(lines))
        return {
            "ok": bool(res.get("ok")),
            "chat_id": chat_id,
            "project_slug": slug,
            "message": f"已将 [{group_name}] 今日去重简报推送至 Beeper 会话" if res.get("ok") else res.get("message", "推送失败"),
        }

    def list_topics(
        self,
        *,
        status: str | None = None,
        module: str | None = None,
        with_pr_only: bool = False,
        multi_channel_only: bool = False,
        sort_by: str = "recent",
        project_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if project_slug:
                rows = conn.execute(
                    "SELECT * FROM topics WHERE project_slug = ? ORDER BY last_activity_at DESC",
                    (project_slug.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM topics ORDER BY last_activity_at DESC").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                t = dict(r)
                dims = json.loads(t.pop("dimensions_json", "{}") or "{}")
                pr_nums = json.loads(t.pop("linked_pr_numbers_json", "[]") or "[]")
                msgs = conn.execute(
                    """
                    SELECT rm.*, cu.display_name AS canonical_name, cu.role_badges_json, cu.is_priority_watch
                    FROM raw_messages rm
                    LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id
                    WHERE rm.topic_id = ? AND rm.triage_pool = 'signal'
                    ORDER BY rm.created_at DESC
                    """,
                    (t["id"],),
                ).fetchall()
                if not msgs:
                    continue
                if not dims:
                    dims = self.recompute_topic_dimensions(t["id"]) or {}
                quotes = []
                for m in msgs:
                    quotes.append(
                        {
                            "id": m["id"],
                            "source_type": m["source_type"],
                            "channel_name": m["channel_name"],
                            "chat_id": m["chat_id"],
                            "url": m["url"],
                            "author_handle": m["author_handle"],
                            "author_display": m["canonical_name"] or m["author_display"],
                            "canonical_user_id": m["canonical_user_id"],
                            "is_priority_watch": bool(m["is_priority_watch"]),
                            "title": m["title"],
                            "content": m["original_content"],
                            "triage_reason": m["triage_reason"],
                            "triage_method": m["triage_method"],
                            "metadata": json.loads(m["metadata_json"] or "{}"),
                            "created_at": m["created_at"],
                        }
                    )
                t["dimensions"] = dims
                t["linked_pr_numbers"] = pr_nums
                t["quotes"] = quotes
                reach = dims.get("independent_reach", {})
                t["unique_users"] = reach.get("unique_users", len({q["author_handle"] for q in quotes}))
                t["channel_count"] = reach.get("channel_count", 1)
                t["channels"] = reach.get("channels", [])

                if status and status != "all":
                    if status == "active" and t["status"] not in ("active", "resurfaced"):
                        continue
                    elif status != "active" and t["status"] != status:
                        continue
                if module and module != "all" and t["module"] != module:
                    continue
                if with_pr_only and not pr_nums:
                    continue
                if multi_channel_only and t["channel_count"] < 2:
                    continue
                out.append(t)

        if sort_by == "mentions":
            out.sort(key=lambda x: (x["status"] != "resurfaced", -x["unique_users"], -x["channel_count"]))
        elif sort_by == "channels":
            out.sort(key=lambda x: (x["status"] != "resurfaced", -x["channel_count"], -x["unique_users"]))
        else:
            out.sort(key=lambda x: (x["status"] != "resurfaced", x["last_activity_at"]), reverse=False)
            out.sort(key=lambda x: (1 if x["status"] == "resurfaced" else 0, x["last_activity_at"]), reverse=True)
        return out

    async def snooze_topic(self, topic_id: int, reason: str = "暂缓 / 下个版本再看", days: int = 7) -> dict[str, Any]:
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
                "SELECT chat_id FROM raw_messages WHERE topic_id = ? AND chat_id != '' LIMIT 1", (topic_id,)
            ).fetchone()
        if msg and msg["chat_id"]:
            rem = await self.beeper.set_chat_reminder(msg["chat_id"], until_iso)
            beeper_note = rem.get("message", "")
        return {"ok": True, "topic_id": topic_id, "status": "snoozed", "snooze_until": until_iso, "beeper_reminder": beeper_note}

    async def simulate_resurface_spike(self, topic_id: int) -> dict[str, Any]:
        """Add 2 new independent users across channels to a snoozed topic so founder can verify threshold re-surface immediately."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not row:
                raise ValueError("Topic not found")
            topic = dict(row)

        spike_specs = [
            ("x", "X Mentions & DMs", f"@spike_creator_{topic_id}_a"),
            ("reddit", "r/OpenSourceAI", f"u/spike_builder_{topic_id}_b"),
        ]
        resolved_users = [
            (src, chan, author, self.memory.resolve_or_create_user(src, author, author, ["新发版复现用户"]))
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
                    (source_type, external_id, channel_name, chat_id, url, author_handle, author_display,
                     canonical_user_id, title, original_content, sanitized_content, triage_pool, triage_reason,
                     triage_method, is_borderline, topic_id, metadata_json, is_sandbox, created_at, ingested_at)
                    VALUES (?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, 'signal', '新独立用户补充复现证据', 'rules', 0, ?, ?, 1, ?, ?)
                    """,
                    (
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
    ) -> dict[str, Any]:
        """One-click stance (adopt | snooze | decline | clarify) + channel-adapted draft + optional Beeper native draft push."""
        with self.db.connect() as conn:
            topic = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not topic:
                raise ValueError("Topic not found")
            msgs = conn.execute(
                "SELECT * FROM raw_messages WHERE topic_id = ? ORDER BY created_at DESC", (topic_id,)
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
            await self.snooze_topic(topic_id, reason or "暂缓 / 下个版本再看")
        elif action_type == "decline":
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE topics SET status = 'declined', snooze_reason = ?, updated_at = ? WHERE id = ?",
                    (reason or "偏离当前核心定位", now, topic_id),
                )

        tone_map = {
            "github": "严谨专业、直指技术细节与代码/测试标准，使用简洁英文或中英双语。",
            "discord": "社区友好、透明坦诚、有主理人温度，适合开源群聊。",
            "x": "简短精炼、有网感、不超过 240 字符，适合 X 公开回复或私信。",
            "reddit": "坦诚有干货、尊重技术社区氛围，避免营销腔。",
        }
        action_desc = {
            "adopt": "采纳该信号/PR，同步后续排期或合并计划",
            "snooze": "已知晓但本版本暂缓，说明原因与后续唤醒计划",
            "decline": "礼貌但清晰地婉拒（如撞上 NON_GOALS 或水 PR），附上具体理由",
            "clarify": "追问补齐上下文（Clarification Boomerang）：礼貌要求补充 SVML 片段、报错日志、OS/Node 版本或复现步骤",
        }.get(action_type, action_type)

        quotes_snippet = "\n".join(f"- [{m['source_type']}] {m['author_display']}: {m['sanitized_content'][:220]}" for m in msgs[:4])
        topic_slug = (topic["project_slug"] if "project_slug" in topic.keys() else "hypit") or "hypit"
        group = self.db.get_project_group(topic_slug) or self.db.get_active_project_group()
        project_label = group.get("name") or topic_slug
        project_desc = group.get("description") or project_label
        llm_draft = await self.llm.chat_text(
            system_prompt=(
                f"You draft replies for the maintainer/founder of '{project_label}' ({project_desc}). "
                f"Channel style ({channel}): {tone_map.get(channel, '')} "
                f"Output ONLY the ready-to-send reply text, no preamble."
            ),
            user_prompt=(
                f"Action: {action_desc}\nFounder note/reason: {reason or 'None'}\n"
                f"Topic: {topic['title']}\nSummary: {topic['summary']}\nEvidence:\n{quotes_snippet}"
            ),
        )
        draft_text = llm_draft or self._fallback_draft(topic["title"], action_type, channel, reason)

        beeper_chat_id = ""
        for m in msgs:
            if m["chat_id"] and (
                (channel == "discord" and m["source_type"] == "discord")
                or (channel == "x" and m["source_type"] == "x")
            ):
                beeper_chat_id = m["chat_id"]
                break
        if not beeper_chat_id:
            for m in msgs:
                if m["chat_id"]:
                    beeper_chat_id = m["chat_id"]
                    break

        pushed = 0
        push_status = "已保存在本地草稿箱（Safe-by-Default，未自动发送）"
        if push_to_beeper and channel in ("discord", "x", "github"):
            push_res = await self.beeper.write_draft_in_place(
                beeper_chat_id, draft_text, fallback_chat_id=group.get("demo_chat_id") or None
            )
            pushed = 1 if push_res.get("ok") else 0
            push_status = push_res.get("message", push_status)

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

    def _fallback_draft(self, title: str, action_type: str, channel: str, reason: str) -> str:
        why = f"（{reason}）" if reason else ""
        if action_type == "clarify":
            if channel == "x":
                return f"Thanks for flagging this! Could you share your OS + minimal SVML snippet / error log so we can repro fast?"
            if channel == "github":
                return (
                    f"Thanks for reporting `{title}`! To reproduce this reliably, could you please share:\n"
                    f"1. OS / Node / FFmpeg version\n2. Minimal SVML script triggering the issue\n3. Full stdout/stderr log snippet"
                )
            return f"感谢反馈「{title}」！为了快速定位，方便贴一下你的系统环境、最小复现 SVML 片段以及完整报错日志吗？补齐后我这边直接跟进。"
        if action_type == "decline":
            if channel == "github":
                return f"Thanks for taking the time to submit this. We're going to pass on this direction for now{why} to keep hypit focused on Video-as-Code / SVML primitives."
            if channel == "x":
                return f"Appreciate the idea! Keeping hypit strictly Video-as-Code right now{why}, so we're passing on this one."
            return f"感谢提议！为了保证 hypit 专注在 Video-as-Code / SVML 核心架构上，这个方向我们目前决定暂不纳入{why}，欢迎继续提引擎层面的改进建议。"
        if action_type == "snooze":
            if channel == "x":
                return f"Logged & tracked! Focusing on core runtime stability first{why} — we'll revisit this in the next milestone."
            return f"已收到并记入观察池！当前版本优先攻坚核心稳定性{why}，暂缓到下个版本评估；如果社区复现增多会自动拉回优先队列。"
        # adopt
        if channel == "github":
            return f"Solid catch — we're adopting this for the current milestone{why}. Reviewing the implementation details and test coverage next."
        if channel == "x":
            return f"Great signal — adopting this now{why}. Will tag you once the fix lands!"
        if channel == "reddit":
            return f"Really appreciate the concrete breakdown here. We're adopting this into our active hypit sprint{why} and will follow up with the release notes once merged."
        return f"非常有价值的反馈，已正式采纳进入当前开发排期{why}！合并修复后会第一时间回来同步大家。"

    def get_daily_briefing(self, project_slug: str | None = None) -> dict[str, Any]:
        slug = project_slug.strip().lower() if project_slug else None
        where_sql = "WHERE project_slug = ?" if slug else ""
        and_sql = "AND project_slug = ?" if slug else ""
        p_tuple = (slug,) if slug else ()
        with self.db.connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM raw_messages {where_sql}", p_tuple).fetchone()[0]
            noise = conn.execute(
                f"SELECT COUNT(*) FROM raw_messages WHERE triage_pool = 'noise' {and_sql}", p_tuple
            ).fetchone()[0]
            faq = conn.execute(
                f"SELECT COUNT(*) FROM raw_messages WHERE triage_pool = 'support_faq' {and_sql}", p_tuple
            ).fetchone()[0]
            signal = conn.execute(
                f"SELECT COUNT(*) FROM raw_messages WHERE triage_pool = 'signal' {and_sql}", p_tuple
            ).fetchone()[0]
            faq_rows = conn.execute(
                f"SELECT id, source_type, channel_name, author_display, title, triage_reason, created_at FROM raw_messages WHERE triage_pool = 'support_faq' {and_sql} ORDER BY created_at DESC LIMIT 12",
                p_tuple,
            ).fetchall()
            noise_rows = conn.execute(
                f"SELECT id, source_type, channel_name, chat_id, author_display, title, original_content, triage_reason, created_at FROM raw_messages WHERE triage_pool = 'noise' {and_sql} ORDER BY created_at DESC LIMIT 12",
                p_tuple,
            ).fetchall()
            spot_checks = conn.execute(
                f"""
                SELECT id, source_type, channel_name, author_display, title, original_content, triage_pool, triage_reason, spot_check_verdict, created_at
                FROM raw_messages
                WHERE is_borderline = 1 AND spot_check_verdict = '' {and_sql}
                ORDER BY created_at DESC LIMIT 3
                """,
                p_tuple,
            ).fetchall()
            channel_rows = conn.execute(
                f"""
                SELECT source_type,
                       COUNT(*) AS total,
                       SUM(CASE WHEN is_sandbox = 0 THEN 1 ELSE 0 END) AS live,
                       SUM(CASE WHEN triage_pool = 'signal' THEN 1 ELSE 0 END) AS signals
                FROM raw_messages
                {where_sql}
                GROUP BY source_type
                """,
                p_tuple,
            ).fetchall()
        by_channel = {
            r["source_type"]: {
                "total": int(r["total"] or 0),
                "live": int(r["live"] or 0),
                "signals": int(r["signals"] or 0),
            }
            for r in channel_rows
        }
        topics = self.list_topics(status="active", project_slug=slug)
        resurfaced = [t for t in topics if t["status"] == "resurfaced"]
        snoozed = self.list_topics(status="snoozed", project_slug=slug)
        noise_ratio_pct = round((noise / total) * 100) if total > 0 else 0
        return {
            "project_slug": slug or "all",
            "generated_at": utcnow_iso(),
            "scanned_total": total,
            "noise_blocked": noise,
            "noise_ratio_pct": noise_ratio_pct,
            "support_faq_count": faq,
            "signal_messages": signal,
            "active_topics_count": len(topics),
            "resurfaced_count": len(resurfaced),
            "snoozed_count": len(snoozed),
            "faq_items": [dict(r) for r in faq_rows],
            "noise_items": [dict(r) for r in noise_rows],
            "by_channel": by_channel,
            "borderline_spot_checks": [dict(r) for r in spot_checks],
            "top_topics": topics[:6],
        }

    def submit_spot_check(self, raw_message_id: int, verdict: str, rationale: str = "") -> dict[str, Any]:
        """3-second founder spot check: keep_signal | good_drop | move_faq. Updates Episodic Memory & triggers Promotion Gate."""
        if verdict not in ("keep_signal", "good_drop", "move_faq"):
            raise ValueError("verdict must be keep_signal | good_drop | move_faq")
        with self.db.connect() as conn:
            msg = conn.execute("SELECT * FROM raw_messages WHERE id = ?", (raw_message_id,)).fetchone()
            if not msg:
                raise ValueError("Message not found")
            orig_pool = msg["triage_pool"]
            new_pool = {"keep_signal": "signal", "good_drop": "noise", "move_faq": "support_faq"}[verdict]
            topic_id = msg["topic_id"]
            if new_pool == "signal" and not topic_id:
                mod = self._detect_module(f"{msg['title']} {msg['original_content']}", json.loads(msg["metadata_json"] or "{}"))
                topic_id = self._find_or_create_topic(conn, msg["title"], msg["original_content"], mod, msg["created_at"])
            elif new_pool != "signal":
                topic_id = None
            conn.execute(
                "UPDATE raw_messages SET triage_pool = ?, topic_id = ?, spot_check_verdict = ? WHERE id = ?",
                (new_pool, topic_id, verdict, raw_message_id),
            )
        if topic_id:
            self.recompute_topic_dimensions(topic_id)

        case = self.memory.record_episodic_case(
            raw_message_id=raw_message_id,
            sample_text=f"{msg['title']} — {msg['original_content']}",
            channel=msg["source_type"],
            original_pool=orig_pool,
            founder_verdict=verdict,
            rationale=rationale or f"主理人灰区抽检判定: {verdict}",
            tags=[msg["source_type"], new_pool],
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
            )
        return {"ok": True, "new_pool": new_pool, "episodic_case": case, "promotion_gate": gate_result}

    def merge_topics(self, target_topic_id: int, source_topic_id: int) -> dict[str, Any]:
        if target_topic_id == source_topic_id:
            raise ValueError("不能合并同一个议题")
        with self.db.connect() as conn:
            t1 = conn.execute("SELECT * FROM topics WHERE id = ?", (target_topic_id,)).fetchone()
            t2 = conn.execute("SELECT * FROM topics WHERE id = ?", (source_topic_id,)).fetchone()
            if not t1 or not t2:
                raise ValueError("指定的议题 ID 不存在")
            conn.execute("UPDATE raw_messages SET topic_id = ? WHERE topic_id = ?", (target_topic_id, source_topic_id))
            conn.execute("UPDATE drafts SET topic_id = ? WHERE topic_id = ?", (target_topic_id, source_topic_id))
            conn.execute("DELETE FROM topics WHERE id = ?", (source_topic_id,))
        dims = self.recompute_topic_dimensions(target_topic_id)
        return {"ok": True, "merged_into": target_topic_id, "removed": source_topic_id, "dimensions": dims}

    def split_topic(self, topic_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            msgs = conn.execute(
                "SELECT * FROM raw_messages WHERE topic_id = ? AND triage_pool = 'signal' ORDER BY created_at DESC",
                (topic_id,),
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
