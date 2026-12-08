from __future__ import annotations

import json
import re
from typing import Any, AsyncIterator

from .db import Database, utcnow_iso
from .engine import SignalEngine
from .llm import DeepSeekClient
from .memory import MemoryService


class CommandRoom:
    """Founder Command Room: natural language rule setting, merge/split correction, Pre-Flight Check, Close the Loop."""

    def __init__(self, database: Database, llm: DeepSeekClient, memory: MemoryService, engine: SignalEngine):
        self.db = database
        self.llm = llm
        self.memory = memory
        self.engine = engine

    def get_history(self, limit: int = 30, project_slug: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if project_slug:
                rows = conn.execute(
                    "SELECT * FROM command_history WHERE project_slug = ? ORDER BY id DESC LIMIT ?",
                    (project_slug.strip().lower(), limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM command_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["action_payload"] = json.loads(d.pop("action_payload_json", "{}") or "{}")
            out.append(d)
        return out

    def _log(
        self,
        role: str,
        message: str,
        intent: str = "",
        payload: dict[str, Any] | None = None,
        project_slug: str = "hypit",
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO command_history (project_slug, role, message, intent, action_payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_slug, role, message, intent, json.dumps(payload or {}, ensure_ascii=False), utcnow_iso()),
            )

    def build_project_context(self, project_slug: str) -> str:
        """Assemble compact live project context (sources, repos overview, active topics, recent PRs/Issues, chat history) for agent_01."""
        group = self.db.get_project_group(project_slug) or self.db.get_active_project_group()
        briefing = self.engine.get_daily_briefing(project_slug=project_slug)
        with self.db.connect() as conn:
            sources = conn.execute(
                "SELECT source_type, identifier, display_name, metadata_json, last_synced_at FROM monitored_sources WHERE enabled = 1 AND project_slug = ? ORDER BY id ASC",
                (project_slug,),
            ).fetchall()
            recent_msgs = conn.execute(
                """
                SELECT source_type, channel_name, author_display, title, triage_pool, url, created_at
                FROM raw_messages
                WHERE project_slug = ?
                ORDER BY created_at DESC LIMIT 12
                """,
                (project_slug,),
            ).fetchall()

        lines = [
            f"项目名称: {group.get('name', project_slug)} (slug: {project_slug})",
            f"项目简介: {group.get('description', '')}",
            f"统计: 共扫描 {briefing['scanned_total']} 条 | 噪音拦截 {briefing['noise_blocked']} 条 | FAQ {briefing['support_faq_count']} 条 | 活跃去重议题 {briefing['active_topics_count']} 个",
        ]
        if sources:
            lines.append("已监控数据源:")
            for s in sources:
                meta = json.loads(s["metadata_json"] or "{}")
                extra = ""
                if s["source_type"] == "github_user" and meta.get("total_repos"):
                    top_names = ", ".join(
                        f"{r['name']}({r['stars']}★,{r['open_issues']}open)"
                        for r in (meta.get("top_repos") or [])[:8]
                    )
                    extra = f" [共 {meta['total_repos']} 个仓库, {meta.get('total_stars', 0)}★, Top: {top_names}]"
                elif s["source_type"] == "discord_server" and meta.get("member_count"):
                    extra = f" [{meta['member_count']} 成员 / {meta.get('online_count', '?')} 在线]"
                elif s["source_type"] == "x_handle" and meta.get("followers"):
                    extra = f" [{meta['followers']} followers]"
                lines.append(f"- {s['source_type']}: {s['identifier']} ({s['display_name']}){extra}")
        top_topics = briefing.get("top_topics") or []
        if top_topics:
            lines.append("当前活跃议题 (客观7维, 无黑盒打分):")
            for t in top_topics[:8]:
                dims = t.get("dimensions") or {}
                reach = (dims.get("independent_reach") or {}).get("value", "")
                lines.append(f"- Topic #{t['id']} [{t['module']}] {t['title']} ({reach})")
        if recent_msgs:
            lines.append("最近实时信号/PR/Issue:")
            for m in recent_msgs:
                lines.append(f"- [{m['triage_pool']}] {m['source_type']} | {m['author_display']} | {m['title']} | {m['url']}")
        return "\n".join(lines)

    def _build_agent_prompt_and_history(
        self, slug: str, extra_context: str = ""
    ) -> tuple[dict[str, Any], dict[str, Any], str, str, list[dict[str, str]]]:
        group = self.db.get_project_group(slug) or self.db.get_active_project_group()
        briefing = self.engine.get_daily_briefing(project_slug=slug)
        ctx_text = self.build_project_context(slug)
        if extra_context.strip():
            ctx_text = f"{ctx_text}\n\n[Command Live Data]\n{extra_context.strip()}"
        recent_turns = self.get_history(limit=7, project_slug=slug)[:-1]
        history_msgs = [
            {"role": h["role"], "content": h["message"][:500]}
            for h in recent_turns
            if h.get("role") in ("user", "assistant") and h.get("message")
        ]
        custom_persona = (group.get("persona") or "").strip()
        persona_block = (
            f"Custom Persona & Freedom Directives: {custom_persona} "
            if custom_persona
            else "Act as an autonomous, sharp co-founder and technical collaborator with full freedom to reason, synthesize patterns, brainstorm solutions, draft replies, and proactively recommend next steps. "
        )
        system_prompt = (
            f"You are {group.get('icon') or '🤖'} {group.get('name', slug)} ({group.get('description', '')}), an autonomous Signal-First Beeper Agent running natively inside Beeper Desktop. "
            f"{persona_block}"
            "Be concise, natural, and high-signal (avoid walls of text; use clean bullets when helpful). "
            "Use the live project context, command live data, and conversation history freely to answer questions, analyze repos/PRs/issues, compare tradeoffs, or draft messages. "
            "When citing project signals, stay grounded in objective facts (stars, diff stats, issue counts, independent authors, channels) rather than inventing fake priority scores. "
            "When a slash command would help the user inspect or act, mention it naturally (e.g. `/repos`, `/prs`, `/issues`, `/topic <id>`, `/draft <id> adopt`, `/sync`, `/persona`, `/icon`, `/matrix`, `/help`). "
            "Match the user's language (English or Chinese)."
        )
        return group, briefing, system_prompt, ctx_text, history_msgs

    def _try_deterministic_intent(self, cmd: str, slug: str) -> dict[str, Any] | None:
        """Handle structured local intents (watch user, rules, merge/split, close-loop, preflight)."""
        # 1. Watch user: 把 @xxx 设为重点关注
        watch_match = re.search(r"(?:把|将)?\s*(@?[A-Za-z0-9_\-\.\u4e00-\u9fff]+)\s*(?:设为|加入|标记为)?(?:重点关注|VIP|核心关注)", cmd)
        if watch_match:
            target = watch_match.group(1)
            user = self.memory.set_priority_watch(target, enabled=True)
            reply = f"已将 `{user['display_name']}` 写入 Semantic Memory 设为「主理人重点关注」，后续在任意渠道发言都会标注重点身份。"
            payload = {"type": "priority_watch", "user": user}
            self._log("assistant", reply, "priority_watch", payload, project_slug=slug)
            return {"intent": "priority_watch", "reply": reply, "payload": payload}

        # 2. Explicit rule creation: 以后凡是提 X 的直接拦截 / 归入 FAQ / 忽略
        rule_match = re.search(r"(?:以后|凡是|所有|立规矩).*?(?:提|包含|关于|涉及)([^，。,\n]{2,28}?)(?:的)?(?:直接|全部|一律)?(拦截|忽略|归入噪音|归入FAQ|归入faq|保留)", cmd)
        if rule_match:
            kw_phrase = rule_match.group(1).strip()
            action_word = rule_match.group(2)
            rtype = "triage_faq" if "faq" in action_word.lower() else ("triage_noise" if action_word in ("拦截", "忽略", "归入噪音") else "consolidation")
            kws = [k.strip() for k in re.split(r"[/、,，\s]+", kw_phrase) if len(k.strip()) >= 2]
            res = self.memory.add_or_update_rule(
                rule_key=f"founder_rule_{abs(hash(kw_phrase)) % 100000}",
                rule_type=rtype,
                title=f"主理人口头规矩：{kw_phrase} -> {action_word}",
                rule_text=cmd,
                pattern_keywords=kws or [kw_phrase],
                explicit_command=True,
                created_by="founder_nl",
            )
            rule = res["rule"]
            reply = (
                f"已按显式指令跳过试用门槛，直接晋升至 Procedural Memory v{rule['version']}（支持随时回滚）：\n"
                f"• 规则：{rule['title']}\n• 触发词：{', '.join(rule['pattern_keywords'])}\n• Diff：{rule['diff_summary']}"
            )
            payload = {"type": "rule_created", "rule": rule}
            self._log("assistant", reply, "set_rule", payload, project_slug=slug)
            return {"intent": "set_rule", "reply": reply, "payload": payload}

        # 3. Merge topics: 议题 2 和议题 4 合并
        merge_match = re.search(r"议题\s*#?(\d+)\s*(?:和|与|跟)\s*议题?\s*#?(\d+).*?(?:合|并)", cmd)
        if merge_match:
            id1, id2 = int(merge_match.group(1)), int(merge_match.group(2))
            try:
                res = self.engine.merge_topics(id1, id2)
                reply = f"已将议题 #{id2} 的全部跨渠道原话合并到议题 #{id1}，并已重新按独立用户去重计算 7 项客观维度。"
                payload = {"type": "merge_topics", "result": res}
            except Exception as exc:
                reply = f"合并失败：{exc}"
                payload = {"type": "error", "error": str(exc)}
            self._log("assistant", reply, "merge_topics", payload, project_slug=slug)
            return {"intent": "merge_topics", "reply": reply, "payload": payload}

        # 4. Split topic: 议题 2 拆开
        split_match = re.search(r"议题\s*#?(\d+).*?(?:拆|分开)", cmd)
        if split_match:
            tid = int(split_match.group(1))
            try:
                res = self.engine.split_topic(tid)
                reply = f"已将议题 #{tid} 拆分为议题 #{tid} 与新议题 #{res['new_topic_id']}。"
                payload = {"type": "split_topic", "result": res}
            except Exception as exc:
                reply = f"拆分失败：{exc}"
                payload = {"type": "error", "error": str(exc)}
            self._log("assistant", reply, "split_topic", payload, project_slug=slug)
            return {"intent": "split_topic", "reply": reply, "payload": payload}

        # 5. Close the Loop: PR #514 / 修好了 / 当初谁提过
        if any(k in cmd for k in ("闭环", "修好了", "合并了", "当初", "谁提过", "close the loop", "通知")):
            pr_match = re.search(r"#(\d+)", cmd)
            hits = self._search_affected_users(
                cmd, pr_number=int(pr_match.group(1)) if pr_match else None, project_slug=slug
            )
            if hits:
                lines = [
                    f"- **{h['author_display']}** ({h['source_type']} · {h['channel_name']}): 「{h['title'][:50]}」"
                    for h in hits
                ]
                reply = f"闭环回响命中 {len(hits)} 位曾在跨渠道反馈过该问题的发言人（可用 `/draft <topic_id> adopt` 生成草稿写入 Beeper）：\n" + "\n".join(lines)
            else:
                reply = "当前项目库中未检索到与该 PR/关键词直接匹配的发言人，可先发送 `/sync` 同步最新信号或换个关键词。"
            payload = {"type": "close_loop", "hits": hits}
            self._log("assistant", reply, "close_loop", payload, project_slug=slug)
            return {"intent": "close_loop", "reply": reply, "payload": payload}

        # 6. Pre-Flight Check: 如果我改掉 X / 影响面预演
        if any(k in cmd for k in ("如果我改", "影响面", "预演", "依赖过", "吐槽过", "pre-flight", "preflight")):
            hits = self._search_affected_users(cmd, project_slug=slug)
            if hits:
                channels = sorted({h["source_type"] for h in hits})
                unique_authors = sorted({h["author_display"] for h in hits})
                lines = [
                    f"- [{h['source_type']}] **{h['author_display']}** ({h['channel_name']}): {h['content'][:110]}..."
                    for h in hits[:8]
                ]
                reply = (
                    f"改动前影响面预演（Pre-Flight Check）：在 {', '.join(channels)} 共检索到 {len(unique_authors)} 位独立用户提及/依赖相关能力：\n"
                    + "\n".join(lines)
                )
            else:
                reply = "Pre-Flight Check 暂未在当前项目历史记录中发现对该项的直接吐槽或强依赖（零已知碰撞）。"
            payload = {"type": "preflight_check", "hits": hits}
            self._log("assistant", reply, "preflight_check", payload, project_slug=slug)
            return {"intent": "preflight_check", "reply": reply, "payload": payload}

        return None

    async def stream_handle_command(
        self,
        text: str,
        project_slug: str | None = None,
        *,
        extra_context: str = "",
        step_label: str = "",
        enable_cot: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream step updates, CoT reasoning deltas, and answer chunks for Beeper / SSE clients."""
        cmd = text.strip()
        slug = (project_slug or self.db.get_active_project_group().get("slug") or "hypit").strip().lower()
        self._log("user", cmd, project_slug=slug)

        if not extra_context.strip():
            det = self._try_deterministic_intent(cmd, slug)
            if det is not None:
                yield {"type": "step", "text": f"Executed `{det['intent']}`"}
                yield {"type": "content_delta", "text": det["reply"]}
                yield {
                    "type": "done",
                    "intent": det["intent"],
                    "thought": "",
                    "reply": det["reply"],
                    "payload": det["payload"],
                }
                return

        group, briefing, system_prompt, ctx_text, history_msgs = self._build_agent_prompt_and_history(
            slug, extra_context=extra_context
        )
        yield {"type": "step", "text": step_label or f"Thinking with {self.llm.get_provider_name()}…"}

        thought_parts: list[str] = []
        content_parts: list[str] = []
        async for chunk in self.llm.stream_agent_reply(
            system_prompt=system_prompt,
            user_message=cmd,
            context_text=ctx_text,
            history=history_msgs,
            enable_cot=enable_cot,
        ):
            ctype = chunk.get("type")
            delta = chunk.get("text") or ""
            if not delta:
                continue
            if ctype == "thought_delta":
                thought_parts.append(delta)
                yield {"type": "thought_delta", "text": delta}
            elif ctype == "content_delta":
                content_parts.append(delta)
                yield {"type": "content_delta", "text": delta}

        thought_text = "".join(thought_parts).strip()
        reply_text = "".join(content_parts).strip()
        used_llm = bool(reply_text)

        if not reply_text:
            # Fallback to non-streaming call or concise summary if stream yielded nothing
            llm_reply = await self.llm.chat_agent_reply(
                system_prompt=system_prompt,
                user_message=cmd,
                context_text=ctx_text,
                history=history_msgs,
            )
            if llm_reply:
                used_llm = True
                reply_text = llm_reply
                yield {"type": "content_delta", "text": reply_text}
            else:
                reply_text = (
                    f"`[{group.get('name', slug)}]`: {briefing['scanned_total']} scanned · "
                    f"{briefing['active_topics_count']} active topics · {briefing['noise_blocked']} noise blocked. "
                    "Send `/help` for commands or ask about specific repos/PRs/issues."
                )
                yield {"type": "content_delta", "text": reply_text}

        payload = {
            "type": "general",
            "project_slug": slug,
            "llm_provider": self.llm.get_provider_name() if used_llm else "rules_fallback",
            "has_cot": bool(thought_text),
            "briefing_summary": {"scanned": briefing["scanned_total"], "active_topics": briefing["active_topics_count"]},
        }
        self._log("assistant", reply_text, "general", payload, project_slug=slug)
        yield {
            "type": "done",
            "intent": "general",
            "thought": thought_text,
            "reply": reply_text,
            "payload": payload,
        }

    async def handle_command(
        self, text: str, project_slug: str | None = None, *, extra_context: str = ""
    ) -> dict[str, Any]:
        cmd = text.strip()
        slug = (project_slug or self.db.get_active_project_group().get("slug") or "hypit").strip().lower()
        self._log("user", cmd, project_slug=slug)

        if not extra_context.strip():
            det = self._try_deterministic_intent(cmd, slug)
            if det is not None:
                return det

        # Interactive conversation via agent_01 LLM with recent room turns & live project context
        group, briefing, system_prompt, ctx_text, history_msgs = self._build_agent_prompt_and_history(
            slug, extra_context=extra_context
        )
        llm_reply = await self.llm.chat_agent_reply(
            system_prompt=system_prompt,
            user_message=cmd,
            context_text=ctx_text,
            history=history_msgs,
        )
        reply = llm_reply or (
            f"`[{group.get('name', slug)}]`: {briefing['scanned_total']} scanned · {briefing['active_topics_count']} active topics · {briefing['noise_blocked']} noise blocked. "
            "Send `/help` for commands or ask about specific repos/PRs/issues."
        )
        payload = {
            "type": "general",
            "project_slug": slug,
            "llm_provider": self.llm.get_provider_name() if llm_reply else "rules_fallback",
            "briefing_summary": {"scanned": briefing["scanned_total"], "active_topics": briefing["active_topics_count"]},
        }
        self._log("assistant", reply, "general", payload, project_slug=slug)
        return {"intent": "general", "reply": reply, "payload": payload}

    def _search_affected_users(
        self, query: str, pr_number: int | None = None, project_slug: str | None = None
    ) -> list[dict[str, Any]]:
        stopwords = {"如果", "如果我", "改掉", "这个", "当初", "提过", "的人", "有哪些", "修好了", "合并", "吐槽", "依赖", "过去", "影响", "预演", "discord", "reddit", "github"}
        raw_tokens = re.findall(r"[A-Za-z0-9_\-]{2,}|[\u4e00-\u9fff]{2,4}", query)
        tokens = [t.lower() for t in raw_tokens if t.lower() not in stopwords]
        with self.db.connect() as conn:
            if project_slug:
                rows = conn.execute(
                    """
                    SELECT rm.id, rm.source_type, rm.channel_name, rm.chat_id, rm.url, rm.author_handle,
                           COALESCE(cu.display_name, rm.author_display) AS author_display,
                           rm.title, rm.original_content AS content, rm.topic_id, rm.metadata_json, rm.created_at
                    FROM raw_messages rm
                    LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id
                    WHERE rm.project_slug = ?
                    ORDER BY rm.created_at DESC
                    """,
                    (project_slug.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT rm.id, rm.source_type, rm.channel_name, rm.chat_id, rm.url, rm.author_handle,
                           COALESCE(cu.display_name, rm.author_display) AS author_display,
                           rm.title, rm.original_content AS content, rm.topic_id, rm.metadata_json, rm.created_at
                    FROM raw_messages rm
                    LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id
                    ORDER BY rm.created_at DESC
                    """
                ).fetchall()
        matched_topic_ids: set[int] = set()
        if pr_number is not None:
            for r in rows:
                meta = json.loads(r["metadata_json"] or "{}")
                if meta.get("pr_number") == pr_number and r["topic_id"]:
                    matched_topic_ids.add(int(r["topic_id"]))
        hits: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            hay = f"{d['title']} {d['content']} {d['channel_name']}".lower()
            if matched_topic_ids and d["topic_id"] in matched_topic_ids:
                hits.append(d)
            elif tokens and any(t in hay for t in tokens):
                hits.append(d)
        return hits[:12]
