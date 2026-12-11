from __future__ import annotations

import json
import re
import time
from typing import Any, AsyncIterator
from urllib.parse import urlsplit, urlunsplit

from .db import Database, utcnow_iso
from .engine import SignalEngine
from .llm import DeepSeekClient
from .memory import MemoryService
from .projects import platform_for_source
from .reply_cards import project_reply_profile
from .sanitizer import sanitize_for_llm
from .source_links import format_source_link, signal_source_url

_SOURCE_CITATION = re.compile(r"\[\[source:([1-9][0-9]{0,18})\]\]", re.IGNORECASE)
_PULL_MENTION = re.compile(r"(?:(\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|\bPR\s*#)([1-9][0-9]{0,11})\b", re.IGNORECASE)


def platform_label(platform: str) -> str:
    return "GitHub" if platform == "github" else platform.title()


class CommandRoom:
    """Founder Command Room: natural language rule setting, merge/split correction, Pre-Flight Check, Close the Loop."""

    def __init__(self, database: Database, llm: DeepSeekClient, memory: MemoryService, engine: SignalEngine):
        self.db = database
        self.llm = llm
        self.memory = memory
        self.engine = engine
        self._ctx_cache: dict[str, tuple[float, str, dict[str, int]]] = {}

    def invalidate_context_cache(self, project_slug: str | None = None) -> None:
        if project_slug:
            self._ctx_cache.pop(project_slug.strip().lower(), None)
        else:
            self._ctx_cache.clear()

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
        *,
        user_turn_id: int | None = None,
    ) -> int | None:
        with self.db.connect() as conn:
            cursor = conn.execute(
                """INSERT INTO command_history (project_slug, role, message, intent, action_payload_json, created_at)
                   SELECT ?, ?, ?, ?, ?, ?
                   WHERE ? IS NULL OR EXISTS (
                       SELECT 1 FROM command_history WHERE id = ? AND project_slug = ? AND role = 'user'
                   )""",
                (project_slug, role, message, intent, json.dumps(payload or {}, ensure_ascii=False), utcnow_iso(),
                 user_turn_id, user_turn_id, project_slug),
            )
            return cursor.lastrowid if cursor.rowcount else None

    def build_project_context(self, project_slug: str, *, bypass_cache: bool = False) -> str:
        """Return the project's compact model context."""
        context, _ = self._project_context(project_slug, bypass_cache=bypass_cache)
        return context

    def live_platform_counts(self, project_slug: str) -> dict[str, int]:
        """Count real messages and keep zeroes for enabled platforms without evidence."""
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT source_type, 0 AS messages FROM monitored_sources WHERE project_slug = ? AND enabled = 1
                   UNION ALL
                   SELECT source_type, COUNT(*) FROM raw_messages WHERE project_slug = ? AND is_sandbox = 0
                   GROUP BY source_type""",
                (project_slug, project_slug),
            ).fetchall()
        counts: dict[str, int] = {}
        for source_type, messages in rows:
            platform = platform_for_source(source_type)
            counts[platform] = counts.get(platform, 0) + messages
        return dict(sorted(counts.items()))

    def _project_context(
        self, project_slug: str, *, group: dict[str, Any] | None = None, bypass_cache: bool = False
    ) -> tuple[str, dict[str, int]]:
        slug_key = (project_slug or "").strip().lower()
        if not bypass_cache:
            cached = self._ctx_cache.get(slug_key)
            if cached and (time.monotonic() - cached[0]) < 30.0:
                return cached[1], cached[2]

        if group is None:
            group = self.db.get_project_group(slug_key) or {}
        briefing = self.engine.get_daily_briefing(project_slug=slug_key, include_details=False, include_quotes=False)
        stats = {key: briefing[key] for key in ("scanned_total", "noise_blocked", "support_faq_count", "active_topics_count")}
        platform_counts = self.live_platform_counts(slug_key)
        feedback = self.engine.list_product_feedback(slug_key, report_limit=5, comment_limit=3)
        recent = [*feedback["reports"], *feedback["comments"]]
        with self.db.connect() as conn:
            sources = conn.execute(
                "SELECT source_type, identifier, display_name, metadata_json, last_synced_at FROM monitored_sources WHERE enabled = 1 AND project_slug = ? ORDER BY id ASC",
                (slug_key,),
            ).fetchall()
            excerpts: dict[int, str] = {}
            sandbox = []
            if recent:
                ids = [signal["id"] for signal in recent]
                excerpts = dict(conn.execute(
                    f"SELECT id, sanitized_content FROM raw_messages WHERE project_slug = ? AND id IN ({','.join('?' for _ in ids)})",
                    (slug_key, *ids),
                ).fetchall())
            elif not any(platform_counts.values()):
                sandbox = conn.execute(
                    """SELECT source_type, title FROM raw_messages WHERE project_slug = ? AND is_sandbox = 1
                       AND triage_pool IN ('signal', 'support_faq') ORDER BY created_at DESC, id DESC LIMIT 8""",
                    (slug_key,),
                ).fetchall()
            references = conn.execute(
                "SELECT label, platform, url FROM project_links WHERE project_slug = ? ORDER BY id DESC LIMIT 12",
                (slug_key,),
            ).fetchall()

        lines = [
            f"Project: {group.get('name', slug_key)} ({slug_key}) — {(group.get('description') or '')[:120]}",
            f"Stats: scanned={stats['scanned_total']} | noise={stats['noise_blocked']} | faq={stats['support_faq_count']} | topics={stats['active_topics_count']}",
        ]
        if platform_counts:
            lines.append("Live messages by platform: " + ", ".join(
                f"{platform_label(platform)} {count}" for platform, count in platform_counts.items()
            ))
        if sources:
            lines.append("Sources:")
            for s in sources:
                meta = json.loads(s["metadata_json"] or "{}")
                extra = ""
                if s["source_type"] == "github_user" and meta.get("total_repos"):
                    top_names = ", ".join(
                        f"{r['name']}({r['stars']}★,{r['open_issues']}open)"
                        for r in (meta.get("top_repos") or [])[:6]
                    )
                    extra = f" [{meta['total_repos']} repos, {meta.get('total_stars', 0)}★, top: {top_names}]"
                elif s["source_type"] == "discord_server" and meta.get("member_count"):
                    extra = f" [{meta['member_count']} members/{meta.get('online_count', '?')} online]"
                elif s["source_type"] == "x_handle" and meta.get("followers"):
                    extra = f" [{meta['followers']} followers]"
                lines.append(f"- {s['source_type']}:{s['identifier']}{extra}")
        if references:
            lines.append("Linked references (reference metadata, page contents unavailable):")
            for reference in references:
                url = urlsplit(reference["url"])
                public_location = urlunsplit((url.scheme, url.netloc, url.path, "", ""))
                label = " ".join(reference["label"].split()) or url.hostname or reference["platform"]
                lines.append(sanitize_for_llm(f"- [{reference['platform']}] {label[:100]} — {public_location[:200]}"))
        top_topics = self.engine.list_topics(
            status="active", project_slug=slug_key, limit=6, include_quotes=False, feedback_only=True, evidence_kind="report",
        )
        if top_topics:
            lines.append("Active Topics:")
            topic_sources = self.engine.topic_source_rows(
                slug_key, [topic["id"] for topic in top_topics], limit_per_topic=2, feedback_only=True, evidence_kind="report",
            )
            for t in top_topics[:6]:
                dims = t.get("dimensions") or {}
                reach = (dims.get("independent_reach") or {}).get("value", "")
                sources = " ".join(f"[[source:{row['id']}]]" for row in topic_sources.get(t["id"], []))
                lines.append(f"- #{t['id']} [{t['module']}] {str(t['title'])[:90]} ({reach}) {sources}".rstrip())
        for title, items in (("Recent product issue reports", feedback["reports"]),
                             ("Community comments for context", feedback["comments"])):
            if not items:
                continue
            lines.append(title)
            for signal in items:
                title = signal["title"][:105]
                excerpt = " ".join((excerpts.get(signal["id"]) or "").split())[:150]
                detail = f" — {excerpt}" if excerpt and excerpt != title else ""
                link = f" · `/open signal {signal['id']}`" if signal["can_open"] else ""
                if signal["url"]:
                    link += f" · Citation [[source:{signal['id']}]]"
                lines.append(
                    f"- [{platform_label(signal['platform'])}] {signal['created_at'][:10]} · {title}{detail}{link}"
                )
        if not recent and sandbox:
            lines.append("Sandbox examples (synthetic data):")
            lines.extend(f"- [{m['source_type']}] {(m['title'] or '')[:100]}" for m in sandbox)
        result = "\n".join(lines)
        self._ctx_cache[slug_key] = (time.monotonic(), result, stats)
        return result, stats

    def _build_agent_prompt_and_history(
        self, slug: str, extra_context: str = ""
    ) -> tuple[dict[str, Any], dict[str, int], str, str, list[dict[str, str]]]:
        group = self.db.get_project_group(slug) or {}
        ctx_text, briefing = self._project_context(slug, group=group)
        if extra_context.strip():
            ctx_text = f"{ctx_text}\n\n[Live Data]\n{extra_context.strip()[:2400]}"
        recent_turns = self.get_history(limit=5, project_slug=slug)[:-1]
        history_msgs = [
            {"role": h["role"], "content": h["message"][:280]}
            for h in recent_turns
            if h.get("role") in ("user", "assistant") and h.get("message")
        ]
        custom_persona = (group.get("persona") or "").strip()
        persona_block = (
            f"Persona: {custom_persona} "
            if custom_persona
            else "Help the maintainer understand issues and choose the next step. "
        )
        system_prompt = (
            f"You are the product assistant for {group.get('name', slug)}. Use its connected sources. "
            f"{persona_block}"
            f"Project briefing focus: {project_reply_profile(slug)[0]}. Use it when relevant to the question. "
            "Use project facts such as issue counts, authors, changes, and sources. Use only scores the project provides. "
            "For broad project questions, combine relevant evidence from GitHub and community platforms. "
            "Use Markdown for headings, lists, and code. Call announcements, releases, and reported changes updates. "
            "For project monitoring, focus on bugs, workflow problems, and requests reported by users. "
            "When a release is relevant to an issue, distinguish the release claim from the reported problem. "
            "Use recommendations for concrete actions you propose. Write advice for the product team. "
            "Lead with what to change in the product, then name the user barrier it removes, cite the report, "
            "and say how to verify the change. Prioritize one to three changes. "
            "When evidence supports wider adoption, explain who could use the product after the change and why. "
            "Separate proposed measures from observed results. Do not estimate reach or savings without evidence. "
            "When you mention a specific pull request, announcement, or group message, place its exact "
            "[[source:ID]] citation immediately after the relevant sentence or bullet. Use only citation IDs provided in the evidence. "
            "Report missing information plainly. "
            "Use saved reference links for their titles and locations. Use collected messages as evidence. "
            "Mention commands such as `/updates [platform]`, `/search`, `/links`, `/topic <id>`, and `/open signal <id>` when helpful. "
            "Match the user's language."
        )
        return group, briefing, system_prompt, ctx_text, history_msgs

    def _link_model_citations(self, slug: str, reply: str) -> str:
        ids = list(dict.fromkeys(int(match) for match in _SOURCE_CITATION.findall(reply) if int(match) <= 2**63 - 1))[:50]
        sources = {}
        if ids:
            slots = ",".join("?" for _ in ids)
            with self.db.connect() as conn:
                rows = conn.execute(
                    f"""SELECT id, project_slug, source_type, url, chat_id, external_id
                        FROM raw_messages WHERE project_slug = ? AND is_sandbox = 0 AND id IN ({slots})""",
                    (slug, *ids),
                )
                for row in rows:
                    sources[row["id"]] = format_source_link(row, platform_label(platform_for_source(row["source_type"])))
        resolved = _SOURCE_CITATION.sub(lambda match: sources.get(int(match[1]), ""), reply).strip()
        return self._link_uncited_pulls(slug, resolved)

    def _link_uncited_pulls(self, slug: str, reply: str) -> str:
        mentions = list(dict.fromkeys(_PULL_MENTION.findall(reply)))[:30]
        if not mentions:
            return reply
        numbers = list(dict.fromkeys(number for _, number in mentions))
        slots = ",".join("?" for _ in numbers)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT source_type, external_id, url,
                           SUBSTR(external_id, INSTR(external_id, '#pr-') + 4) AS number
                    FROM raw_messages WHERE project_slug = ? AND source_type = 'github_pr' AND is_sandbox = 0
                      AND INSTR(external_id, '#pr-') > 0 AND number IN ({slots})""",
                (slug, *numbers),
            ).fetchall()

        links: dict[str, str] = {}
        for repo, number in mentions:
            matches = [row for row in rows if row["number"] == number
                       and (not repo or row["external_id"].split("#pr-", 1)[0].casefold() == repo.casefold())]
            if len(matches) == 1 and (url := signal_source_url(matches[0])) and url not in reply:
                name = f"{repo}#{number}" if repo else f"PR #{number}"
                links.setdefault(url, format_source_link(matches[0], name))
        if links:
            reply += "\n\n" + " · ".join(links.values())
        return reply

    @staticmethod
    def _fallback_summary(cmd: str, project_name: str, counts: dict[str, int]) -> str:
        scanned, active, noise = (counts[key] for key in ("scanned_total", "active_topics_count", "noise_blocked"))
        if re.search(r"[\u3400-\u9fff]", cmd):
            return (
                f"**{project_name}**\n已检查 {scanned} 条消息。{active} 个议题待处理。已过滤 {noise} 条无关消息。\n"
                "输入 `/inbox` 看待办，或用 `/search <关键词>` 查找消息。"
            )
        return (
            f"**{project_name}**\nThe bot checked {scanned} messages and filtered out {noise}. {active} topics need a review.\n"
            "Use `/inbox` to see the topics. Use `/search <keyword>` to find a message."
        )

    def _try_deterministic_intent(self, cmd: str, slug: str) -> dict[str, Any] | None:
        """Handle structured local intents (watch user, rules, merge/split, close-loop, preflight)."""
        # 1. Watch user: 把 @xxx 设为重点关注
        watch_match = re.search(r"(?:把|将)?\s*(@?[A-Za-z0-9_\-\.\u4e00-\u9fff]+)\s*(?:设为|加入|标记为)?(?:重点关注|VIP|核心关注)", cmd)
        if watch_match:
            target = watch_match.group(1)
            user = self.memory.set_priority_watch(target, enabled=True, project_slug=slug)
            self.invalidate_context_cache(slug)
            self.llm.clear_cache()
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
                project_slug=slug,
            )
            self.invalidate_context_cache(slug)
            self.llm.clear_cache()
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
                res = self.engine.merge_topics(id1, id2, project_slug=slug)
                self.invalidate_context_cache(slug)
                self.llm.clear_cache()
                reply = f"已将议题 #{id2} 的全部跨渠道原话合并到议题 #{id1}，并已重新按独立用户去重汇总客观事实指标。"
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
                res = self.engine.split_topic(tid, project_slug=slug)
                self.invalidate_context_cache(slug)
                self.llm.clear_cache()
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
                    + (f" · {link}" if (link := format_source_link(h)) else "")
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
                    + (f" · {link}" if (link := format_source_link(h)) else "")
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
        user_turn = self._log("user", cmd, project_slug=slug)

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

        yield {"type": "step", "text": step_label or f"Thinking with {self.llm.get_provider_name()}…"}
        group, briefing, system_prompt, ctx_text, history_msgs = self._build_agent_prompt_and_history(
            slug, extra_context=extra_context
        )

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
                reply_text = self._fallback_summary(cmd, group.get("name", slug), briefing)
                yield {"type": "content_delta", "text": reply_text}

        reply_text = self._link_model_citations(slug, reply_text)
        payload = {
            "type": "general",
            "project_slug": slug,
            "llm_provider": self.llm.get_provider_name() if used_llm else "rules_fallback",
            "has_cot": bool(thought_text),
            "briefing_summary": {"scanned": briefing["scanned_total"], "active_topics": briefing["active_topics_count"]},
        }
        self._log("assistant", reply_text, "general", payload, project_slug=slug, user_turn_id=user_turn)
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
        user_turn = self._log("user", cmd, project_slug=slug)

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
        reply = self._link_model_citations(slug, llm_reply) if llm_reply else self._fallback_summary(cmd, group.get("name", slug), briefing)
        payload = {
            "type": "general",
            "project_slug": slug,
            "llm_provider": self.llm.get_provider_name() if llm_reply else "rules_fallback",
            "briefing_summary": {"scanned": briefing["scanned_total"], "active_topics": briefing["active_topics_count"]},
        }
        self._log("assistant", reply, "general", payload, project_slug=slug, user_turn_id=user_turn)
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
                    SELECT rm.id, rm.project_slug, rm.external_id, rm.is_sandbox, rm.source_type, rm.channel_name, rm.chat_id, rm.url, rm.author_handle,
                           COALESCE(cu.display_name, rm.author_display) AS author_display,
                           rm.title, rm.original_content AS content, rm.topic_id, rm.metadata_json, rm.created_at
                    FROM raw_messages rm
                    LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id AND rm.project_slug = cu.project_slug
                    WHERE rm.project_slug = ?
                    ORDER BY rm.created_at DESC
                    """,
                    (project_slug.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT rm.id, rm.project_slug, rm.external_id, rm.is_sandbox, rm.source_type, rm.channel_name, rm.chat_id, rm.url, rm.author_handle,
                           COALESCE(cu.display_name, rm.author_display) AS author_display,
                           rm.title, rm.original_content AS content, rm.topic_id, rm.metadata_json, rm.created_at
                    FROM raw_messages rm
                    LEFT JOIN canonical_users cu ON rm.canonical_user_id = cu.id AND rm.project_slug = cu.project_slug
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
            if d["topic_id"] in matched_topic_ids or any(t in hay for t in tokens):
                d["url"] = signal_source_url(d)
                hits.append(d)
        return hits[:12]
