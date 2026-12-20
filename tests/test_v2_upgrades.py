from __future__ import annotations

from pathlib import Path

from advisor.web.fundamental_skill import FundamentalSkillRuntime
from advisor.web.stock_deep_dive import normalize_stock_code


ROOT = Path(__file__).resolve().parents[1]


def test_normalize_stock_code_supports_hk_and_a_share():
    assert normalize_stock_code("02509.HK") == "02509.HK"
    assert normalize_stock_code("2509.hk") == "02509.HK"
    assert normalize_stock_code("HK02509") == "02509.HK"
    assert normalize_stock_code("hk700") == "00700.HK"
    assert normalize_stock_code("02509") == "02509.HK"
    assert normalize_stock_code("300308") == "300308.SZ"
    assert normalize_stock_code("600563") == "600563.SH"


def test_v2_fundamental_skill_bundle_contains_upgraded_framework_and_hk_connector():
    runtime = FundamentalSkillRuntime(ROOT / "skills" / "enterprise-fundamental-research-skill")
    hk_bundle = runtime.build_bundle(
        research_mode="unified",
        stock_name="荃信生物-B",
        evidence_text="18A 创新药 自免单抗 港股",
        focus="市场空间上限与 rNPV",
        market="hk",
    )
    assert "data_connectors/港美股数据源-global-stock-data.md" in hk_bundle.loaded_files
    for keyword in ("TAM", "SAM", "SOM", "真利润", "真实净现金", "rNPV", "筹码", "催化剂日历", "组合角色"):
        assert keyword in hk_bundle.content


def test_server_fixes_and_lightweight_pipeline_route(tmp_path):
    from advisor.web.db import ResearchDatabase
    from advisor.web.routes import dispatch_route, list_registered_routes
    from advisor.web.secrets import MemorySecretStore
    from advisor.web.server import AdvisorWebApp

    routes = list_registered_routes()
    assert "/api/pipeline" in routes["GET"]["exact"]
    assert "/api/research-sessions" in routes["GET"]["exact"]
    assert "/api/research-sessions" in routes["POST"]["exact"]

    app = AdvisorWebApp(tmp_path, db=ResearchDatabase(tmp_path / "advisor.sqlite3"), secrets=MemorySecretStore())
    status, payload = dispatch_route("GET", "/api/pipeline", app=app)
    assert status == 200
    assert "pipeline" in payload and "datasources" in payload and "research_runs" in payload

    status, profile = dispatch_route(
        "POST",
        "/api/profiles",
        app=app,
        body={
            "id": "local-codex-check",
            "name": "Local Codex",
            "provider_type": "codex_cli",
            "api_style": "codex_cli",
            "base_url": "",
            "model": "",
        },
    )
    assert status == 201
    assert profile["key_present"] is False


def test_frontend_etf_style_and_bug_fixes():
    html = (ROOT / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "src" / "advisor" / "web" / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")

    assert 'rel="icon"' in html
    assert 'id="topbar-pipeline-pill"' in html
    assert 'id="copy-report"' in html
    assert 'id="copy-stock-report"' in html
    assert 'id="copy-industry-report"' in html
    assert 'id="stock-search"' in html
    assert 'id="industry-search"' in html
    assert "0 / 11" in html

    assert "--bg: #f3f5f9;" in css
    assert "--primary: #2563eb;" in css
    assert "#7c1d1c" in css
    assert ".table-wrap" in css

    assert 'api("/api/pipeline")' in js
    assert "function newProfile()" in js
    assert "updateProfileEngine();" in js.split("function newProfile()")[1].split("function renderResearchSessions")[0]
    assert 'class="table-wrap"' in js
    assert "todayShanghaiDate()" in js


def test_etf_workspace_integration_assets():
    from advisor.web.routes import list_registered_routes

    html = (ROOT / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "src" / "advisor" / "web" / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    launcher = ROOT / "scripts" / "launch_workspace.sh"

    assert "/api/etf/status" in list_registered_routes()["GET"]["exact"]
    assert 'data-view="etf"' in html
    assert 'id="view-etf"' in html
    assert 'id="etf-frame"' in html
    assert 'id="open-etf-window"' in html
    assert "body.etf-mode .subbar" in css
    assert 'api("/api/etf/status")' in js
    assert launcher.is_file()


def test_agy_cli_and_fuyao_discovery(tmp_path):
    from advisor.connectors.research_mcp import discover
    from advisor.llm.agy_cli import is_agy_profile, is_keyless_profile

    assert is_agy_profile({"provider_type": "agy_cli", "api_style": "agy_cli"})
    assert is_keyless_profile({"api_style": "agy_cli"})
    assert is_keyless_profile({"api_style": "codex_cli"})
    assert not is_keyless_profile({"api_style": "openai_chat"})

    plugin_dir = tmp_path / ".gemini" / "config" / "plugins" / "a-share-finance"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "mcp_config.json").write_text(
        '{"mcpServers": {"fuyao-a-share": {"url": "https://example.test/a"}, "fuyao-a-share-index": {"url": "https://example.test/idx"}}}',
        encoding="utf-8",
    )
    found = discover(home=tmp_path)
    assert "fuyao-a-share" in found
    assert "fuyao-a-share-index" in found


def test_overview_db_crud_and_portfolio_health(tmp_path):
    from advisor.web.db import ResearchDatabase
    from advisor.web.decision_overview import compute_portfolio_health

    db = ResearchDatabase(tmp_path / "test.sqlite3")
    cat = db.save_catalyst({
        "event_date": "2027-01-28",
        "stock_code": "300308.SZ",
        "stock_name": "中际旭创",
        "category": "海外映射/Capex",
        "title": "北美云厂 Capex 指引",
        "impact": "positive",
    })
    assert cat["id"]
    assert len(db.list_catalysts()) == 1
    assert db.delete_catalyst(cat["id"])

    db.save_watchlist_item({
        "stock_code": "300308.SZ",
        "stock_name": "中际旭创",
        "portfolio_role": "景气进攻波段",
        "target_weight_pct": 50,
        "factor_tag": "北美AI算力",
    })
    db.save_watchlist_item({
        "stock_code": "600563.SH",
        "stock_name": "法拉电子",
        "portfolio_role": "核心复利底仓",
        "target_weight_pct": 30,
        "factor_tag": "新能源制造",
    })
    health = compute_portfolio_health(db.list_watchlist(), [])
    assert health["total_weight_pct"] == 80.0
    assert any("北美AI算力" in w for w in health["risk_warnings"])

    syn = db.save_overview_synthesis({
        "profile_id": "agy-local",
        "model_name": "gemini-4-neon-high",
        "summary_markdown": "## 1. 一句话总控定调\n测试结论",
    })
    assert syn["id"]
    assert len(db.list_overview_syntheses()) == 1


def test_decision_overview_frontend_assets():
    html = (ROOT / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'data-view="overview"' in html
    assert 'data-view="reports">盘前推演</button>' not in html
    assert 'id="view-overview"' in html
    assert 'id="ov-refresh-mode"' in html
    assert 'id="ov-rot-top-tbody"' in html
    assert 'id="ov-ovs-tbody"' in html
    assert 'id="ov-geo-news-list"' in html
    assert 'id="ov-legacy-report-history"' in html
    assert 'id="ov-synthesize"' in html
    assert 'id="ov-omo-form"' in html
    assert 'id="ov-brief-form"' in html
    assert 'value="agy_cli"' in html
    assert 'id="ov-cat-form"' in html
    assert 'id="ov-wl-form"' in html
    assert "/api/overview/full-run" in js
    assert "/api/overview/omo" in js
    assert "/api/briefings" in js
    assert "/api/catalysts" in js
    assert "/api/watchlist" in js


def test_pboc_omo_parser_and_briefing_pipeline_crud(tmp_path):
    from advisor.connectors.fuyao_data_layer import _parse_pboc_omo_text
    from advisor.web.db import ResearchDatabase

    parsed = _parse_pboc_omo_text(
        "央行开展1800亿元7天期逆回购操作",
        "今日有1200亿元逆回购到期，实现净投放600亿元，操作利率维持1.50%。",
        "2026-12-18",
    )
    assert parsed is not None
    assert parsed["injection_yi"] == 1800.0
    assert parsed["maturity_yi"] == 1200.0
    assert parsed["net_injection_yi"] == 600.0
    assert parsed["rate_pct"] == 1.5

    parsed_drain = _parse_pboc_omo_text(
        "央行开展500亿元7天期逆回购",
        "今日有2000亿元逆回购到期，当日实现净回笼1500亿元。",
        "2026-12-19",
    )
    assert parsed_drain is not None
    assert parsed_drain["net_injection_yi"] == -1500.0

    db = ResearchDatabase(tmp_path / "brief.sqlite3")
    b = db.save_briefing({
        "title": "宏观流动性周报",
        "category": "央行流动性",
        "content_text": "逆回购净投放托底资金面",
    })
    assert b["enabled"] is True
    toggled = db.toggle_briefing(b["id"], False)
    assert toggled["enabled"] is False
    assert db.delete_briefing(b["id"]) is True

    run = db.create_full_pipeline_run(profile_id="agy-local", include_premarket=True)
    assert run["status"] == "running"
    assert run["step_total"] == 3
    updated = db.update_full_pipeline_run(run["id"], status="completed", step_index=3, stage_label="完成")
    assert updated["status"] == "completed"


