from __future__ import annotations

from advisor.repositories.prompt_log_repository import PromptLogRepository
from advisor.repositories.schema_repository import SchemaRepository
from advisor.web.db import ResearchDatabase


def test_prompt_log_repository_round_trip(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    repo = PromptLogRepository(db)

    item = repo.create(
        {
            "module_name": "test",
            "prompt_version": "1.0.0",
            "provider": "mock",
            "model_name": "mock",
            "input_hash": "abc",
            "input_summary": "摘要",
            "prompt_text": "提示",
            "response_text": "响应",
            "token_usage": {"input_tokens": 0, "output_tokens": 0},
            "response_format": "markdown",
            "status": "mock_completed",
        }
    )

    loaded = repo.get(item["id"])
    assert loaded and loaded["status"] == "mock_completed"
    assert loaded["token_usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert repo.list_recent(1)[0]["id"] == item["id"]


def test_schema_repository_reports_applied_migration_and_indexes(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    repo = SchemaRepository(db)

    migrations = repo.applied_migrations()
    assert [(item["version"], item["name"]) for item in migrations] == [
        (1, "research_platform_foundation"),
        (2, "unified_information_collection_pipeline"),
        (3, "persistent_research_sessions"),
        (4, "stock_long_term_memory"),
    ]
    assert "trade_records" in repo.tables()
    assert "idx_prompt_logs_module_created" in repo.indexes()
    assert "idx_snapshot_items_snapshot_status" in repo.indexes()
