from __future__ import annotations

import json
from pathlib import Path

from advisor.web.db import ResearchDatabase
from advisor.web.jobs import DataJobManager
from advisor.web.llm import ChatService, build_research_context
from advisor.web.secrets import MemorySecretStore
from advisor.web.server import AdvisorWebApp


class FakeLLM:
    def complete(self, profile, api_key, messages, **kwargs):
        assert api_key == "secret-key"
        assert "当前有效研究观点" in messages[0]["content"]
        return "这是基于报告和观点的研究回答。", {"input_tokens": 10, "output_tokens": 8}


def make_root(tmp_path: Path) -> Path:
    root = tmp_path
    (root / "reports" / "daily").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "research_prompt.md").write_text("固定研究规则", encoding="utf-8")
    (root / "reports" / "daily" / "2026-06-22.md").write_text("# A股盘前报告\n\n## 结论\n成长占优。", encoding="utf-8")
    (root / "reports" / "daily" / "2026-06-22.json").write_text(json.dumps({"date": "2026-06-22", "analysis_mode": "real", "data_as_of": "2026-06-18"}), encoding="utf-8")
    return root


def test_report_and_idea_persistence(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    result = db.sync_reports(root)
    assert result["imported"] == 1
    report = db.get_report(db.list_reports()[0]["id"])
    assert report and "成长占优" in report["markdown_content"]
    idea = db.save_idea({"title": "半导体观点", "content": "短期过热，中期趋势仍在", "tags": ["半导体"], "conviction": 4, "time_horizon": "中期"})
    assert idea["tags"] == ["半导体"]
    assert "短期过热" in build_research_context(db, root)


def test_report_generated_at_and_report_profile_setting(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.sync_reports(root)

    report = db.list_reports()[0]
    assert report["generated_at"]
    db.set_setting("report_profile_id", "deepseek")
    assert db.get_setting("report_profile_id") == "deepseek"


def test_chat_uses_selected_profile_and_saves_history(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.sync_reports(root)
    secrets = MemorySecretStore(); secrets.set("openai", "secret-key")
    service = ChatService(db, secrets, root, FakeLLM())
    result = service.send("请验证我的半导体观点", "openai")
    messages = db.list_messages(result["conversation_id"])
    assert [x["role"] for x in messages] == ["user", "assistant"]
    assert messages[-1]["content"].startswith("这是基于")


def test_model_profile_never_contains_api_key(tmp_path):
    db = ResearchDatabase(tmp_path / "web.sqlite3")
    profile = db.save_profile({"id": "custom", "name": "自定义", "provider_type": "custom", "base_url": "https://example.com/v1", "model": "my-model", "api_style": "openai_chat"})
    assert "api_key" not in profile


def test_model_profile_persists_context_output_and_timeout(tmp_path):
    db = ResearchDatabase(tmp_path / "web.sqlite3")

    profile = db.save_profile({
        "id": "glm52",
        "name": "GLM5.2",
        "provider_type": "zhipu",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-5.2",
        "api_style": "openai_chat",
        "context_tokens": 1_000_000,
        "output_char_budget": 50_000,
        "max_tokens": 128000,
        "timeout": 600,
    })

    assert profile["context_tokens"] == 1_000_000
    assert profile["output_char_budget"] == 50_000
    assert profile["max_tokens"] == 128000
    assert profile["timeout"] == 600


class FakeEastmoneyConnector:
    def __init__(self):
        self.queries = []

    def finance_data(self, query):
        self.queries.append(query)
        return {"ok": True}


def test_industry_batches_cover_55_industries_five_at_a_time(tmp_path):
    project_root = Path(__file__).resolve().parents[1]
    db = ResearchDatabase(tmp_path / "web.sqlite3")
    manager = DataJobManager(project_root, db, MemorySecretStore())
    connector = FakeEastmoneyConnector()

    requested = []
    for batch in range(11):
        payload = manager._fetch_batch(connector, "industry", batch)
        assert 1 <= len(payload["requested"]) <= 5
        requested.extend(payload["requested"])

    assert len(requested) == 55
    assert len(set(requested)) == 55
    assert len(connector.queries) == 11


def test_frontend_wires_data_source_and_background_job_controls():
    project_root = Path(__file__).resolve().parents[1]
    script = (project_root / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert "/api/datasources/eastmoney/key" in script
    assert "/api/jobs/start" in script
    assert "/cancel" in script
    assert "setInterval" in script
    assert "window_start" in script
    assert "stale" in script
    assert 'id="run-premarket"' in (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="run-indexes"' in (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert "startJob(\"indexes\")" in script
    assert "premarket" in script


def test_frontend_premarket_merged_into_overview_with_distinct_controls():
    project_root = Path(__file__).resolve().parents[1]
    html = (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    script = (project_root / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert 'data-view="reports"' not in html
    assert "智能补拉 19 批" in html
    assert "一键全量推演" in html
    assert 'id="run-premarket"' in html
    assert 'id="ov-refresh-mode"' in html
    assert "refresh_mode" in script


def test_frontend_uses_jiaoyan_research_brand():
    project_root = Path(__file__).resolve().parents[1]
    html = (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")

    assert "<title>椒盐研究 · A股研究工作台</title>" in html
    assert "<strong>椒盐研究</strong>" in html
    assert "澄明研究" not in html


def test_bootstrap_exposes_independent_report_profile(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    app = AdvisorWebApp(root, db=db, secrets=MemorySecretStore())
    db.set_setting("report_profile_id", "deepseek")

    assert app.bootstrap()["settings"]["report_profile_id"] == "deepseek"


def test_web_app_requires_real_model_credentials(tmp_path):
    import pytest
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    app = AdvisorWebApp(root, db=db, secrets=MemorySecretStore())
    assert app.llm_client.logger is not None
    with pytest.raises(ValueError, match="API Key"):
        app.chat.send("分析机器人产业链", "openai")
    assert db.list_conversations() == []


def test_server_wires_report_generate_and_delete_routes():
    from advisor.web.routes import list_registered_routes

    routes = list_registered_routes()
    assert "/api/reports/generate" in routes["POST"]["exact"]
    assert r"/api/reports/(\d+)" in routes["GET"]["patterns"]
    assert r"/api/reports/(\d+)" in routes["DELETE"]["patterns"]
    assert hasattr(AdvisorWebApp, "start_and_wait_research_run")


def test_frontend_wires_report_generation_and_deletion():
    project_root = Path(__file__).resolve().parents[1]
    html = (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    script = (project_root / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert 'id="ov-profile"' in html
    assert 'id="ov-synthesize"' in html
    assert 'id="ov-legacy-report-history"' in html
    assert 'id="delete-report"' in html
    assert "/api/overview/full-run" in script
    assert "method:'DELETE'" in script
    assert "Asia/Shanghai" in script
    assert "formatReportTime" in script


def test_web_wires_fresh_research_runs_and_visible_collection_progress():
    from advisor.web.routes import list_registered_routes

    project_root = Path(__file__).resolve().parents[1]
    html = (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    script = (project_root / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    routes = list_registered_routes()

    assert "/api/research-runs" in routes["GET"]["exact"]
    assert "/api/research-runs" in routes["POST"]["exact"]
    assert r"/api/research-runs/([a-f0-9]+)" in routes["GET"]["patterns"]
    assert hasattr(AdvisorWebApp, "start_research_run")
    assert "/api/research-runs" in script
    assert "pollResearchRun" in script
    assert "progress_completed" in script
    assert 'id="generate-stock-report"' in html
    assert 'id="generate-industry-report"' in html
    assert 'id="ov-synthesize"' in html
