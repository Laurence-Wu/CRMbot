from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator

from .config import DB_PATH, DEFAULT_SETTINGS


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Database:
    def __init__(self, db_path: Path | str = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_defaults()

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS monitored_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    source_type TEXT NOT NULL,          -- github_repo | github_user | x_handle | discord_server | reddit_subreddit | reddit_keyword | beeper_discord | beeper_x
                    identifier TEXT NOT NULL,           -- e.g. hypit-ai/hypit, Vincentwei1021, hypitai, 1534424077157138452, auto, !chatID
                    display_name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    url TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    metadata_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    last_synced_at TEXT,
                    last_read_ok INTEGER,
                    UNIQUE(project_slug, source_type, identifier)
                );

                CREATE TABLE IF NOT EXISTS canonical_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    display_name TEXT NOT NULL,
                    aliases_json TEXT DEFAULT '[]',     -- list of {"channel": "...", "handle": "..."}
                    role_badges_json TEXT DEFAULT '[]', -- e.g. ["PR Contributor", "Commercial User", "Published Video"]
                    is_priority_watch INTEGER DEFAULT 0,
                    adopted_count INTEGER DEFAULT 0,
                    noise_count INTEGER DEFAULT 0,
                    signal_count INTEGER DEFAULT 0,
                    notes TEXT DEFAULT '',
                    valid_from TEXT NOT NULL,
                    invalidated_at TEXT,
                    superseded_by INTEGER
                );

                CREATE TABLE IF NOT EXISTS topics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    module TEXT DEFAULT 'core',
                    status TEXT DEFAULT 'active',       -- active | adopted | snoozed | declined | resurfaced
                    snooze_reason TEXT DEFAULT '',
                    snooze_until TEXT,
                    snooze_baseline_users INTEGER DEFAULT 0,
                    snooze_baseline_channels INTEGER DEFAULT 0,
                    resurface_note TEXT DEFAULT '',
                    dimensions_json TEXT DEFAULT '{}',  -- 7 objective dimensions (NO score!)
                    linked_pr_numbers_json TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS raw_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    source_type TEXT NOT NULL,          -- discord | x | github_pr | github_issue | reddit
                    external_id TEXT NOT NULL,
                    channel_name TEXT NOT NULL,
                    chat_id TEXT DEFAULT '',
                    url TEXT DEFAULT '',
                    author_handle TEXT NOT NULL,
                    author_display TEXT NOT NULL,
                    canonical_user_id INTEGER,
                    title TEXT DEFAULT '',
                    original_content TEXT NOT NULL,
                    sanitized_content TEXT NOT NULL,
                    triage_pool TEXT DEFAULT 'signal',  -- noise | support_faq | signal
                    triage_reason TEXT DEFAULT '',
                    triage_method TEXT DEFAULT 'rules', -- deepseek | rules
                    is_borderline INTEGER DEFAULT 0,
                    spot_check_verdict TEXT DEFAULT '', -- '' | keep_signal | good_drop | move_faq
                    topic_id INTEGER,
                    metadata_json TEXT DEFAULT '{}',
                    is_sandbox INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    ingested_at TEXT NOT NULL,
                    UNIQUE(project_slug, source_type, external_id),
                    FOREIGN KEY(canonical_user_id) REFERENCES canonical_users(id),
                    FOREIGN KEY(topic_id) REFERENCES topics(id)
                );

                CREATE TABLE IF NOT EXISTS procedural_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    rule_key TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    rule_type TEXT NOT NULL,            -- non_goal | triage_noise | triage_faq | consolidation | drafting | watch
                    title TEXT NOT NULL,
                    rule_text TEXT NOT NULL,
                    pattern_keywords_json TEXT DEFAULT '[]',
                    status TEXT DEFAULT 'active',       -- candidate | active | rolled_back | superseded
                    correction_count INTEGER DEFAULT 0,
                    promotion_threshold INTEGER DEFAULT 2,
                    diff_summary TEXT DEFAULT '',
                    previous_version_id INTEGER,
                    created_by TEXT DEFAULT 'system',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS semantic_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    fact_key TEXT NOT NULL,
                    category TEXT NOT NULL,             -- version_focus | non_goal | module_owner | user_note
                    content TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    invalidated_at TEXT,
                    superseded_by INTEGER,
                    source TEXT DEFAULT 'system'
                );

                CREATE TABLE IF NOT EXISTS episodic_cases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    raw_message_id INTEGER,
                    sample_text TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    original_pool TEXT NOT NULL,
                    founder_verdict TEXT NOT NULL,      -- keep_signal | good_drop | move_faq
                    rationale TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    topic_id INTEGER,
                    raw_message_id INTEGER,
                    channel TEXT NOT NULL,              -- github | discord | x | reddit
                    action_type TEXT NOT NULL,          -- adopt | snooze | decline | clarify
                    beeper_chat_id TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    pushed_to_beeper INTEGER DEFAULT 0,
                    beeper_push_status TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS command_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL DEFAULT 'hypit',
                    role TEXT NOT NULL,                 -- user | assistant
                    message TEXT NOT NULL,
                    intent TEXT DEFAULT '',
                    action_payload_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS beeper_feed_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    feed_type TEXT NOT NULL,            -- github_feed | demo_briefing
                    item_key TEXT NOT NULL,             -- e.g. github_pr:hypit-ai/hypit#514
                    beeper_message_id TEXT DEFAULT '',
                    delivered_at TEXT NOT NULL,
                    UNIQUE(chat_id, feed_type, item_key)
                );

                CREATE TABLE IF NOT EXISTS project_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL UNIQUE,          -- e.g. hypit
                    name TEXT NOT NULL,                 -- e.g. hypit
                    description TEXT DEFAULT '',
                    query_keywords TEXT DEFAULT '',     -- comma-separated discovery keywords
                    beeper_tag TEXT DEFAULT '',         -- Matrix tag e.g. u.hypit
                    icon TEXT DEFAULT '',             -- Group icon
                    persona TEXT DEFAULT '',            -- Custom agent persona / freedom instructions
                    matrix_homeserver TEXT DEFAULT '',  -- Per-bot Matrix homeserver (e.g. https://matrix.org)
                    matrix_user_id TEXT DEFAULT '',     -- Per-bot Matrix user ID (e.g. @hypit-bot:matrix.org)
                    matrix_access_token TEXT DEFAULT '',-- Per-bot Matrix access token (separate left-side identity)
                    demo_chat_id TEXT DEFAULT '',
                    github_feed_chat_id TEXT DEFAULT '',
                    is_active INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS project_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL REFERENCES project_groups(slug) ON DELETE CASCADE,
                    url TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'web',
                    source_id INTEGER REFERENCES monitored_sources(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(project_slug, url)
                );

                CREATE TABLE IF NOT EXISTS beeper_reply_cards (
                    token TEXT PRIMARY KEY,
                    project_slug TEXT NOT NULL REFERENCES project_groups(slug) ON DELETE CASCADE,
                    chat_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    transport TEXT NOT NULL,
                    body_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    refresh_view TEXT,
                    initial_view TEXT,
                    UNIQUE(chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS project_channel_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_slug TEXT NOT NULL REFERENCES project_groups(slug) ON DELETE CASCADE,
                    platform TEXT NOT NULL,
                    channel_key TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    token_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(project_slug, platform, channel_key)
                );
                """
            )
            self._ensure_column(conn, "monitored_sources", "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._ensure_column(conn, "monitored_sources", "last_read_ok", "INTEGER")
            self._ensure_column(conn, "topics", "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._ensure_column(conn, "raw_messages", "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._ensure_column(conn, "drafts", "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._ensure_column(conn, "command_history", "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._ensure_column(conn, "project_groups", "icon", "TEXT DEFAULT ''")
            self._ensure_column(conn, "project_groups", "persona", "TEXT DEFAULT ''")
            self._ensure_column(conn, "project_groups", "matrix_homeserver", "TEXT DEFAULT ''")
            self._ensure_column(conn, "project_groups", "matrix_user_id", "TEXT DEFAULT ''")
            self._ensure_column(conn, "project_groups", "matrix_access_token", "TEXT DEFAULT ''")
            self._ensure_column(conn, "beeper_reply_cards", "refresh_view", "TEXT")
            self._ensure_column(conn, "beeper_reply_cards", "initial_view", "TEXT")
            for table in ("canonical_users", "procedural_rules", "semantic_facts", "episodic_cases"):
                self._ensure_column(conn, table, "project_slug", "TEXT NOT NULL DEFAULT 'hypit'")
            self._migrate_project_source_keys(conn)
            self._migrate_project_memory(conn)
            conn.execute("UPDATE project_groups SET icon = '' WHERE TRIM(icon) = '🤖'")
            conn.execute(
                """CREATE INDEX IF NOT EXISTS raw_signals_by_project_topic
                   ON raw_messages(project_slug, topic_id, created_at DESC) WHERE triage_pool = 'signal'"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS live_signals_by_project_time
                   ON raw_messages(project_slug, created_at DESC, id DESC)
                   WHERE triage_pool = 'signal' AND is_sandbox = 0"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS topics_by_project_status_activity
                   ON topics(project_slug, status, last_activity_at DESC)"""
            )

    @staticmethod
    def _migrate_project_source_keys(conn: sqlite3.Connection) -> None:
        """Replace legacy global uniqueness while keeping row IDs and dependent records."""
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, key in (("monitored_sources", "identifier"), ("raw_messages", "external_id")):
                ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
                scoped, changed = re.subn(
                    rf"\bUNIQUE\s*\(\s*source_type\s*,\s*{key}\s*\)",
                    f"UNIQUE(project_slug, source_type, {key})",
                    ddl,
                    count=1,
                    flags=re.IGNORECASE,
                )
                if not changed:
                    continue
                temporary = f"{table}__project_scope"
                sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
                dependents = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL",
                    (table,),
                ).fetchall()
                columns = ", ".join('"' + r["name"].replace('"', '""') + '"' for r in conn.execute(f'PRAGMA table_info("{table}")'))
                conn.execute(f'CREATE TABLE "{temporary}" ' + scoped[scoped.index("("):])
                conn.execute(f'INSERT INTO "{temporary}" ({columns}) SELECT {columns} FROM "{table}"')
                conn.execute(f'DROP TABLE "{table}"')
                conn.execute(f'ALTER TABLE "{temporary}" RENAME TO "{table}"')
                for statement in dependents:
                    conn.execute(statement["sql"])
                if sequence:
                    conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?", (sequence["seq"], table))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    @staticmethod
    def _migrate_project_memory(conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE episodic_cases AS c SET project_slug = r.project_slug
               FROM raw_messages AS r WHERE c.raw_message_id = r.id AND c.project_slug != r.project_slug"""
        )
        shared = conn.execute(
            """SELECT DISTINCT u.id, r.project_slug AS destination
               FROM raw_messages r JOIN canonical_users u ON u.id = r.canonical_user_id
               WHERE r.project_slug != u.project_slug"""
        ).fetchall()
        stats_ids: set[int] = set()
        for row in shared:
            user_id, destination = row["id"], row["destination"]
            clone_id = conn.execute(
                """INSERT INTO canonical_users
                       (project_slug, display_name, aliases_json, valid_from, invalidated_at)
                   SELECT ?, display_name, aliases_json, valid_from, invalidated_at
                   FROM canonical_users WHERE id = ?""",
                (destination, user_id),
            ).lastrowid
            conn.execute(
                "UPDATE raw_messages SET canonical_user_id = ? WHERE canonical_user_id = ? AND project_slug = ?",
                (clone_id, user_id, destination),
            )
            stats_ids.update((user_id, clone_id))
        for user_id in stats_ids:
            counts = conn.execute(
                """SELECT COUNT(CASE WHEN r.triage_pool = 'signal' THEN 1 END),
                          COUNT(CASE WHEN r.triage_pool = 'noise' THEN 1 END),
                          COUNT(CASE WHEN t.status = 'adopted' THEN 1 END)
                   FROM raw_messages r LEFT JOIN topics t ON r.topic_id = t.id AND r.project_slug = t.project_slug
                   WHERE r.canonical_user_id = ?""",
                (user_id,),
            ).fetchone()
            conn.execute(
                "UPDATE canonical_users SET signal_count = ?, noise_count = ?, adopted_count = ? WHERE id = ?",
                (*counts, user_id),
            )

    def _seed_defaults(self) -> None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            initialized = conn.execute("SELECT 1 FROM project_groups LIMIT 1").fetchone() is not None
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, str(v), now),
                )

            existing_demo = conn.execute("SELECT value FROM settings WHERE key = 'beeper_demo_chat_id'").fetchone()
            existing_gh = conn.execute("SELECT value FROM settings WHERE key = 'beeper_github_feed_chat_id'").fetchone()
            default_groups = [
                (
                    "hypit",
                    "hypit",
                    "Video-as-Code / SVML 代码化短视频编排与爆款克隆项目",
                    "hypit,hypit-ai,SVML,Video as Code,Claude Code video",
                    "u.hypit",
                    "⚡",
                    "",
                    existing_demo["value"] if existing_demo else "",
                    existing_gh["value"] if existing_gh else "",
                    1,
                ),
                (
                    "agent-reach",
                    "Agent Reach",
                    "Agent Reach 全平台搜索与数据抓取基础设施 (Panniantong/Agent-Reach + Official Discord)",
                    "agent-reach,Agent Reach,Panniantong,agent reach",
                    "u.agent-reach",
                    "🧭",
                    "",
                    "",
                    "",
                    0,
                ),
                (
                    "vincentwei1021",
                    "vincentwei1021",
                    "Vincentwei1021 GitHub 全仓库实时监控（video-shotcraft / mg-styles-15 / anything2explainer / video-talkcraft 等全部公开仓库）",
                    "Vincentwei1021,video-shotcraft,mg-styles-15,anything2explainer,video-talkcraft,kronos-guide-cn",
                    "u.vincentwei1021",
                    "🐙",
                    "",
                    "",
                    "",
                    0,
                ),
            ]
            seeded_slugs = {row["slug"] for row in conn.execute("SELECT slug FROM project_groups")}
            missing_groups = [group for group in default_groups if group[0] not in seeded_slugs]
            if missing_groups:
                conn.executemany(
                    """
                    INSERT INTO project_groups
                    (slug, name, description, query_keywords, beeper_tag, icon, persona, demo_chat_id, github_feed_chat_id, is_active, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [(*group, now) for group in missing_groups],
                )

            default_sources = [
                (
                    "hypit",
                    "github_repo",
                    "hypit-ai/hypit",
                    "hypit-ai/hypit",
                    "Video-as-Code / SVML viral video cloning & AI agent workflow engine",
                    "https://github.com/hypit-ai/hypit",
                    json.dumps({"stars": 32637, "default": True}),
                ),
                (
                    "hypit",
                    "x_handle",
                    "hypitai",
                    "@hypitai (X Official)",
                    "Hypit AI 官方 X 账号动态与社区转评信号（公开时间线）",
                    "https://x.com/hypitai",
                    json.dumps({"default": True, "user_id": "2043655709825400832"}),
                ),
                (
                    "hypit",
                    "discord_server",
                    "1534424077157138452",
                    "Hypit Official Discord",
                    "Hypit 官方 Discord 社区服务器（支持 Bot API 直连与 Beeper 频道联动）",
                    "https://discord.gg/85hnyQnxpn",
                    json.dumps(
                        {
                            "default": True,
                            "invite_code": "85hnyQnxpn",
                            "guild_name": "Hypit",
                            "backup_invites": ["DaSMDHM2bS", "BEJBfSbEpq"],
                        }
                    ),
                ),
                (
                    "hypit",
                    "beeper_x",
                    "auto",
                    "Beeper X DMs (自动监听)",
                    "自动扫描 Beeper 已连接的 X 私信会话（严格忽略 WeChat）",
                    "",
                    json.dumps({"default": True, "mode": "auto"}),
                ),
                (
                    "hypit",
                    "beeper_discord",
                    "auto",
                    "Beeper Discord (hypit 关键词自动监听)",
                    "自动扫描 Beeper 中匹配当前项目组关键词的 Discord 会话（严格忽略 WeChat）",
                    "",
                    json.dumps({"default": True, "mode": "auto"}),
                ),
                (
                    "agent-reach",
                    "github_repo",
                    "Panniantong/Agent-Reach",
                    "Panniantong/Agent-Reach",
                    "Agent Reach 官方 GitHub 仓库（Open PR / Issue 客观初筛监控）",
                    "https://github.com/Panniantong/Agent-Reach",
                    json.dumps({"default": True, "stars": 118367}),
                ),
                (
                    "agent-reach",
                    "discord_server",
                    "1560870127292121099",
                    "Agent Reach Official Discord",
                    "Agent Reach 官方 Discord 社区服务器（discord.gg/FN6hpGrYKg）",
                    "https://discord.gg/FN6hpGrYKg",
                    json.dumps(
                        {
                            "default": True,
                            "invite_code": "FN6hpGrYKg",
                            "guild_name": "Agent Reach",
                        }
                    ),
                ),
                (
                    "vincentwei1021",
                    "github_user",
                    "Vincentwei1021",
                    "Vincentwei1021 (All Repos Monitor)",
                    "全仓库监控 GitHub 用户 Vincentwei1021 名下全部公开仓库的 Open Issue & PR",
                    "https://github.com/Vincentwei1021",
                    json.dumps({"default": True, "username": "Vincentwei1021", "mode": "all_repos"}),
                ),
            ]
            if not initialized:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO monitored_sources
                    (project_slug, source_type, identifier, display_name, description, url, enabled, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    [(*source, now) for source in default_sources],
                )

            existing_rules = conn.execute("SELECT COUNT(*) FROM procedural_rules").fetchone()[0]
            if existing_rules == 0:
                initial_rules = [
                    (
                        "non_goal_drag_timeline_gui",
                        1,
                        "non_goal",
                        "NON-GOAL: 拖拽时间轴 GUI 编辑器",
                        "hypit 是 Video-as-Code / SVML 驱动的代码化视频引擎，不做 CapCut/Premiere 式拖拽时间轴 GUI。单纯要求加拖拽时间轴的讨论直接归入纯噪音（标注命中 NON_GOALS）。",
                        ["拖拽时间轴", "drag and drop timeline", "drag-and-drop timeline", "capcut gui", "premiere timeline", "可视化剪辑面板", "timeline gui"],
                        "active",
                        2,
                        2,
                        "+ Initial Constitution v1: block drag-and-drop timeline GUI requests as NON_GOALS",
                    ),
                    (
                        "noise_ai_slop_pr",
                        1,
                        "triage_noise",
                        "拦截批量 AI 模板水 PR / 仅改标点拼写",
                        "仅修改 README 标点/空行、无复现说明、或包含明显模板化 AI 生成套话且无测试的 PR 归入纯噪音或标记疑似 AI 水 PR。",
                        ["typo in readme", "fix grammar", "update readme badge", "as an ai language model", "here is a comprehensive"],
                        "active",
                        2,
                        2,
                        "+ Initial Constitution v1: filter boilerplate AI slop PRs and trivial typo-only noise",
                    ),
                    (
                        "faq_install_whisperx_chromium",
                        1,
                        "triage_faq",
                        "FAQ 分流: WhisperX / Chromium / FFmpeg 安装与环境配置",
                        "WhisperX 模型下载超时、Playwright/Chromium 缺失、FFmpeg PATH 未配置、Node 版本报错等基础安装问题剥离出产品议题池，归入「使用支持 / FAQ」做频次统计。",
                        ["whisperx", "chromium", "playwright install", "ffmpeg not found", "enoent", "pip install", "npm install", "cuda out of memory", "怎么安装", "装不上", "环境配置"],
                        "active",
                        2,
                        2,
                        "+ Initial Constitution v1: route installation/environment questions to FAQ frequency pool",
                    ),
                    (
                        "noise_chitchat_emoji",
                        1,
                        "triage_noise",
                        "拦截无上下文水聊与纯情绪灌水",
                        "纯打招呼、gm/gn、表情刷屏、无具体复现或诉求的情绪发泄（如 'this is cool', 'wen token', '牛逼', '蹲一个'）归入纯噪音。",
                        ["gm everyone", "lfg", "to the moon", "牛逼", "蹲一个", "太强了", "first!", "bump", "+++"],
                        "active",
                        2,
                        2,
                        "+ Initial Constitution v1: filter greetings, hype chitchat, and contextless one-liners",
                    ),
                ]
                for r in initial_rules:
                    conn.execute(
                        """
                        INSERT INTO procedural_rules
                        (rule_key, version, rule_type, title, rule_text, pattern_keywords_json,
                         status, correction_count, promotion_threshold, diff_summary, created_by, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'system', ?)
                        """,
                        (r[0], r[1], r[2], r[3], r[4], json.dumps(r[5], ensure_ascii=False), r[6], r[7], r[8], r[9], now),
                    )

            existing_facts = conn.execute("SELECT COUNT(*) FROM semantic_facts").fetchone()[0]
            if existing_facts == 0:
                facts = [
                    ("version_focus", "version_focus", "当前版本焦点 (v0.9): SVML 语法错误定位、Windows Worker 稳定性、字幕断词/多段排版、BYOK 模型扩展"),
                    ("non_goal_gui", "non_goal", "核心定位红线 (NON_GOALS): 坚持 Video-as-Code，不做传统拖拽时间轴 GUI；不做通用云托管剪辑 SaaS"),
                    ("module_taxonomy", "module_owner", "核心模块划分: svml-parser, runtime-worker, caption-audio, studio-preview, byok-providers, docs-skills"),
                ]
                for fk, cat, content in facts:
                    conn.execute(
                        """
                        INSERT INTO semantic_facts (fact_key, category, content, valid_from, source)
                        VALUES (?, ?, ?, ?, 'system')
                        """,
                        (fk, cat, content, now),
                    )

    def get_all_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            result = {k: str(v) for k, v in DEFAULT_SETTINGS.items()}
            for row in rows:
                result[row["key"]] = row["value"]
            return result

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row:
                return row["value"]
            return str(DEFAULT_SETTINGS.get(key, default))

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            self._write_settings(conn, {key: value})

    @staticmethod
    def write_monitored_source(
        conn: sqlite3.Connection,
        project_slug: str,
        source_type: str,
        identifier: str,
        display_name: str,
        *,
        description: str = "",
        url: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        slug = project_slug.strip().lower()
        if not conn.execute("SELECT 1 FROM project_groups WHERE slug = ?", (slug,)).fetchone():
            raise ValueError(f"未找到项目组: {slug}")
        if source_type in {"github_repo", "github_user", "x_handle", "reddit_subreddit"}:
            existing = conn.execute(
                """SELECT identifier FROM monitored_sources
                   WHERE project_slug = ? AND source_type = ? AND identifier = ? COLLATE NOCASE
                   ORDER BY id LIMIT 1""",
                (slug, source_type, identifier),
            ).fetchone()
            identifier = existing["identifier"] if existing else identifier.lower()
        row = conn.execute(
            """
            INSERT INTO monitored_sources
                (project_slug, source_type, identifier, display_name, description, url, enabled, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(project_slug, source_type, identifier) DO UPDATE SET
                enabled = 1,
                display_name = excluded.display_name,
                description = CASE WHEN excluded.description != '' THEN excluded.description ELSE monitored_sources.description END,
                url = CASE WHEN excluded.url != '' THEN excluded.url ELSE monitored_sources.url END,
                metadata_json = json_patch(COALESCE(monitored_sources.metadata_json, '{}'), excluded.metadata_json)
            RETURNING *
            """,
            (slug, source_type, identifier, display_name, description, url, json.dumps(metadata or {}, ensure_ascii=False), utcnow_iso()),
        ).fetchone()
        source = dict(row)
        source["metadata"] = json.loads(source.pop("metadata_json") or "{}")
        source["enabled"] = bool(source["enabled"])
        return source

    def upsert_monitored_source(
        self,
        project_slug: str,
        source_type: str,
        identifier: str,
        display_name: str,
        *,
        description: str = "",
        url: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            return self.write_monitored_source(
                conn, project_slug, source_type, identifier, display_name,
                description=description, url=url, metadata=metadata,
            )

    @staticmethod
    def _write_settings(conn: sqlite3.Connection, settings: dict[str, str]) -> None:
        now = utcnow_iso()
        conn.executemany(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            [(key, str(value), now) for key, value in settings.items()],
        )

    def list_project_groups(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_groups ORDER BY is_active DESC, id ASC"
            ).fetchall()
            return [self._public_project(row) for row in rows]

    @classmethod
    def _public_project(cls, row: sqlite3.Row) -> dict[str, Any]:
        project = dict(row)
        project["is_active"] = bool(project["is_active"])
        project["keywords"] = [part.strip() for part in (project.get("query_keywords") or "").split(",") if part.strip()]
        creds = cls._resolve_matrix_creds(project)
        project["matrix_homeserver"] = creds["homeserver"]
        project["matrix_user_id"] = creds["user_id"]
        project["matrix_configured"] = bool(creds["homeserver"] and creds["user_id"] and creds["access_token"])
        project.pop("matrix_access_token", None)
        return project

    def get_active_project_group(self) -> dict[str, Any]:
        groups = self.list_project_groups()
        for g in groups:
            if g["is_active"]:
                return g
        if groups:
            return groups[0]
        return {
            "id": 0,
            "slug": "hypit",
            "name": "hypit",
            "description": "Video-as-Code / SVML 代码化短视频编排与爆款克隆项目",
            "query_keywords": "hypit,hypit-ai,SVML,Video as Code,Claude Code video",
            "keywords": ["hypit", "hypit-ai", "SVML", "Video as Code", "Claude Code video"],
            "beeper_tag": "u.hypit",
            "demo_chat_id": self.get_setting("beeper_demo_chat_id", ""),
            "github_feed_chat_id": self.get_setting("beeper_github_feed_chat_id", ""),
            "is_active": True,
        }

    def create_project_group(
        self,
        *,
        slug: str,
        name: str,
        description: str = "",
        query_keywords: str = "",
        icon: str = "",
        persona: str = "",
        activate: bool = True,
        preserve_existing: bool = False,
    ) -> dict[str, Any]:
        clean_slug = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "-" for ch in slug.strip().lower()).strip("-_")
        if not clean_slug:
            raise ValueError("项目分组 slug 不能为空")
        beeper_tag = f"u.{clean_slug}"
        kw = query_keywords.strip() or clean_slug
        clean_icon = (icon or "").replace("🤖", "").strip()
        now = utcnow_iso()
        conflict = "DO NOTHING" if preserve_existing else """
            DO UPDATE SET name = excluded.name,
                          description = excluded.description,
                          query_keywords = excluded.query_keywords,
                          icon = excluded.icon,
                          persona = CASE WHEN excluded.persona != '' THEN excluded.persona ELSE project_groups.persona END
        """
        with self.connect() as conn:
            conn.execute(
                f"""
                INSERT INTO project_groups
                (slug, name, description, query_keywords, beeper_tag, icon, persona, demo_chat_id, github_feed_chat_id, is_active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 0, ?)
                ON CONFLICT(slug) {conflict}
                """,
                (clean_slug, name.strip() or clean_slug, description.strip(), kw, beeper_tag, clean_icon, persona.strip(), now),
            )
            if activate:
                conn.execute("UPDATE project_groups SET is_active = (slug = ?)", (clean_slug,))
            row = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
            if activate:
                self._write_settings(conn, {
                    "beeper_demo_chat_id": row["demo_chat_id"],
                    "beeper_github_feed_chat_id": row["github_feed_chat_id"],
                })
        return self._public_project(row)

    def update_project_group(
        self,
        slug: str,
        *,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        persona: str | None = None,
        query_keywords: str | None = None,
        matrix_homeserver: str | None = None,
        matrix_user_id: str | None = None,
        matrix_access_token: str | None = None,
    ) -> dict[str, Any] | None:
        clean_slug = slug.strip().lower()
        updates: list[str] = []
        params: list[Any] = []
        if name is not None:
            updates.append("name = ?")
            params.append(name.strip())
        if description is not None:
            updates.append("description = ?")
            params.append(description.strip())
        if icon is not None:
            updates.append("icon = ?")
            params.append(icon.replace("🤖", "").strip())
        if persona is not None:
            updates.append("persona = ?")
            params.append(persona.strip())
        if query_keywords is not None:
            updates.append("query_keywords = ?")
            params.append(query_keywords.strip())
        if matrix_homeserver is not None:
            updates.append("matrix_homeserver = ?")
            params.append(matrix_homeserver.strip().rstrip("/"))
        if matrix_user_id is not None:
            updates.append("matrix_user_id = ?")
            params.append(matrix_user_id.strip())
        if matrix_access_token is not None:
            updates.append("matrix_access_token = ?")
            params.append(matrix_access_token.strip())
        if updates:
            params.append(clean_slug)
            with self.connect() as conn:
                conn.execute(f"UPDATE project_groups SET {', '.join(updates)} WHERE slug = ?", tuple(params))
        return self.get_project_group(clean_slug)

    @staticmethod
    def _resolve_matrix_creds(row: dict[str, Any]) -> dict[str, str]:
        import os
        import re

        slug_env = re.sub(r"[^A-Z0-9]+", "_", str(row.get("slug") or "").upper()).strip("_")
        homeserver = (
            (row.get("matrix_homeserver") or "").strip()
            or os.environ.get(f"MATRIX_BOT_{slug_env}_HOMESERVER", "").strip()
            or os.environ.get("MATRIX_BOT_HOMESERVER", "").strip()
        ).rstrip("/")
        user_id = (
            (row.get("matrix_user_id") or "").strip()
            or os.environ.get(f"MATRIX_BOT_{slug_env}_USER_ID", "").strip()
        )
        access_token = (
            (row.get("matrix_access_token") or "").strip()
            or os.environ.get(f"MATRIX_BOT_{slug_env}_TOKEN", "").strip()
            or os.environ.get(f"MATRIX_BOT_{slug_env}_ACCESS_TOKEN", "").strip()
        )
        if not homeserver and user_id and ":" in user_id:
            domain = user_id.split(":", 1)[1].strip()
            if domain:
                homeserver = f"https://{domain}"
        return {
            "homeserver": homeserver,
            "user_id": user_id,
            "access_token": access_token,
        }

    def get_group_matrix_credentials(self, slug: str) -> dict[str, str]:
        clean_slug = (slug or "").strip().lower()
        if not clean_slug:
            return {"homeserver": "", "user_id": "", "access_token": ""}
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
        if not row:
            return {"homeserver": "", "user_id": "", "access_token": ""}
        return self._resolve_matrix_creds(dict(row))

    def list_matrix_bot_user_ids(self) -> set[str]:
        ids: set[str] = set()
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM project_groups").fetchall()
        for r in rows:
            creds = self._resolve_matrix_creds(dict(r))
            if creds["user_id"]:
                ids.add(creds["user_id"])
        return ids

    def activate_project_group(self, slug: str) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
            if not row:
                raise ValueError(f"未找到项目分组：{clean_slug}")
            conn.execute("UPDATE project_groups SET is_active = (slug = ?)", (clean_slug,))
            updated = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
            self._write_settings(conn, {
                "beeper_demo_chat_id": updated["demo_chat_id"],
                "beeper_github_feed_chat_id": updated["github_feed_chat_id"],
            })
        return self._public_project(updated)

    def update_project_group_rooms(
        self,
        slug: str,
        *,
        demo_chat_id: str | None = None,
        github_feed_chat_id: str | None = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
            if not row:
                raise ValueError(f"未找到项目分组：{clean_slug}")
            new_demo = row["demo_chat_id"] if demo_chat_id is None else demo_chat_id.strip()
            new_gh = row["github_feed_chat_id"] if github_feed_chat_id is None else github_feed_chat_id.strip()
            room_ids = {value for value in (new_demo, new_gh) if value}
            for room_id in room_ids:
                if conn.execute(
                    "SELECT 1 FROM project_groups WHERE slug != ? AND (demo_chat_id = ? OR github_feed_chat_id = ?)",
                    (clean_slug, room_id, room_id),
                ).fetchone():
                    raise ValueError("该 Beeper 房间已绑定另一个项目")
            conn.execute(
                "UPDATE project_groups SET demo_chat_id = ?, github_feed_chat_id = ? WHERE slug = ?",
                (new_demo, new_gh, clean_slug),
            )
            updated = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (clean_slug,)).fetchone()
            settings = {f"beeper_demo_chat_id_{clean_slug}": new_demo, f"beeper_github_feed_chat_id_{clean_slug}": new_gh}
            if updated["is_active"]:
                settings.update({"beeper_demo_chat_id": new_demo, "beeper_github_feed_chat_id": new_gh})
            self._write_settings(conn, settings)
        return self._public_project(updated)

    def get_project_group(self, slug: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM project_groups WHERE slug = ?", (slug.strip().lower(),)).fetchone()
        return self._public_project(row) if row else None

    def get_project_group_by_chat_id(self, chat_id: str) -> dict[str, Any] | None:
        cid = (chat_id or "").strip()
        if not cid:
            return None
        for g in self.list_project_groups():
            if g.get("demo_chat_id") == cid or g.get("github_feed_chat_id") == cid:
                return g
        return None

    def _replace_project_conversation(
        self, conn: sqlite3.Connection, slug: str, group: sqlite3.Row | None, replacement_room_ids: dict[str, str],
    ) -> tuple[str, str]:
        old_room = group["demo_chat_id"] if group else ""
        if not old_room or replacement_room_ids.keys() != {old_room}:
            raise ValueError("Project conversation changed during rotation")
        new_room = replacement_room_ids[old_room]
        if not new_room or new_room in (old_room, group["github_feed_chat_id"]) or conn.execute(
            "SELECT 1 FROM project_groups WHERE slug != ? AND (demo_chat_id = ? OR github_feed_chat_id = ?)",
            (slug, new_room, new_room),
        ).fetchone():
            raise ValueError("The replacement Beeper conversation is already reserved")
        conn.execute("UPDATE project_groups SET demo_chat_id = ? WHERE slug = ?", (new_room, slug))
        conn.execute(
            "DELETE FROM settings WHERE key IN (?, ?)",
            (f"agent_watermark_{old_room}", f"agent_watermark_{new_room}"),
        )
        settings = {f"beeper_demo_chat_id_{slug}": new_room}
        if group["is_active"]:
            settings["beeper_demo_chat_id"] = new_room
        self._write_settings(conn, settings)
        return old_room, new_room

    def clear_command_history(
        self, project_slug: str, *, replacement_room_ids: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Empty the agent conversation and optionally transfer the existing room's feed receipts."""
        slug = project_slug.strip().lower()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if replacement_room_ids:
                group = conn.execute(
                    "SELECT demo_chat_id, github_feed_chat_id, is_active FROM project_groups WHERE slug = ?", (slug,),
                ).fetchone()
                old_room, new_room = self._replace_project_conversation(conn, slug, group, replacement_room_ids)
                conn.execute("UPDATE OR IGNORE beeper_feed_deliveries SET chat_id = ? WHERE chat_id = ?", (new_room, old_room))
                conn.execute("DELETE FROM beeper_feed_deliveries WHERE chat_id = ?", (old_room,))
            count = conn.execute("DELETE FROM command_history WHERE project_slug = ?", (slug,)).rowcount
        return {"ok": True, "project_slug": slug, "deleted": {"command_history": count}}

    def clear_project_history(
        self, project_slug: str, *, replacement_room_ids: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Clear project history and commit a new active room in the same transaction."""
        slug = project_slug.strip().lower()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            group = conn.execute(
                "SELECT demo_chat_id, github_feed_chat_id, is_active FROM project_groups WHERE slug = ?",
                (slug,),
            ).fetchone()
            active_room = group["demo_chat_id"] if group else ""
            if replacement_room_ids:
                self._replace_project_conversation(conn, slug, group, replacement_room_ids)
            d_cnt = conn.execute(
                "DELETE FROM drafts WHERE project_slug = ? OR topic_id IN (SELECT id FROM topics WHERE project_slug = ?)",
                (slug, slug),
            ).rowcount
            m_cnt = conn.execute("DELETE FROM raw_messages WHERE project_slug = ?", (slug,)).rowcount
            t_cnt = conn.execute("DELETE FROM topics WHERE project_slug = ?", (slug,)).rowcount
            c_cnt = conn.execute("DELETE FROM command_history WHERE project_slug = ?", (slug,)).rowcount
            f_cnt = conn.execute("DELETE FROM beeper_feed_deliveries WHERE chat_id = ?", (active_room,)).rowcount if active_room else 0
        return {
            "ok": True,
            "project_slug": slug,
            "deleted": {
                "raw_messages": m_cnt,
                "topics": t_cnt,
                "drafts": d_cnt,
                "command_history": c_cnt,
                "feed_deliveries": f_cnt,
            },
        }


db = Database()
