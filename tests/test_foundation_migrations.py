from __future__ import annotations

import sqlite3

from advisor.web.db import ResearchDatabase


EXPECTED_TABLES = {
    "schema_migrations",
    "industry_chain_reports",
    "industry_chain_nodes",
    "industry_chain_chat_sessions",
    "industry_chain_chat_messages",
    "stock_deep_dive_reports",
    "trade_records",
    "trade_record_updates",
    "trade_attributions",
    "prompt_logs",
    "import_batches",
    "imported_trade_rows",
    "portfolio_snapshots",
    "portfolio_positions",
    "trade_price_paths",
    "trade_chart_annotations",
    "research_runs",
    "data_snapshots",
    "data_snapshot_items",
}


def test_foundation_migration_creates_required_tables(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")

    with db.connection() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}

    assert EXPECTED_TABLES <= tables
    assert "idx_trade_records_stock_date" in indexes
    assert "idx_prompt_logs_module_created" in indexes


def test_foundation_migration_is_idempotent_and_preserves_existing_rows(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    db.save_idea({"title": "原观点", "content": "保留", "tags": []})

    db.initialize()
    db.initialize()

    assert len(db.list_ideas()) == 1
    with db.connection() as conn:
        migrations = conn.execute("SELECT version,name FROM schema_migrations ORDER BY version").fetchall()
    assert [(row["version"], row["name"]) for row in migrations] == [
        (1, "research_platform_foundation"),
        (2, "unified_information_collection_pipeline"),
        (3, "persistent_research_sessions"),
        (4, "stock_long_term_memory"),
    ]


def test_trade_action_constraint_rejects_unknown_value(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")

    with db.connection() as conn:
        try:
            conn.execute(
                """INSERT INTO trade_records
                   (id,trade_date,stock_code,stock_name,action,price,quantity,amount,created_at,updated_at)
                   VALUES ('t1','2026-06-22','300308.SZ','中际旭创','unknown',1,1,1,'now','now')"""
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("unknown action should violate CHECK constraint")
