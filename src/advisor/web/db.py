"""Modular SQLite facade for Jiaoyan Research Workspace.

Domain methods are cleanly decomposed into focused mixins:
- db_reports.ReportsMixin
- db_workspace.WorkspaceMixin
- db_runs.RunsAndJobsMixin
- db_overview.OverviewMixin
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from advisor.web.db_common import json_dumps as _json_dumps, json_loads as _json_loads, row_dict, utc_now
from advisor.web.db_overview import OverviewMixin
from advisor.web.db_reports import ReportsMixin
from advisor.web.db_runs import RunsAndJobsMixin
from advisor.web.db_workspace import WorkspaceMixin
from advisor.web.migrations import run_migrations

__all__ = ["ResearchDatabase", "utc_now", "_json_dumps", "_json_loads"]


class ResearchDatabase(ReportsMixin, WorkspaceMixin, RunsAndJobsMixin, OverviewMixin):
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return row_dict(row)

    def initialize(self) -> None:
        with self.connection() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_date TEXT NOT NULL,
                    frequency TEXT NOT NULL,
                    title TEXT NOT NULL,
                    markdown_path TEXT NOT NULL UNIQUE,
                    json_path TEXT,
                    markdown_content TEXT NOT NULL,
                    json_content TEXT,
                    source TEXT NOT NULL DEFAULT 'local',
                    analysis_mode TEXT,
                    data_as_of TEXT,
                    generated_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reports_date ON reports(report_date DESC);

                CREATE TABLE IF NOT EXISTS model_profiles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    provider_type TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    model TEXT NOT NULL,
                    api_style TEXT NOT NULL DEFAULT 'openai_chat',
                    temperature REAL NOT NULL DEFAULT 0.3,
                    context_tokens INTEGER NOT NULL DEFAULT 64000,
                    output_char_budget INTEGER NOT NULL DEFAULT 50000,
                    max_tokens INTEGER NOT NULL DEFAULT 6000,
                    timeout INTEGER NOT NULL DEFAULT 120,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    profile_id TEXT,
                    model TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(profile_id) REFERENCES model_profiles(id) ON DELETE SET NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);

                CREATE TABLE IF NOT EXISTS ideas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active',
                    conviction INTEGER NOT NULL DEFAULT 3,
                    time_horizon TEXT NOT NULL DEFAULT '中期',
                    source_conversation_id TEXT,
                    source_message_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(source_conversation_id) REFERENCES conversations(id) ON DELETE SET NULL,
                    FOREIGN KEY(source_message_id) REFERENCES messages(id) ON DELETE SET NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ideas_status ON ideas(status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS data_jobs (
                    id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_batch INTEGER NOT NULL DEFAULT 0,
                    total_batches INTEGER NOT NULL,
                    completed_batches INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    errors_json TEXT NOT NULL DEFAULT '[]',
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_data_jobs_updated ON data_jobs(updated_at DESC);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS catalyst_events (
                    id TEXT PRIMARY KEY,
                    event_date TEXT NOT NULL,
                    stock_code TEXT NOT NULL DEFAULT '',
                    stock_name TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '财报/业绩',
                    title TEXT NOT NULL,
                    impact TEXT NOT NULL DEFAULT 'neutral',
                    verification_note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_catalysts_date ON catalyst_events(status, event_date ASC);

                CREATE TABLE IF NOT EXISTS watchlist_positions (
                    id TEXT PRIMARY KEY,
                    stock_code TEXT NOT NULL UNIQUE,
                    stock_name TEXT NOT NULL,
                    portfolio_role TEXT NOT NULL DEFAULT '观察池',
                    target_weight_pct REAL NOT NULL DEFAULT 0,
                    factor_tag TEXT NOT NULL DEFAULT '',
                    core_thesis TEXT NOT NULL DEFAULT '',
                    valuation_zone TEXT NOT NULL DEFAULT '',
                    invalidation_line TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS overview_syntheses (
                    id TEXT PRIMARY KEY,
                    generated_at TEXT NOT NULL,
                    profile_id TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    user_focus TEXT NOT NULL DEFAULT '',
                    summary_markdown TEXT NOT NULL,
                    context_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_overview_syntheses_created ON overview_syntheses(created_at DESC);

                CREATE TABLE IF NOT EXISTS macro_sentiment_snapshots (
                    snapshot_date TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS research_briefings (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '宏观政策',
                    source TEXT NOT NULL DEFAULT '手动投喂',
                    source_date TEXT NOT NULL DEFAULT '',
                    content_text TEXT NOT NULL,
                    original_filename TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_briefings_updated ON research_briefings(enabled DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS full_pipeline_runs (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'running',
                    step_index INTEGER NOT NULL DEFAULT 0,
                    step_total INTEGER NOT NULL DEFAULT 3,
                    stage_label TEXT NOT NULL DEFAULT '等待启动',
                    profile_id TEXT NOT NULL DEFAULT '',
                    include_premarket INTEGER NOT NULL DEFAULT 1,
                    premarket_report_id TEXT NOT NULL DEFAULT '',
                    synthesis_id TEXT NOT NULL DEFAULT '',
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS industry_flow_daily (
                    board_code TEXT NOT NULL,
                    board_name TEXT NOT NULL DEFAULT '',
                    trade_date TEXT NOT NULL,
                    close REAL,
                    pct_chg REAL,
                    main_net_yi REAL,
                    super_large_net_yi REAL,
                    large_net_yi REAL,
                    main_net_pct REAL,
                    est_amount_yi REAL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (board_code, trade_date)
                );
                CREATE INDEX IF NOT EXISTS idx_industry_flow_date ON industry_flow_daily(trade_date DESC);

                CREATE TABLE IF NOT EXISTS report_tracking_outcomes (
                    id TEXT PRIMARY KEY,
                    report_type TEXT NOT NULL,
                    report_id TEXT NOT NULL,
                    subject_code TEXT NOT NULL DEFAULT '',
                    subject_name TEXT NOT NULL DEFAULT '',
                    baseline_date TEXT NOT NULL,
                    baseline_price REAL,
                    benchmark_baseline REAL,
                    ret_20d REAL,
                    ret_60d REAL,
                    ret_120d REAL,
                    excess_60d REAL,
                    excess_120d REAL,
                    max_drawdown_120d REAL,
                    latest_price REAL,
                    latest_date TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'tracking',
                    invalidation_note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(report_type, report_id)
                );

                CREATE TABLE IF NOT EXISTS backtest_strategies (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    spec_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(reports)").fetchall()}
            if "generated_at" not in columns:
                conn.execute("ALTER TABLE reports ADD COLUMN generated_at TEXT")
            conn.execute("UPDATE reports SET generated_at=created_at WHERE generated_at IS NULL OR generated_at='' ")
            profile_columns = {row[1] for row in conn.execute("PRAGMA table_info(model_profiles)").fetchall()}
            if "context_tokens" not in profile_columns:
                conn.execute("ALTER TABLE model_profiles ADD COLUMN context_tokens INTEGER NOT NULL DEFAULT 64000")
            if "output_char_budget" not in profile_columns:
                conn.execute("ALTER TABLE model_profiles ADD COLUMN output_char_budget INTEGER NOT NULL DEFAULT 50000")
            if "timeout" not in profile_columns:
                conn.execute("ALTER TABLE model_profiles ADD COLUMN timeout INTEGER NOT NULL DEFAULT 120")
            self._seed_profiles(conn)
            run_migrations(conn)

    def _seed_profiles(self, conn: sqlite3.Connection) -> None:
        now = utc_now()
        profiles = [
            ("openai", "OpenAI", "openai", "https://api.openai.com/v1", "gpt-5.5", "openai_responses"),
            ("deepseek", "DeepSeek", "deepseek", "https://api.deepseek.com/v1", "deepseek-chat", "openai_chat"),
            ("dashscope", "阿里百炼", "dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-max", "openai_chat"),
        ]
        conn.executemany(
            """INSERT OR IGNORE INTO model_profiles
               (id,name,provider_type,base_url,model,api_style,temperature,max_tokens,enabled,created_at,updated_at)
               VALUES (?,?,?,?,?,?,0.3,6000,1,?,?)""",
            [(*profile, now, now) for profile in profiles],
        )
