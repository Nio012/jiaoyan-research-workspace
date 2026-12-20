from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from advisor.web.migrations import run_migrations
from advisor.web.data_freshness import batch_status, latest_current_processed


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _json_loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value or _json_dumps(default))
    except (TypeError, json.JSONDecodeError):
        return default


class ResearchDatabase:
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

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    def sync_reports(self, project_root: Path) -> dict[str, int]:
        imported = updated = 0
        for frequency in ("daily", "weekly"):
            folder = project_root / "reports" / frequency
            if not folder.exists():
                continue
            for markdown_path in sorted(folder.glob("*.md")):
                markdown = markdown_path.read_text(encoding="utf-8")
                json_path = markdown_path.with_suffix(".json")
                json_text = json_path.read_text(encoding="utf-8") if json_path.exists() else None
                metadata: dict[str, Any] = {}
                if json_text:
                    try:
                        metadata = json.loads(json_text)
                    except json.JSONDecodeError:
                        metadata = {}
                match = re.search(r"(20\d{2}-\d{2}-\d{2})", markdown_path.stem)
                report_date = str(metadata.get("date") or (match.group(1) if match else "unknown"))
                title_line = next((line.lstrip("# ").strip() for line in markdown.splitlines() if line.startswith("# ")), markdown_path.stem)
                source = str(metadata.get("provider") or ("Eastmoney" if "eastmoney" in markdown_path.stem else "local"))
                now = utc_now()
                generated_at = str(metadata.get("generated_at") or datetime.fromtimestamp(markdown_path.stat().st_mtime, ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"))
                with self.connection() as conn:
                    existing = conn.execute("SELECT id FROM reports WHERE markdown_path=?", (str(markdown_path.resolve()),)).fetchone()
                    conn.execute(
                        """INSERT INTO reports
                           (report_date,frequency,title,markdown_path,json_path,markdown_content,json_content,source,analysis_mode,data_as_of,generated_at,created_at,updated_at,snapshot_id)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(markdown_path) DO UPDATE SET
                           report_date=excluded.report_date,frequency=excluded.frequency,title=excluded.title,
                           json_path=excluded.json_path,markdown_content=excluded.markdown_content,json_content=excluded.json_content,
                           source=excluded.source,analysis_mode=excluded.analysis_mode,data_as_of=excluded.data_as_of,
                           generated_at=excluded.generated_at,updated_at=excluded.updated_at,snapshot_id=excluded.snapshot_id""",
                        (report_date, frequency, title_line, str(markdown_path.resolve()), str(json_path.resolve()) if json_path.exists() else None,
                         markdown, json_text, source, metadata.get("analysis_mode"), metadata.get("data_as_of"), generated_at, now, now,
                         metadata.get("snapshot_id")),
                    )
                    if existing:
                        updated += 1
                    else:
                        imported += 1
        return {"imported": imported, "updated": updated}

    def list_reports(self, query: str = "", frequency: str = "") -> list[dict[str, Any]]:
        sql = "SELECT id,report_date,frequency,title,source,analysis_mode,data_as_of,generated_at,updated_at FROM reports WHERE 1=1"
        params: list[Any] = []
        if query:
            sql += " AND (title LIKE ? OR markdown_content LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%"])
        if frequency:
            sql += " AND frequency=?"; params.append(frequency)
        sql += " ORDER BY generated_at DESC, id DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_report(self, report_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        result = self._row(row)
        if result and result.get("json_content"):
            try:
                result["structured"] = json.loads(result["json_content"])
            except json.JSONDecodeError:
                result["structured"] = None
        return result

    def get_report_by_path(self, markdown_path: Path) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM reports WHERE markdown_path=?", (str(markdown_path.resolve()),)).fetchone()
        return self.get_report(int(row["id"])) if row else None

    def delete_report_record(self, report_id: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
        return cursor.rowcount == 1

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO app_settings (key,value,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, value, utc_now()),
            )

    def save_industry_chain_report(self, data: dict[str, Any]) -> dict[str, Any]:
        report_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO industry_chain_reports
                   (id,chain_name,report_date,report_title,report_markdown,report_json,input_data_snapshot,
                    source_list,model_name,prompt_version,created_at,updated_at,snapshot_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report_id,
                    str(data["chain_name"]),
                    str(data["report_date"]),
                    str(data["report_title"]),
                    str(data["report_markdown"]),
                    _json_dumps(data.get("report_json")),
                    _json_dumps(data.get("input_data_snapshot")),
                    _json_dumps(data.get("source_list") or []),
                    str(data.get("model_name") or ""),
                    str(data.get("prompt_version") or ""),
                    now,
                    now,
                    data.get("snapshot_id"),
                ),
            )
            for node in data.get("nodes") or []:
                conn.execute(
                    """INSERT INTO industry_chain_nodes
                       (id,chain_report_id,chain_name,node_type,node_name,description,related_industries,
                        related_stocks,key_metrics,risk_factors,source_list,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(node.get("id") or uuid.uuid4().hex),
                        report_id,
                        str(data["chain_name"]),
                        str(node["node_type"]),
                        str(node["node_name"]),
                        str(node.get("description") or ""),
                        _json_dumps(node.get("related_industries") or []),
                        _json_dumps(node.get("related_stocks") or []),
                        _json_dumps(node.get("key_metrics") or {}),
                        _json_dumps(node.get("risk_factors") or []),
                        _json_dumps(node.get("source_list") or []),
                        str(node.get("confidence") or "low"),
                    ),
                )
        return self.get_industry_chain_report(report_id) or {}

    def list_industry_chain_reports(self, query: str = "") -> list[dict[str, Any]]:
        sql = """SELECT id,chain_name,report_date,report_title,model_name,prompt_version,created_at,updated_at
                 FROM industry_chain_reports WHERE 1=1"""
        params: list[Any] = []
        if query:
            sql += " AND (chain_name LIKE ? OR report_title LIKE ? OR report_markdown LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
        sql += " ORDER BY created_at DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_industry_chain_report(self, report_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM industry_chain_reports WHERE id=?", (report_id,)).fetchone()
            nodes = conn.execute("SELECT * FROM industry_chain_nodes WHERE chain_report_id=? ORDER BY node_type,node_name", (report_id,)).fetchall()
        result = self._row(row)
        if not result:
            return None
        for field in ("report_json", "input_data_snapshot", "source_list"):
            result[field] = _json_loads(result.get(field), [] if field == "source_list" else {})
        result["nodes"] = []
        for node in nodes:
            item = dict(node)
            for field in ("related_industries", "related_stocks", "risk_factors", "source_list"):
                item[field] = _json_loads(item.get(field), [])
            item["key_metrics"] = _json_loads(item.get("key_metrics"), {})
            result["nodes"].append(item)
        return result

    def save_stock_deep_dive_report(self, data: dict[str, Any]) -> dict[str, Any]:
        report_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()

        def dumps(value: Any) -> str:
            return json.dumps(value if value is not None else {}, ensure_ascii=False)

        with self.connection() as conn:
            conn.execute(
                """INSERT INTO stock_deep_dive_reports
                   (id,stock_code,stock_name,report_date,report_markdown,report_json,financial_snapshot,
                    business_snapshot,news_snapshot,technical_snapshot,source_list,model_name,prompt_version,created_at,snapshot_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report_id,
                    str(data["stock_code"]),
                    str(data["stock_name"]),
                    str(data["report_date"]),
                    str(data["report_markdown"]),
                    dumps(data.get("report_json")),
                    dumps(data.get("financial_snapshot")),
                    dumps(data.get("business_snapshot")),
                    dumps(data.get("news_snapshot")),
                    dumps(data.get("technical_snapshot")),
                    dumps(data.get("source_list") or []),
                    str(data.get("model_name") or ""),
                    str(data.get("prompt_version") or ""),
                    now,
                    data.get("snapshot_id"),
                ),
            )
        return self.get_stock_deep_dive_report(report_id) or {}

    def list_stock_deep_dive_reports(self, query: str = "") -> list[dict[str, Any]]:
        sql = """SELECT id,stock_code,stock_name,report_date,model_name,prompt_version,report_json,
                        length(report_markdown) AS report_chars,created_at
                 FROM stock_deep_dive_reports WHERE 1=1"""
        params: list[Any] = []
        if query:
            sql += " AND (stock_code LIKE ? OR stock_name LIKE ? OR report_markdown LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
        sql += " ORDER BY created_at DESC"
        with self.connection() as conn:
            rows = []
            for row in conn.execute(sql, params).fetchall():
                item = dict(row)
                report_json = _json_loads(item.pop("report_json", None), {})
                item["research_mode"] = report_json.get("research_mode") or ""
                item["quality_warnings"] = report_json.get("quality_warnings") or []
                rows.append(item)
            return rows

    def get_stock_deep_dive_report(self, report_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM stock_deep_dive_reports WHERE id=?", (report_id,)).fetchone()
        result = self._row(row)
        if not result:
            return None
        for field in ("report_json", "financial_snapshot", "business_snapshot", "news_snapshot", "technical_snapshot", "source_list"):
            try:
                result[field] = json.loads(result.get(field) or "{}")
            except json.JSONDecodeError:
                result[field] = {} if field != "source_list" else []
        return result

    def save_trade_record(self, data: dict[str, Any]) -> dict[str, Any]:
        trade_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO trade_records
                   (id,trade_date,trade_time,stock_code,stock_name,action,price,quantity,amount,fee,tax,commission,
                    transfer_fee,industry,strategy_type,trade_reason,thesis,risk_points,confidence_level,is_planned_trade,
                    source_type,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trade_id,
                    str(data["trade_date"]),
                    data.get("trade_time"),
                    str(data["stock_code"]),
                    str(data["stock_name"]),
                    str(data.get("action") or "buy"),
                    float(data.get("price") or 0),
                    float(data.get("quantity") or 0),
                    float(data.get("amount") or (float(data.get("price") or 0) * float(data.get("quantity") or 0))),
                    float(data.get("fee") or 0),
                    float(data.get("tax") or 0),
                    float(data.get("commission") or 0),
                    float(data.get("transfer_fee") or 0),
                    data.get("industry"),
                    data.get("strategy_type"),
                    str(data.get("trade_reason") or ""),
                    str(data.get("thesis") or ""),
                    _json_dumps(data.get("risk_points") or []),
                    data.get("confidence_level"),
                    int(bool(data.get("is_planned_trade", True))),
                    str(data.get("source_type") or "manual"),
                    now,
                    now,
                ),
            )
        return self.get_trade_record(trade_id) or {}

    def list_trade_records(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM trade_records ORDER BY trade_date DESC,trade_time DESC,created_at DESC").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["risk_points"] = _json_loads(item.get("risk_points"), [])
            result.append(item)
        return result

    def get_trade_record(self, trade_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM trade_records WHERE id=?", (trade_id,)).fetchone()
        result = self._row(row)
        if result:
            result["risk_points"] = _json_loads(result.get("risk_points"), [])
        return result

    def save_trade_attribution(self, data: dict[str, Any]) -> dict[str, Any]:
        attribution_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO trade_attributions
                   (id,trade_record_id,review_date,current_price,realized_pnl,unrealized_pnl,pnl_pct,holding_days,
                    max_favorable_excursion,max_adverse_excursion,benchmark_return,industry_return,
                    excess_return_vs_benchmark,excess_return_vs_industry,attribution_market_beta,
                    attribution_industry_beta,attribution_stock_alpha,attribution_position_sizing,
                    attribution_timing,attribution_luck_or_unclassified,plan_followed,violated_rules,
                    review_conclusion,next_action_suggestion,price_path_analyzed,possible_chasing,
                    possible_early_exit,plan_violation,stop_loss_violation,over_concentration_at_trade,
                    benchmark_comparison_json,industry_comparison_json,chart_snapshot_path,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    attribution_id,
                    str(data["trade_record_id"]),
                    str(data["review_date"]),
                    data.get("current_price"),
                    data.get("realized_pnl"),
                    data.get("unrealized_pnl"),
                    data.get("pnl_pct"),
                    data.get("holding_days"),
                    data.get("max_favorable_excursion"),
                    data.get("max_adverse_excursion"),
                    data.get("benchmark_return"),
                    data.get("industry_return"),
                    data.get("excess_return_vs_benchmark"),
                    data.get("excess_return_vs_industry"),
                    data.get("attribution_market_beta"),
                    data.get("attribution_industry_beta"),
                    data.get("attribution_stock_alpha"),
                    data.get("attribution_position_sizing"),
                    data.get("attribution_timing"),
                    data.get("attribution_luck_or_unclassified"),
                    int(bool(data.get("plan_followed"))) if data.get("plan_followed") is not None else None,
                    _json_dumps(data.get("violated_rules") or []),
                    str(data.get("review_conclusion") or ""),
                    data.get("next_action_suggestion"),
                    int(bool(data.get("price_path_analyzed", False))),
                    int(bool(data.get("possible_chasing", False))),
                    int(bool(data.get("possible_early_exit", False))),
                    int(bool(data.get("plan_violation", False))),
                    int(bool(data.get("stop_loss_violation", False))),
                    int(bool(data.get("over_concentration_at_trade", False))),
                    _json_dumps(data.get("benchmark_comparison_json") or {}),
                    _json_dumps(data.get("industry_comparison_json") or {}),
                    data.get("chart_snapshot_path"),
                    now,
                ),
            )
        return self.get_trade_attribution(attribution_id) or {}

    def list_trade_attributions(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT a.*,t.stock_code,t.stock_name,t.action,t.trade_date
                   FROM trade_attributions a JOIN trade_records t ON t.id=a.trade_record_id
                   ORDER BY a.created_at DESC"""
            ).fetchall()
        return [self._decode_attribution_row(dict(row)) for row in rows]

    def get_trade_attribution(self, attribution_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """SELECT a.*,t.stock_code,t.stock_name,t.action,t.trade_date
                   FROM trade_attributions a JOIN trade_records t ON t.id=a.trade_record_id WHERE a.id=?""",
                (attribution_id,),
            ).fetchone()
        return self._decode_attribution_row(dict(row)) if row else None

    @staticmethod
    def _decode_attribution_row(row: dict[str, Any]) -> dict[str, Any]:
        row["violated_rules"] = _json_loads(row.get("violated_rules"), [])
        row["benchmark_comparison_json"] = _json_loads(row.get("benchmark_comparison_json"), {})
        row["industry_comparison_json"] = _json_loads(row.get("industry_comparison_json"), {})
        return row

    def list_profiles(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM model_profiles ORDER BY enabled DESC,name").fetchall()]

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            return self._row(conn.execute("SELECT * FROM model_profiles WHERE id=?", (profile_id,)).fetchone())

    def save_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        profile_id = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO model_profiles (id,name,provider_type,base_url,model,api_style,temperature,context_tokens,output_char_budget,max_tokens,timeout,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name,provider_type=excluded.provider_type,base_url=excluded.base_url,model=excluded.model,
                   api_style=excluded.api_style,temperature=excluded.temperature,context_tokens=excluded.context_tokens,
                   output_char_budget=excluded.output_char_budget,max_tokens=excluded.max_tokens,
                   timeout=excluded.timeout,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (profile_id, str(data["name"]), str(data.get("provider_type") or "custom"), str(data["base_url"]).rstrip("/"),
                 str(data["model"]), str(data.get("api_style") or "openai_chat"), float(data.get("temperature", .3)),
                 int(data.get("context_tokens", 64000)), int(data.get("output_char_budget", 50000)),
                 int(data.get("max_tokens", 6000)),
                 int(data.get("timeout", 120)),
                 int(bool(data.get("enabled", True))), now, now),
            )
        return self.get_profile(profile_id) or {}

    def list_conversations(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT c.*, COUNT(m.id) AS message_count FROM conversations c
                   LEFT JOIN messages m ON m.conversation_id=c.id GROUP BY c.id ORDER BY c.updated_at DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def create_conversation(self, title: str, profile_id: str | None = None, model: str | None = None) -> dict[str, Any]:
        conversation_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?)", (conversation_id, title[:100] or "新对话", profile_id, model, now, now))
        return self.get_conversation(conversation_id) or {}

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            return self._row(conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone())

    def list_messages(self, conversation_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conversation_id, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def add_message(self, conversation_id: str, role: str, content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as conn:
            cursor = conn.execute("INSERT INTO messages (conversation_id,role,content,metadata_json,created_at) VALUES (?,?,?,?,?)", (conversation_id, role, content, json.dumps(metadata or {}, ensure_ascii=False), now))
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
            row = conn.execute("SELECT * FROM messages WHERE id=?", (cursor.lastrowid,)).fetchone()
        return dict(row)

    def list_ideas(self, status: str = "") -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM ideas", []
        if status:
            sql += " WHERE status=?"; params.append(status)
        sql += " ORDER BY updated_at DESC,id DESC"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        for row in rows:
            row["tags"] = json.loads(row.pop("tags_json") or "[]")
        return rows

    def save_idea(self, data: dict[str, Any], idea_id: int | None = None) -> dict[str, Any]:
        now = utc_now()
        tags = data.get("tags") or []
        if isinstance(tags, str):
            tags = [x.strip() for x in tags.split(",") if x.strip()]
        with self.connection() as conn:
            if idea_id:
                conn.execute(
                    """UPDATE ideas SET title=?,content=?,tags_json=?,status=?,conviction=?,time_horizon=?,updated_at=? WHERE id=?""",
                    (str(data["title"]), str(data["content"]), json.dumps(tags, ensure_ascii=False), str(data.get("status") or "active"),
                     max(1, min(5, int(data.get("conviction", 3)))), str(data.get("time_horizon") or "中期"), now, idea_id),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO ideas (title,content,tags_json,status,conviction,time_horizon,source_conversation_id,source_message_id,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (str(data["title"]), str(data["content"]), json.dumps(tags, ensure_ascii=False), str(data.get("status") or "active"),
                     max(1, min(5, int(data.get("conviction", 3)))), str(data.get("time_horizon") or "中期"),
                     data.get("source_conversation_id"), data.get("source_message_id"), now, now),
                )
                idea_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone()
        result = dict(row)
        result["tags"] = json.loads(result.pop("tags_json") or "[]")
        return result

    def latest_context(self, report_limit: int = 2, idea_limit: int = 30) -> dict[str, Any]:
        with self.connection() as conn:
            reports = [dict(row) for row in conn.execute("SELECT id,report_date,title,markdown_content FROM reports ORDER BY report_date DESC,id DESC LIMIT ?", (report_limit,)).fetchall()]
            ideas = [dict(row) for row in conn.execute("SELECT id,title,content,tags_json,conviction,time_horizon FROM ideas WHERE status='active' ORDER BY updated_at DESC LIMIT ?", (idea_limit,)).fetchall()]
        return {"reports": reports, "ideas": ideas}

    def pipeline_status(self, project_root: Path, now: datetime | None = None) -> dict[str, Any]:
        processed = project_root / "data_cache" / "processed"
        indexes_status = batch_status(project_root, "indexes", 1, now)
        industry_status = batch_status(project_root, "industry", 11, now)
        overseas_status = batch_status(project_root, "overseas", 6, now)
        geopolitics_status = batch_status(project_root, "geopolitics", 1, now)
        indexes, _ = latest_current_processed(processed, "eastmoney_indexes_*.json", "indexes", now)
        industry, _ = latest_current_processed(processed, "eastmoney_industry_rotation_*.json", "industry", now)
        overseas, _ = latest_current_processed(processed, "eastmoney_overseas_*.json", "overseas", now)
        indexes_status["coverage"] = indexes.get("coverage", 0)
        if float(indexes_status["coverage"] or 0) >= 1:
            indexes_status["completed"] = 1
            indexes_status["stale"] = 0
        industry_status["coverage"] = industry.get("coverage", 0)
        overseas_status["coverage"] = overseas.get("coverage", 0)
        return {
            "indexes_batches": indexes_status,
            "industry_batches": industry_status,
            "overseas_batches": overseas_status,
            "geopolitics_batches": geopolitics_status,
            "external_resume_required": True,
            "jobs": self.list_jobs(limit=5),
        }

    def create_job(self, job_type: str, total_batches: int) -> dict[str, Any]:
        job_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute("INSERT INTO data_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)", (job_id, job_type, "queued", 0, total_batches, 0, "等待启动", "[]", now, now, None))
        return self.get_job(job_id) or {}

    def update_job(self, job_id: str, **values: Any) -> dict[str, Any]:
        allowed = {"status", "current_batch", "completed_batches", "message", "errors_json", "finished_at"}
        clean = {k: v for k, v in values.items() if k in allowed}
        clean["updated_at"] = utc_now()
        if not clean:
            return self.get_job(job_id) or {}
        sql = "UPDATE data_jobs SET " + ",".join(f"{key}=?" for key in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), job_id])
        return self.get_job(job_id) or {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM data_jobs WHERE id=?", (job_id,)).fetchone()
        result = self._row(row)
        if result:
            result["errors"] = json.loads(result.pop("errors_json") or "[]")
        return result

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM data_jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            item = dict(row); item["errors"] = json.loads(item.pop("errors_json") or "[]"); result.append(item)
        return result

    def create_research_run(
        self,
        *,
        module: str,
        subject: dict[str, Any],
        request_payload: dict[str, Any],
        profile_id: str = "",
        model_name: str = "",
    ) -> dict[str, Any]:
        run_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO research_runs
                   (id,module,subject_json,request_json,profile_id,model_name,status,stage,
                    progress_total,progress_completed,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'queued','queued',0,0,?,?)""",
                (run_id, module, _json_dumps(subject), _json_dumps(request_payload), profile_id, model_name, now, now),
            )
        return self.get_research_run(run_id) or {}

    def get_research_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_id,)).fetchone()
        result = self._row(row)
        if result:
            result["subject"] = _json_loads(result.pop("subject_json", None), {})
            result["request"] = _json_loads(result.pop("request_json", None), {})
            result["errors"] = _json_loads(result.pop("errors_json", None), [])
        return result

    def update_research_run(self, run_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "status", "stage", "progress_total", "progress_completed", "snapshot_id",
            "report_id", "error_message", "errors_json", "finished_at",
        }
        clean = {key: value for key, value in values.items() if key in allowed}
        clean["updated_at"] = utc_now()
        sql = "UPDATE research_runs SET " + ",".join(f"{key}=?" for key in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), run_id])
        return self.get_research_run(run_id) or {}

    def list_research_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT id FROM research_runs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [run for row in rows if (run := self.get_research_run(str(row["id"]))) is not None]

    def create_data_snapshot(
        self,
        *,
        run_id: str,
        module: str,
        subject: dict[str, Any],
        analysis_cutoff: str,
    ) -> dict[str, Any]:
        snapshot_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO data_snapshots
                   (id,run_id,module,subject_json,analysis_cutoff,status,created_at)
                   VALUES (?,?,?,?,?,'collecting',?)""",
                (snapshot_id, run_id, module, _json_dumps(subject), analysis_cutoff, now),
            )
            conn.execute(
                "UPDATE research_runs SET snapshot_id=?,updated_at=? WHERE id=?",
                (snapshot_id, now, run_id),
            )
        return self.get_data_snapshot(snapshot_id) or {}

    def list_catalysts(self, include_done: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM catalyst_events"
        if not include_done:
            sql += " WHERE status='pending'"
        sql += " ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, event_date ASC, updated_at DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def save_catalyst(self, data: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
        cid = str(event_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        event_date = str(data.get("event_date") or "").strip()
        if not title or not event_date:
            raise ValueError("催化剂日期和标题不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO catalyst_events
                   (id,event_date,stock_code,stock_name,category,title,impact,verification_note,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   event_date=excluded.event_date,stock_code=excluded.stock_code,stock_name=excluded.stock_name,
                   category=excluded.category,title=excluded.title,impact=excluded.impact,
                   verification_note=excluded.verification_note,status=excluded.status,updated_at=excluded.updated_at""",
                (
                    cid,
                    event_date,
                    str(data.get("stock_code") or "").strip().upper(),
                    str(data.get("stock_name") or "").strip(),
                    str(data.get("category") or "财报/业绩").strip(),
                    title,
                    str(data.get("impact") or "neutral").strip(),
                    str(data.get("verification_note") or "").strip(),
                    str(data.get("status") or "pending").strip(),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM catalyst_events WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else {}

    def delete_catalyst(self, event_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM catalyst_events WHERE id=?", (event_id,))
        return cur.rowcount == 1

    def list_watchlist(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watchlist_positions ORDER BY target_weight_pct DESC, updated_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def save_watchlist_item(self, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("stock_code") or "").strip().upper()
        name = str(data.get("stock_name") or code).strip()
        if not code:
            raise ValueError("观察池股票代码不能为空")
        wid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO watchlist_positions
                   (id,stock_code,stock_name,portfolio_role,target_weight_pct,factor_tag,core_thesis,valuation_zone,invalidation_line,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(stock_code) DO UPDATE SET
                   stock_name=excluded.stock_name,portfolio_role=excluded.portfolio_role,
                   target_weight_pct=excluded.target_weight_pct,factor_tag=excluded.factor_tag,
                   core_thesis=excluded.core_thesis,valuation_zone=excluded.valuation_zone,
                   invalidation_line=excluded.invalidation_line,updated_at=excluded.updated_at""",
                (
                    wid,
                    code,
                    name,
                    str(data.get("portfolio_role") or "观察池").strip(),
                    max(0.0, min(100.0, float(data.get("target_weight_pct") or 0))),
                    str(data.get("factor_tag") or "").strip(),
                    str(data.get("core_thesis") or "").strip(),
                    str(data.get("valuation_zone") or "").strip(),
                    str(data.get("invalidation_line") or "").strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM watchlist_positions WHERE stock_code=?", (code,)).fetchone()
        return dict(row) if row else {}

    def delete_watchlist_item(self, item_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM watchlist_positions WHERE id=? OR stock_code=?", (item_id, item_id))
        return cur.rowcount >= 1

    def save_overview_synthesis(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO overview_syntheses
                   (id,generated_at,profile_id,model_name,user_focus,summary_markdown,context_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    str(data.get("generated_at") or now),
                    str(data.get("profile_id") or ""),
                    str(data.get("model_name") or ""),
                    str(data.get("user_focus") or ""),
                    str(data.get("summary_markdown") or ""),
                    _json_dumps(data.get("context_json") or {}),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM overview_syntheses WHERE id=?", (sid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["context_json"] = _json_loads(res.get("context_json"), {})
        return res

    def list_overview_syntheses(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id,generated_at,profile_id,model_name,user_focus,summary_markdown,created_at FROM overview_syntheses ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_macro_snapshot(self, snapshot_date: str, payload: dict[str, Any]) -> None:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO macro_sentiment_snapshots (snapshot_date, payload_json, updated_at)
                   VALUES (?,?,?) ON CONFLICT(snapshot_date) DO UPDATE SET
                   payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
                (snapshot_date, _json_dumps(payload), now),
            )

    def list_macro_snapshots(self, limit: int = 260) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT snapshot_date, payload_json, updated_at FROM macro_sentiment_snapshots ORDER BY snapshot_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = _json_loads(item.pop("payload_json"), {})
            out.append(item)
        return out

    def list_briefings(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM research_briefings"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY enabled DESC, updated_at DESC"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute(sql).fetchall()]
        for r in rows:
            r["enabled"] = bool(r.get("enabled"))
            r["char_count"] = len(str(r.get("content_text") or ""))
        return rows

    def save_briefing(self, data: dict[str, Any], briefing_id: str | None = None) -> dict[str, Any]:
        bid = str(briefing_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        content = str(data.get("content_text") or "").strip()
        if not title or not content:
            raise ValueError("资料标题和正文内容不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO research_briefings
                   (id,title,category,source,source_date,content_text,original_filename,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   title=excluded.title,category=excluded.category,source=excluded.source,
                   source_date=excluded.source_date,content_text=excluded.content_text,
                   original_filename=excluded.original_filename,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (
                    bid,
                    title[:140],
                    str(data.get("category") or "宏观政策").strip(),
                    str(data.get("source") or "手动投喂").strip(),
                    str(data.get("source_date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()).strip(),
                    content,
                    str(data.get("original_filename") or "").strip(),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (bid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def toggle_briefing(self, briefing_id: str, enabled: bool) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                "UPDATE research_briefings SET enabled=?, updated_at=? WHERE id=?",
                (int(bool(enabled)), now, briefing_id),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (briefing_id,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def delete_briefing(self, briefing_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM research_briefings WHERE id=?", (briefing_id,))
        return cur.rowcount == 1

    def create_full_pipeline_run(self, *, profile_id: str, include_premarket: bool = True) -> dict[str, Any]:
        rid = uuid.uuid4().hex[:12]
        now = utc_now()
        step_total = 3 if include_premarket else 2
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO full_pipeline_runs
                   (id,status,step_index,step_total,stage_label,profile_id,include_premarket,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (rid, "running", 0, step_total, "准备启动全量推演…", profile_id, int(bool(include_premarket)), now, now),
            )
        return self.get_full_pipeline_run(rid) or {}

    def update_full_pipeline_run(self, run_id: str, **values: Any) -> dict[str, Any]:
        allowed = {"status", "step_index", "step_total", "stage_label", "premarket_report_id", "synthesis_id", "warnings_json", "error_message", "finished_at"}
        clean = {k: v for k, v in values.items() if k in allowed}
        clean["updated_at"] = utc_now()
        sql = "UPDATE full_pipeline_runs SET " + ",".join(f"{k}=?" for k in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), run_id])
        return self.get_full_pipeline_run(run_id) or {}

    def get_full_pipeline_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM full_pipeline_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        res["include_premarket"] = bool(res.get("include_premarket"))
        res["warnings"] = _json_loads(res.pop("warnings_json", "[]"), [])
        return res

    def save_snapshot_item(self, snapshot_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.connection() as conn:
            snapshot = conn.execute("SELECT status FROM data_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if not snapshot:
                raise ValueError("数据快照不存在")
            if snapshot["status"] == "sealed":
                raise ValueError("数据快照已封存，不能修改")
            item_id, now = uuid.uuid4().hex, utc_now()
            conn.execute(
                """INSERT INTO data_snapshot_items
                   (id,snapshot_id,requirement_key,data_type,entity_type,entity_id,provider,original_source,
                    request_parameters,fetched_at,data_cutoff,status,is_secondary_calculation,calculation_method,
                    primary_source_verified,validation_warnings,error_message,raw_payload_path,raw_hash,
                    normalized_payload,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item_id, snapshot_id, str(data["requirement_key"]), str(data["data_type"]),
                    str(data["entity_type"]), str(data["entity_id"]), str(data["provider"]),
                    str(data["original_source"]), _json_dumps(data.get("request_parameters")),
                    str(data.get("fetched_at") or ""), str(data.get("data_cutoff") or ""),
                    str(data.get("status") or "missing"), int(bool(data.get("is_secondary_calculation"))),
                    str(data.get("calculation_method") or ""), str(data.get("primary_source_verified") or "否"),
                    _json_dumps(data.get("validation_warnings") or []), str(data.get("error_message") or ""),
                    str(data.get("raw_payload_path") or ""), str(data.get("raw_hash") or ""),
                    _json_dumps(data.get("normalized_payload")), now,
                ),
            )
            row = conn.execute("SELECT * FROM data_snapshot_items WHERE id=?", (item_id,)).fetchone()
        return self._decode_snapshot_item(dict(row))

    @staticmethod
    def _decode_snapshot_item(item: dict[str, Any]) -> dict[str, Any]:
        item["request_parameters"] = _json_loads(item.get("request_parameters"), {})
        item["validation_warnings"] = _json_loads(item.get("validation_warnings"), [])
        item["normalized_payload"] = _json_loads(item.get("normalized_payload"), {})
        item["is_secondary_calculation"] = bool(item.get("is_secondary_calculation"))
        return item

    def get_data_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM data_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            items = conn.execute(
                "SELECT * FROM data_snapshot_items WHERE snapshot_id=? ORDER BY created_at,id",
                (snapshot_id,),
            ).fetchall()
        result = self._row(row)
        if not result:
            return None
        result["subject"] = _json_loads(result.pop("subject_json", None), {})
        result["data_gaps"] = _json_loads(result.pop("data_gaps_json", None), [])
        result["items"] = [self._decode_snapshot_item(dict(item)) for item in items]
        return result

    def seal_data_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        snapshot = self.get_data_snapshot(snapshot_id)
        if not snapshot:
            raise ValueError("数据快照不存在")
        if snapshot["status"] == "sealed":
            return snapshot
        items = snapshot["items"]
        research_data = [item for item in items if not item["requirement_key"].startswith("research.")]
        fully_loaded = [
            item for item in research_data
            if item["status"] == "loaded" and not item.get("validation_warnings")
        ]
        loaded = len(fully_loaded)
        gaps = []
        for item in items:
            warnings = item.get("validation_warnings") or []
            if item["status"] == "loaded" and not warnings:
                continue
            gaps.append({
                "requirement_key": item["requirement_key"],
                "data_type": item["data_type"],
                "status": "partial" if item["status"] == "loaded" else item["status"],
                "error": "；".join(str(value) for value in warnings) if warnings else item["error_message"],
            })
        now = utc_now()
        completeness = loaded / len(research_data) if research_data else 0.0
        with self.connection() as conn:
            conn.execute(
                """UPDATE data_snapshots SET status='sealed',completeness=?,item_count=?,loaded_count=?,
                   data_gaps_json=?,sealed_at=? WHERE id=?""",
                (completeness, len(items), loaded, _json_dumps(gaps), now, snapshot_id),
            )
        return self.get_data_snapshot(snapshot_id) or {}

    def list_catalysts(self, include_done: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM catalyst_events"
        if not include_done:
            sql += " WHERE status='pending'"
        sql += " ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, event_date ASC, updated_at DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def save_catalyst(self, data: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
        cid = str(event_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        event_date = str(data.get("event_date") or "").strip()
        if not title or not event_date:
            raise ValueError("催化剂日期和标题不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO catalyst_events
                   (id,event_date,stock_code,stock_name,category,title,impact,verification_note,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   event_date=excluded.event_date,stock_code=excluded.stock_code,stock_name=excluded.stock_name,
                   category=excluded.category,title=excluded.title,impact=excluded.impact,
                   verification_note=excluded.verification_note,status=excluded.status,updated_at=excluded.updated_at""",
                (
                    cid,
                    event_date,
                    str(data.get("stock_code") or "").strip().upper(),
                    str(data.get("stock_name") or "").strip(),
                    str(data.get("category") or "财报/业绩").strip(),
                    title,
                    str(data.get("impact") or "neutral").strip(),
                    str(data.get("verification_note") or "").strip(),
                    str(data.get("status") or "pending").strip(),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM catalyst_events WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else {}

    def delete_catalyst(self, event_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM catalyst_events WHERE id=?", (event_id,))
        return cur.rowcount == 1

    def list_watchlist(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watchlist_positions ORDER BY target_weight_pct DESC, updated_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def save_watchlist_item(self, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("stock_code") or "").strip().upper()
        name = str(data.get("stock_name") or code).strip()
        if not code:
            raise ValueError("观察池股票代码不能为空")
        wid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO watchlist_positions
                   (id,stock_code,stock_name,portfolio_role,target_weight_pct,factor_tag,core_thesis,valuation_zone,invalidation_line,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(stock_code) DO UPDATE SET
                   stock_name=excluded.stock_name,portfolio_role=excluded.portfolio_role,
                   target_weight_pct=excluded.target_weight_pct,factor_tag=excluded.factor_tag,
                   core_thesis=excluded.core_thesis,valuation_zone=excluded.valuation_zone,
                   invalidation_line=excluded.invalidation_line,updated_at=excluded.updated_at""",
                (
                    wid,
                    code,
                    name,
                    str(data.get("portfolio_role") or "观察池").strip(),
                    max(0.0, min(100.0, float(data.get("target_weight_pct") or 0))),
                    str(data.get("factor_tag") or "").strip(),
                    str(data.get("core_thesis") or "").strip(),
                    str(data.get("valuation_zone") or "").strip(),
                    str(data.get("invalidation_line") or "").strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM watchlist_positions WHERE stock_code=?", (code,)).fetchone()
        return dict(row) if row else {}

    def delete_watchlist_item(self, item_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM watchlist_positions WHERE id=? OR stock_code=?", (item_id, item_id))
        return cur.rowcount >= 1

    def save_overview_synthesis(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO overview_syntheses
                   (id,generated_at,profile_id,model_name,user_focus,summary_markdown,context_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    str(data.get("generated_at") or now),
                    str(data.get("profile_id") or ""),
                    str(data.get("model_name") or ""),
                    str(data.get("user_focus") or ""),
                    str(data.get("summary_markdown") or ""),
                    _json_dumps(data.get("context_json") or {}),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM overview_syntheses WHERE id=?", (sid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["context_json"] = _json_loads(res.get("context_json"), {})
        return res

    def list_overview_syntheses(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id,generated_at,profile_id,model_name,user_focus,summary_markdown,created_at FROM overview_syntheses ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_macro_snapshot(self, snapshot_date: str, payload: dict[str, Any]) -> None:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO macro_sentiment_snapshots (snapshot_date, payload_json, updated_at)
                   VALUES (?,?,?) ON CONFLICT(snapshot_date) DO UPDATE SET
                   payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
                (snapshot_date, _json_dumps(payload), now),
            )

    def list_macro_snapshots(self, limit: int = 260) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT snapshot_date, payload_json, updated_at FROM macro_sentiment_snapshots ORDER BY snapshot_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = _json_loads(item.pop("payload_json"), {})
            out.append(item)
        return out

    def list_briefings(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM research_briefings"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY enabled DESC, updated_at DESC"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute(sql).fetchall()]
        for r in rows:
            r["enabled"] = bool(r.get("enabled"))
            r["char_count"] = len(str(r.get("content_text") or ""))
        return rows

    def save_briefing(self, data: dict[str, Any], briefing_id: str | None = None) -> dict[str, Any]:
        bid = str(briefing_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        content = str(data.get("content_text") or "").strip()
        if not title or not content:
            raise ValueError("资料标题和正文内容不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO research_briefings
                   (id,title,category,source,source_date,content_text,original_filename,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   title=excluded.title,category=excluded.category,source=excluded.source,
                   source_date=excluded.source_date,content_text=excluded.content_text,
                   original_filename=excluded.original_filename,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (
                    bid,
                    title[:140],
                    str(data.get("category") or "宏观政策").strip(),
                    str(data.get("source") or "手动投喂").strip(),
                    str(data.get("source_date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()).strip(),
                    content,
                    str(data.get("original_filename") or "").strip(),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (bid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def toggle_briefing(self, briefing_id: str, enabled: bool) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                "UPDATE research_briefings SET enabled=?, updated_at=? WHERE id=?",
                (int(bool(enabled)), now, briefing_id),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (briefing_id,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def delete_briefing(self, briefing_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM research_briefings WHERE id=?", (briefing_id,))
        return cur.rowcount == 1

    def create_full_pipeline_run(self, *, profile_id: str, include_premarket: bool = True) -> dict[str, Any]:
        rid = uuid.uuid4().hex[:12]
        now = utc_now()
        step_total = 3 if include_premarket else 2
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO full_pipeline_runs
                   (id,status,step_index,step_total,stage_label,profile_id,include_premarket,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (rid, "running", 0, step_total, "准备启动全量推演…", profile_id, int(bool(include_premarket)), now, now),
            )
        return self.get_full_pipeline_run(rid) or {}

    def update_full_pipeline_run(self, run_id: str, **values: Any) -> dict[str, Any]:
        allowed = {"status", "step_index", "step_total", "stage_label", "premarket_report_id", "synthesis_id", "warnings_json", "error_message", "finished_at"}
        clean = {k: v for k, v in values.items() if k in allowed}
        clean["updated_at"] = utc_now()
        sql = "UPDATE full_pipeline_runs SET " + ",".join(f"{k}=?" for k in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), run_id])
        return self.get_full_pipeline_run(run_id) or {}

    def get_full_pipeline_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM full_pipeline_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        res["include_premarket"] = bool(res.get("include_premarket"))
        res["warnings"] = _json_loads(res.pop("warnings_json", "[]"), [])
        return res
