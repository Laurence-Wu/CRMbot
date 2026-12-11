from __future__ import annotations

import json
import re
from typing import Any

from .db import Database, utcnow_iso


class MemoryService:
    """Three-layer continual learning memory: Procedural (with Promotion Gate & Rollback), Semantic (One-ID & Temporal Invalidation), Episodic (Borderline cases)."""

    def __init__(self, database: Database):
        self.db = database

    # ---- Procedural Memory ----
    def list_rules(self, include_history: bool = True, *, project_slug: str = "hypit") -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if include_history:
                rows = conn.execute(
                    "SELECT * FROM procedural_rules WHERE project_slug = ? ORDER BY created_at DESC, id DESC",
                    (project_slug,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM procedural_rules WHERE project_slug = ? AND status = 'active' ORDER BY id ASC",
                    (project_slug,),
                ).fetchall()
        return [self._rule_row(r) for r in rows]

    def _rule_row(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["pattern_keywords"] = json.loads(d.pop("pattern_keywords_json", "[]") or "[]")
        return d

    def add_or_update_rule(
        self,
        *,
        rule_key: str,
        rule_type: str,
        title: str,
        rule_text: str,
        pattern_keywords: list[str],
        explicit_command: bool = False,
        created_by: str = "founder",
        project_slug: str = "hypit",
    ) -> dict[str, Any]:
        """Promotion Gate: single implicit correction creates/increments candidate; reaching threshold OR explicit founder command promotes to active versioned rule with Diff."""
        now = utcnow_iso()
        threshold = int(self.db.get_setting("promotion_gate_threshold", "2") or "2")
        clean_key = re.sub(r"[^a-z0-9_]+", "_", rule_key.lower()).strip("_") or f"rule_{abs(hash(title)) % 10000}"

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT * FROM procedural_rules
                WHERE project_slug = ? AND rule_key = ? AND status IN ('active', 'candidate')
                ORDER BY version DESC, id DESC LIMIT 1
                """,
                (project_slug, clean_key),
            ).fetchone()

            if existing and existing["status"] == "candidate" and not explicit_command:
                new_count = int(existing["correction_count"]) + 1
                merged_kw = sorted(set(json.loads(existing["pattern_keywords_json"] or "[]") + pattern_keywords))
                if new_count >= existing["promotion_threshold"]:
                    diff = f"+ Promoted candidate (corrections {new_count}/{existing['promotion_threshold']}): {rule_text}\n+ Keywords: {', '.join(merged_kw)}"
                    conn.execute(
                        """
                        UPDATE procedural_rules
                        SET status = 'active', correction_count = ?, pattern_keywords_json = ?, diff_summary = ?, rule_text = ?
                        WHERE id = ?
                        """,
                        (new_count, json.dumps(merged_kw, ensure_ascii=False), diff, rule_text, existing["id"]),
                    )
                    updated = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (existing["id"],)).fetchone()
                    return {"promoted": True, "rule": self._rule_row(updated)}
                else:
                    conn.execute(
                        """
                        UPDATE procedural_rules
                        SET correction_count = ?, pattern_keywords_json = ?
                        WHERE id = ?
                        """,
                        (new_count, json.dumps(merged_kw, ensure_ascii=False), existing["id"]),
                    )
                    updated = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (existing["id"],)).fetchone()
                    return {"promoted": False, "rule": self._rule_row(updated)}

            prev_id = None
            next_version = 1
            diff_lines = []
            if existing and existing["status"] == "active":
                prev_id = existing["id"]
                next_version = int(existing["version"]) + 1
                old_kw = json.loads(existing["pattern_keywords_json"] or "[]")
                diff_lines.append(f"- v{existing['version']}: {existing['rule_text']}")
                diff_lines.append(f"+ v{next_version}: {rule_text}")
                added_kw = [k for k in pattern_keywords if k not in old_kw]
                if added_kw:
                    diff_lines.append(f"+ Added keywords: {', '.join(added_kw)}")
                if explicit_command:
                    conn.execute("UPDATE procedural_rules SET status = 'superseded' WHERE id = ?", (prev_id,))
            else:
                diff_lines.append(f"+ v1 ({'active' if explicit_command else 'candidate'}): {rule_text}")
                if pattern_keywords:
                    diff_lines.append(f"+ Keywords: {', '.join(pattern_keywords)}")

            status = "active" if explicit_command else "candidate"
            corr_count = threshold if explicit_command else 1
            cur = conn.execute(
                """
                INSERT INTO procedural_rules
                (project_slug, rule_key, version, rule_type, title, rule_text, pattern_keywords_json,
                 status, correction_count, promotion_threshold, diff_summary, previous_version_id, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_slug,
                    clean_key,
                    next_version,
                    rule_type,
                    title,
                    rule_text,
                    json.dumps(pattern_keywords, ensure_ascii=False),
                    status,
                    corr_count,
                    threshold,
                    "\n".join(diff_lines),
                    prev_id,
                    created_by,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (cur.lastrowid,)).fetchone()
            return {"promoted": status == "active", "rule": self._rule_row(row)}

    def promote_rule(self, rule_id: int, *, project_slug: str | None = None) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (rule_id,)).fetchone()
            if not row or (project_slug is not None and row["project_slug"] != project_slug):
                raise ValueError("Rule not found")
            conn.execute(
                "UPDATE procedural_rules SET status = 'active', diff_summary = ? WHERE id = ?",
                (f"{row['diff_summary']}\n+ Manually promoted by founder", rule_id),
            )
            updated = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (rule_id,)).fetchone()
            return self._rule_row(updated)

    def rollback_rule(self, rule_id: int, *, project_slug: str | None = None) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (rule_id,)).fetchone()
            if not row or (project_slug is not None and row["project_slug"] != project_slug):
                raise ValueError("Rule not found")
            conn.execute("UPDATE procedural_rules SET status = 'rolled_back' WHERE id = ?", (rule_id,))
            restored = None
            if row["previous_version_id"]:
                conn.execute(
                    "UPDATE procedural_rules SET status = 'active' WHERE id = ? AND project_slug = ?",
                    (row["previous_version_id"], row["project_slug"]),
                )
                prev = conn.execute(
                    "SELECT * FROM procedural_rules WHERE id = ? AND project_slug = ?",
                    (row["previous_version_id"], row["project_slug"]),
                ).fetchone()
                if prev:
                    restored = self._rule_row(prev)
            rolled = conn.execute("SELECT * FROM procedural_rules WHERE id = ?", (rule_id,)).fetchone()
            return {"rolled_back": self._rule_row(rolled), "restored": restored}

    # ---- Semantic Memory (One-ID & Temporal Invalidation) ----
    def resolve_or_create_user(
        self,
        channel: str,
        handle: str,
        display_name: str,
        role_badges: list[str] | None = None,
        *,
        project_slug: str = "hypit",
    ) -> int:
        norm_handle = handle.strip().lower()
        norm_channel = channel.strip().lower()
        now = utcnow_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            users = conn.execute("SELECT * FROM canonical_users WHERE project_slug = ? AND invalidated_at IS NULL", (project_slug,)).fetchall()
            for u in users:
                aliases = json.loads(u["aliases_json"] or "[]")
                for a in aliases:
                    if a.get("handle", "").strip().lower() == norm_handle:
                        if role_badges:
                            existing_badges = json.loads(u["role_badges_json"] or "[]")
                            merged = sorted(set(existing_badges + role_badges))
                            conn.execute(
                                "UPDATE canonical_users SET role_badges_json = ? WHERE id = ?",
                                (json.dumps(merged, ensure_ascii=False), u["id"]),
                            )
                        return int(u["id"])
            cur = conn.execute(
                """
                INSERT INTO canonical_users (project_slug, display_name, aliases_json, role_badges_json, valid_from)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project_slug,
                    display_name or handle,
                    json.dumps([{"channel": norm_channel, "handle": handle}], ensure_ascii=False),
                    json.dumps(role_badges or [], ensure_ascii=False),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def merge_canonical_users(
        self, primary_user_id: int, secondary_user_id: int, *, project_slug: str | None = None
    ) -> dict[str, Any]:
        """Manual One-ID cross-platform account binding with temporal invalidation on the merged record."""
        if primary_user_id == secondary_user_id:
            raise ValueError("不能将同一用户与自己合并")
        now = utcnow_iso()
        with self.db.connect() as conn:
            p = conn.execute("SELECT * FROM canonical_users WHERE id = ?", (primary_user_id,)).fetchone()
            s = conn.execute("SELECT * FROM canonical_users WHERE id = ?", (secondary_user_id,)).fetchone()
            if not p or not s:
                raise ValueError("未找到对应用户档案")
            if p["project_slug"] != s["project_slug"] or (project_slug is not None and p["project_slug"] != project_slug):
                raise ValueError("只能合并同一项目的用户档案")
            p_aliases = json.loads(p["aliases_json"] or "[]")
            s_aliases = json.loads(s["aliases_json"] or "[]")
            seen = {(a.get("channel"), a.get("handle")) for a in p_aliases}
            for a in s_aliases:
                if (a.get("channel"), a.get("handle")) not in seen:
                    p_aliases.append(a)
            p_badges = sorted(set(json.loads(p["role_badges_json"] or "[]") + json.loads(s["role_badges_json"] or "[]")))
            conn.execute(
                """
                UPDATE canonical_users
                SET aliases_json = ?, role_badges_json = ?,
                    adopted_count = adopted_count + ?,
                    noise_count = noise_count + ?,
                    signal_count = signal_count + ?,
                    is_priority_watch = MAX(is_priority_watch, ?)
                WHERE id = ?
                """,
                (
                    json.dumps(p_aliases, ensure_ascii=False),
                    json.dumps(p_badges, ensure_ascii=False),
                    s["adopted_count"],
                    s["noise_count"],
                    s["signal_count"],
                    s["is_priority_watch"],
                    primary_user_id,
                ),
            )
            conn.execute(
                "UPDATE canonical_users SET invalidated_at = ?, superseded_by = ? WHERE id = ?",
                (now, primary_user_id, secondary_user_id),
            )
            conn.execute(
                "UPDATE raw_messages SET canonical_user_id = ? WHERE canonical_user_id = ? AND project_slug = ?",
                (primary_user_id, secondary_user_id, p["project_slug"]),
            )
            updated = conn.execute("SELECT * FROM canonical_users WHERE id = ?", (primary_user_id,)).fetchone()
            return self._user_row(updated)

    def set_priority_watch(self, handle_or_name: str, enabled: bool = True, *, project_slug: str = "hypit") -> dict[str, Any]:
        target = handle_or_name.lstrip("@").strip().lower()
        now = utcnow_iso()
        with self.db.connect() as conn:
            users = conn.execute("SELECT * FROM canonical_users WHERE project_slug = ? AND invalidated_at IS NULL", (project_slug,)).fetchall()
            for u in users:
                aliases = json.loads(u["aliases_json"] or "[]")
                hay = [u["display_name"].lower()] + [a.get("handle", "").lstrip("@").lower() for a in aliases]
                if any(target in h or h in target for h in hay if h):
                    conn.execute(
                        "UPDATE canonical_users SET is_priority_watch = ? WHERE id = ?",
                        (1 if enabled else 0, u["id"]),
                    )
                    refreshed = conn.execute("SELECT * FROM canonical_users WHERE id = ?", (u["id"],)).fetchone()
                    return self._user_row(refreshed)
            cur = conn.execute(
                """
                INSERT INTO canonical_users (project_slug, display_name, aliases_json, role_badges_json, is_priority_watch, valid_from)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    project_slug,
                    handle_or_name.strip(),
                    json.dumps([{"channel": "manual", "handle": handle_or_name.strip()}], ensure_ascii=False),
                    json.dumps(["主理人重点关注"], ensure_ascii=False),
                    1 if enabled else 0,
                    now,
                ),
            )
            created = conn.execute("SELECT * FROM canonical_users WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._user_row(created)

    def list_users(self, *, project_slug: str = "hypit") -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM canonical_users WHERE project_slug = ? AND invalidated_at IS NULL ORDER BY is_priority_watch DESC, signal_count DESC, id ASC",
                (project_slug,),
            ).fetchall()
        return [self._user_row(r) for r in rows]

    def _user_row(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["aliases"] = json.loads(d.pop("aliases_json", "[]") or "[]")
        d["role_badges"] = json.loads(d.pop("role_badges_json", "[]") or "[]")
        d["is_priority_watch"] = bool(d["is_priority_watch"])
        return d

    def upsert_semantic_fact(
        self, fact_key: str, category: str, content: str, source: str = "founder", *, project_slug: str = "hypit"
    ) -> dict[str, Any]:
        """Temporal invalidation: invalidate previous active fact for same fact_key and insert new version."""
        now = utcnow_iso()
        with self.db.connect() as conn:
            prev = conn.execute(
                "SELECT * FROM semantic_facts WHERE project_slug = ? AND fact_key = ? AND invalidated_at IS NULL ORDER BY id DESC LIMIT 1",
                (project_slug, fact_key),
            ).fetchone()
            cur = conn.execute(
                "INSERT INTO semantic_facts (project_slug, fact_key, category, content, valid_from, source) VALUES (?, ?, ?, ?, ?, ?)",
                (project_slug, fact_key, category, content, now, source),
            )
            new_id = cur.lastrowid
            if prev:
                conn.execute(
                    "UPDATE semantic_facts SET invalidated_at = ?, superseded_by = ? WHERE id = ?",
                    (now, new_id, prev["id"]),
                )
            row = conn.execute("SELECT * FROM semantic_facts WHERE id = ?", (new_id,)).fetchone()
            return dict(row)

    def list_semantic_facts(self, include_invalidated: bool = True, *, project_slug: str = "hypit") -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if include_invalidated:
                rows = conn.execute("SELECT * FROM semantic_facts WHERE project_slug = ? ORDER BY invalidated_at IS NOT NULL, id DESC", (project_slug,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM semantic_facts WHERE project_slug = ? AND invalidated_at IS NULL ORDER BY id DESC", (project_slug,)).fetchall()
        return [dict(r) for r in rows]

    # ---- Episodic Memory (Borderline Spot Check & Precedents) ----
    def record_episodic_case(
        self,
        *,
        raw_message_id: int | None,
        sample_text: str,
        channel: str,
        original_pool: str,
        founder_verdict: str,
        rationale: str = "",
        tags: list[str] | None = None,
        project_slug: str = "hypit",
    ) -> dict[str, Any]:
        now = utcnow_iso()
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO episodic_cases
                (project_slug, raw_message_id, sample_text, channel, original_pool, founder_verdict, rationale, tags_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_slug,
                    raw_message_id,
                    sample_text[:800],
                    channel,
                    original_pool,
                    founder_verdict,
                    rationale,
                    json.dumps(tags or [], ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM episodic_cases WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._case_row(row)

    def list_episodic_cases(self, limit: int = 30, *, project_slug: str = "hypit") -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM episodic_cases WHERE project_slug = ? ORDER BY id DESC LIMIT ?", (project_slug, limit)).fetchall()
        return [self._case_row(r) for r in rows]

    def find_similar_cases(self, text: str, limit: int = 3, *, project_slug: str = "hypit") -> list[dict[str, Any]]:
        tokens = set(re.findall(r"[a-z0-9_\u4e00-\u9fff]{2,}", text.lower()))
        if not tokens:
            return []
        cases = self.list_episodic_cases(limit=50, project_slug=project_slug)
        scored: list[tuple[int, dict[str, Any]]] = []
        for c in cases:
            ctoks = set(re.findall(r"[a-z0-9_\u4e00-\u9fff]{2,}", c["sample_text"].lower()))
            overlap = len(tokens & ctoks)
            if overlap > 0:
                scored.append((overlap, c))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [c for _, c in scored[:limit]]

    def _case_row(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
        return d
