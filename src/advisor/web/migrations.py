from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


FOUNDATION_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS industry_chain_reports (
        id TEXT PRIMARY KEY, chain_name TEXT NOT NULL, report_date TEXT NOT NULL,
        report_title TEXT NOT NULL, report_markdown TEXT NOT NULL, report_json TEXT NOT NULL DEFAULT '{}',
        input_data_snapshot TEXT NOT NULL DEFAULT '{}', source_list TEXT NOT NULL DEFAULT '[]',
        model_name TEXT NOT NULL, prompt_version TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS industry_chain_nodes (
        id TEXT PRIMARY KEY, chain_report_id TEXT NOT NULL REFERENCES industry_chain_reports(id) ON DELETE CASCADE,
        chain_name TEXT NOT NULL,
        node_type TEXT NOT NULL CHECK(node_type IN ('upstream','midstream','downstream','equipment','material','application','customer','competitor','risk')),
        node_name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', related_industries TEXT NOT NULL DEFAULT '[]',
        related_stocks TEXT NOT NULL DEFAULT '[]', key_metrics TEXT NOT NULL DEFAULT '{}', risk_factors TEXT NOT NULL DEFAULT '[]',
        source_list TEXT NOT NULL DEFAULT '[]', confidence TEXT NOT NULL DEFAULT 'low' CHECK(confidence IN ('high','medium','low'))
    )""",
    """CREATE TABLE IF NOT EXISTS industry_chain_chat_sessions (
        id TEXT PRIMARY KEY, chain_report_id TEXT NOT NULL REFERENCES industry_chain_reports(id) ON DELETE CASCADE,
        chain_name TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS industry_chain_chat_messages (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES industry_chain_chat_sessions(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK(role IN ('user','assistant','system')), message TEXT NOT NULL,
        referenced_sources TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS stock_deep_dive_reports (
        id TEXT PRIMARY KEY, stock_code TEXT NOT NULL, stock_name TEXT NOT NULL, report_date TEXT NOT NULL,
        report_markdown TEXT NOT NULL, report_json TEXT NOT NULL DEFAULT '{}', financial_snapshot TEXT NOT NULL DEFAULT '{}',
        business_snapshot TEXT NOT NULL DEFAULT '{}', news_snapshot TEXT NOT NULL DEFAULT '{}', technical_snapshot TEXT NOT NULL DEFAULT '{}',
        source_list TEXT NOT NULL DEFAULT '[]', model_name TEXT NOT NULL, prompt_version TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS import_batches (
        id TEXT PRIMARY KEY, source_type TEXT NOT NULL, broker_name TEXT, file_name TEXT NOT NULL, file_hash TEXT NOT NULL,
        import_date TEXT NOT NULL, imported_by TEXT, status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','confirmed','rejected','partially_confirmed','rolled_back')),
        total_rows INTEGER NOT NULL DEFAULT 0, parsed_rows INTEGER NOT NULL DEFAULT 0, confirmed_rows INTEGER NOT NULL DEFAULT 0,
        rejected_rows INTEGER NOT NULL DEFAULT 0, error_rows INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trade_records (
        id TEXT PRIMARY KEY, trade_date TEXT NOT NULL, trade_time TEXT, stock_code TEXT NOT NULL, stock_name TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('buy','sell','add','reduce','stop_loss','take_profit','rebalance','dividend','bonus_share','rights_issue','ipo_subscribe','ipo_allocation','other')),
        price REAL NOT NULL DEFAULT 0, quantity REAL NOT NULL DEFAULT 0, amount REAL NOT NULL DEFAULT 0,
        fee REAL NOT NULL DEFAULT 0, tax REAL NOT NULL DEFAULT 0, commission REAL NOT NULL DEFAULT 0, transfer_fee REAL NOT NULL DEFAULT 0,
        account_total_value REAL, position_before REAL, position_after REAL, cash_after REAL, industry TEXT,
        strategy_type TEXT, trade_reason TEXT NOT NULL DEFAULT '', thesis TEXT NOT NULL DEFAULT '', expected_holding_period TEXT,
        expected_upside REAL, max_acceptable_loss REAL, stop_loss_condition TEXT, take_profit_condition TEXT, invalidation_condition TEXT,
        market_regime_at_trade TEXT, industry_regime_at_trade TEXT, stock_technical_state_at_trade TEXT,
        fundamental_reason TEXT, news_reason TEXT, technical_reason TEXT, risk_points TEXT NOT NULL DEFAULT '[]',
        confidence_level TEXT CHECK(confidence_level IS NULL OR confidence_level IN ('high','medium','low')),
        is_planned_trade INTEGER NOT NULL DEFAULT 0 CHECK(is_planned_trade IN (0,1)), related_report_id TEXT,
        source_type TEXT NOT NULL DEFAULT 'manual' CHECK(source_type IN ('manual','broker_excel','broker_csv','broker_image','ths_export','other')),
        import_batch_id TEXT REFERENCES import_batches(id) ON DELETE SET NULL, imported_row_id TEXT,
        is_imported INTEGER NOT NULL DEFAULT 0 CHECK(is_imported IN (0,1)), original_source_file TEXT,
        data_confidence REAL, user_confirmed INTEGER NOT NULL DEFAULT 1 CHECK(user_confirmed IN (0,1)),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trade_record_updates (
        id TEXT PRIMARY KEY, trade_record_id TEXT NOT NULL REFERENCES trade_records(id) ON DELETE RESTRICT,
        changed_fields TEXT NOT NULL DEFAULT '[]', old_values_json TEXT NOT NULL DEFAULT '{}', new_values_json TEXT NOT NULL DEFAULT '{}',
        update_reason TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trade_attributions (
        id TEXT PRIMARY KEY, trade_record_id TEXT NOT NULL REFERENCES trade_records(id) ON DELETE RESTRICT, review_date TEXT NOT NULL,
        current_price REAL, realized_pnl REAL, unrealized_pnl REAL, pnl_pct REAL, holding_days INTEGER,
        max_favorable_excursion REAL, max_adverse_excursion REAL, benchmark_return REAL, industry_return REAL,
        excess_return_vs_benchmark REAL, excess_return_vs_industry REAL, attribution_market_beta REAL,
        attribution_industry_beta REAL, attribution_stock_alpha REAL, attribution_position_sizing REAL,
        attribution_timing REAL, attribution_luck_or_unclassified REAL, plan_followed INTEGER CHECK(plan_followed IN (0,1)),
        violated_rules TEXT NOT NULL DEFAULT '[]', review_conclusion TEXT, next_action_suggestion TEXT,
        price_path_analyzed INTEGER NOT NULL DEFAULT 0 CHECK(price_path_analyzed IN (0,1)),
        possible_chasing INTEGER NOT NULL DEFAULT 0 CHECK(possible_chasing IN (0,1)),
        possible_early_exit INTEGER NOT NULL DEFAULT 0 CHECK(possible_early_exit IN (0,1)),
        plan_violation INTEGER NOT NULL DEFAULT 0 CHECK(plan_violation IN (0,1)),
        stop_loss_violation INTEGER NOT NULL DEFAULT 0 CHECK(stop_loss_violation IN (0,1)),
        over_concentration_at_trade INTEGER NOT NULL DEFAULT 0 CHECK(over_concentration_at_trade IN (0,1)),
        benchmark_comparison_json TEXT NOT NULL DEFAULT '{}', industry_comparison_json TEXT NOT NULL DEFAULT '{}',
        chart_snapshot_path TEXT, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS imported_trade_rows (
        id TEXT PRIMARY KEY, import_batch_id TEXT NOT NULL REFERENCES import_batches(id) ON DELETE RESTRICT,
        raw_row_json TEXT NOT NULL, parsed_trade_date TEXT, parsed_trade_time TEXT, parsed_stock_code TEXT, parsed_stock_name TEXT,
        parsed_action TEXT, parsed_price REAL, parsed_quantity REAL, parsed_amount REAL, parsed_fee REAL, parsed_tax REAL,
        parsed_commission REAL, parsed_transfer_fee REAL, parsed_settlement_amount REAL, parsed_market TEXT,
        parse_confidence REAL, validation_status TEXT NOT NULL DEFAULT 'pending'
            CHECK(validation_status IN ('pending','valid','invalid','duplicate','needs_review')),
        validation_errors TEXT NOT NULL DEFAULT '[]', matched_trade_record_id TEXT REFERENCES trade_records(id) ON DELETE SET NULL,
        source_hash TEXT, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS portfolio_snapshots (
        id TEXT PRIMARY KEY, snapshot_date TEXT NOT NULL, snapshot_time TEXT, source_type TEXT NOT NULL, broker_name TEXT,
        account_total_value REAL, cash REAL, market_value REAL, total_pnl REAL, total_pnl_pct REAL,
        import_batch_id TEXT REFERENCES import_batches(id) ON DELETE SET NULL, notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS portfolio_positions (
        id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES portfolio_snapshots(id) ON DELETE CASCADE,
        stock_code TEXT NOT NULL, stock_name TEXT NOT NULL, industry TEXT, quantity REAL NOT NULL DEFAULT 0,
        available_quantity REAL, cost_price REAL, current_price REAL, market_value REAL, unrealized_pnl REAL,
        unrealized_pnl_pct REAL, position_weight REAL, holding_days_estimated INTEGER, matched_trade_count INTEGER NOT NULL DEFAULT 0,
        has_missing_trade_history INTEGER NOT NULL DEFAULT 0 CHECK(has_missing_trade_history IN (0,1)), created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trade_price_paths (
        id TEXT PRIMARY KEY, trade_record_id TEXT NOT NULL REFERENCES trade_records(id) ON DELETE CASCADE,
        stock_code TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL, benchmark_code TEXT,
        industry_index_code TEXT, price_data_json TEXT NOT NULL DEFAULT '[]', benchmark_data_json TEXT NOT NULL DEFAULT '[]',
        industry_data_json TEXT NOT NULL DEFAULT '[]', indicators_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trade_chart_annotations (
        id TEXT PRIMARY KEY, trade_record_id TEXT NOT NULL REFERENCES trade_records(id) ON DELETE CASCADE,
        stock_code TEXT NOT NULL, annotation_date TEXT NOT NULL,
        annotation_type TEXT NOT NULL CHECK(annotation_type IN ('buy','sell','add','reduce','stop_loss','take_profit','max_favorable','max_adverse','cost_line','invalidation')),
        price REAL, quantity REAL, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS prompt_logs (
        id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, module_name TEXT NOT NULL, prompt_version TEXT NOT NULL,
        provider TEXT NOT NULL, model_name TEXT NOT NULL, input_hash TEXT NOT NULL, input_summary TEXT NOT NULL,
        prompt_text TEXT NOT NULL, response_text TEXT NOT NULL DEFAULT '', token_usage TEXT NOT NULL DEFAULT '{}',
        response_format TEXT NOT NULL CHECK(response_format IN ('markdown','json')), status TEXT NOT NULL,
        error_message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chain_reports_name_date ON industry_chain_reports(chain_name,report_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_chain_nodes_report_type ON industry_chain_nodes(chain_report_id,node_type)",
    "CREATE INDEX IF NOT EXISTS idx_stock_reports_code_date ON stock_deep_dive_reports(stock_code,report_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_trade_records_stock_date ON trade_records(stock_code,trade_date DESC,trade_time DESC)",
    "CREATE INDEX IF NOT EXISTS idx_trade_records_industry_strategy ON trade_records(industry,strategy_type)",
    "CREATE INDEX IF NOT EXISTS idx_trade_records_import_batch ON trade_records(import_batch_id)",
    "CREATE INDEX IF NOT EXISTS idx_trade_attributions_trade_date ON trade_attributions(trade_record_id,review_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_import_batches_hash_status ON import_batches(file_hash,status)",
    "CREATE INDEX IF NOT EXISTS idx_imported_rows_batch_status ON imported_trade_rows(import_batch_id,validation_status)",
    "CREATE INDEX IF NOT EXISTS idx_positions_snapshot_stock ON portfolio_positions(snapshot_id,stock_code)",
    "CREATE INDEX IF NOT EXISTS idx_price_paths_trade ON trade_price_paths(trade_record_id,start_date,end_date)",
    "CREATE INDEX IF NOT EXISTS idx_prompt_logs_module_created ON prompt_logs(module_name,created_at DESC)",
)


COLLECTION_PIPELINE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS research_runs (
        id TEXT PRIMARY KEY, module TEXT NOT NULL CHECK(module IN ('stock','industry','premarket')),
        subject_json TEXT NOT NULL DEFAULT '{}', request_json TEXT NOT NULL DEFAULT '{}',
        profile_id TEXT, model_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'queued',
        stage TEXT NOT NULL DEFAULT 'queued', progress_total INTEGER NOT NULL DEFAULT 0,
        progress_completed INTEGER NOT NULL DEFAULT 0, snapshot_id TEXT, report_id TEXT,
        error_message TEXT NOT NULL DEFAULT '', errors_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS data_snapshots (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE REFERENCES research_runs(id) ON DELETE RESTRICT,
        module TEXT NOT NULL CHECK(module IN ('stock','industry','premarket')),
        subject_json TEXT NOT NULL DEFAULT '{}', analysis_cutoff TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'collecting' CHECK(status IN ('collecting','sealed')),
        completeness REAL NOT NULL DEFAULT 0, item_count INTEGER NOT NULL DEFAULT 0,
        loaded_count INTEGER NOT NULL DEFAULT 0, data_gaps_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, sealed_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS data_snapshot_items (
        id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES data_snapshots(id) ON DELETE RESTRICT,
        requirement_key TEXT NOT NULL, data_type TEXT NOT NULL, entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL, provider TEXT NOT NULL, original_source TEXT NOT NULL,
        request_parameters TEXT NOT NULL DEFAULT '{}', fetched_at TEXT NOT NULL DEFAULT '',
        data_cutoff TEXT NOT NULL DEFAULT '', status TEXT NOT NULL
            CHECK(status IN ('loaded','missing','error','invalid')),
        is_secondary_calculation INTEGER NOT NULL DEFAULT 0 CHECK(is_secondary_calculation IN (0,1)),
        calculation_method TEXT NOT NULL DEFAULT '', primary_source_verified TEXT NOT NULL DEFAULT '否'
            CHECK(primary_source_verified IN ('是','否','不适用')),
        validation_warnings TEXT NOT NULL DEFAULT '[]', error_message TEXT NOT NULL DEFAULT '',
        raw_payload_path TEXT NOT NULL DEFAULT '', raw_hash TEXT NOT NULL DEFAULT '',
        normalized_payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        UNIQUE(snapshot_id, requirement_key)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_research_runs_updated ON research_runs(updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_snapshot_items_snapshot_status ON data_snapshot_items(snapshot_id,status)",
    "ALTER TABLE reports ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE stock_deep_dive_reports ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE industry_chain_reports ADD COLUMN snapshot_id TEXT",
)


RESEARCH_SESSION_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS research_sessions (
        id TEXT PRIMARY KEY, module TEXT NOT NULL, subject TEXT NOT NULL, title TEXT NOT NULL,
        conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id), questions_json TEXT NOT NULL DEFAULT '[]',
        next_question INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS research_session_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES research_sessions(id),
        report_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, report_markdown TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
)

MIGRATIONS = (
    Migration(1, "research_platform_foundation", FOUNDATION_STATEMENTS),
    Migration(2, "unified_information_collection_pipeline", COLLECTION_PIPELINE_STATEMENTS),
    Migration(3, "persistent_research_sessions", RESEARCH_SESSION_STATEMENTS),
    Migration(4, "stock_long_term_memory", (
        "ALTER TABLE research_sessions ADD COLUMN canonical_id TEXT REFERENCES research_sessions(id)",
        """CREATE TABLE research_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES research_sessions(id),
            assistant_message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id),
            body_json TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL)""",
        "CREATE INDEX idx_memory_session ON research_memories(session_id,id DESC)",
    )),
)


def run_migrations(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, applied_at TEXT NOT NULL
        )"""
    )
    applied = {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        for statement in migration.statements:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_migrations (version,name,applied_at) VALUES (?,?,?)",
            (migration.version, migration.name, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
