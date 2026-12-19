from datetime import date
from pathlib import Path

from advisor.analysis.final_advisor import AdvisorEngine
from advisor.reports.json_renderer import render_json
from advisor.reports.markdown_renderer import render_markdown
from advisor.analysis.prompt_policy import validate_research_prompt


ROOT = Path(__file__).parents[1]


def test_full_mock_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("ADVISOR_DATA_MODE", "mock")
    report = AdvisorEngine(ROOT).build(date(2026, 6, 22))
    md = render_markdown(report, tmp_path / "daily.md")
    js = render_json(report, tmp_path / "daily.json")
    assert report.industry_ranking
    assert report.stock_analysis
    assert report.analysis_mode == "mock"
    assert "情景推演" in report.scenario_note
    assert (ROOT / "data_cache" / "processed" / "industry_ranking_2026-06-22.csv").exists()
    assert "行业轮换排名" in md.read_text(encoding="utf-8")
    assert '"market_regime"' in js.read_text(encoding="utf-8")


def test_research_prompt_contains_mandatory_modules():
    assert validate_research_prompt(ROOT / "config" / "research_prompt.md") == []
