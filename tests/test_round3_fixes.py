"""Behavioral regression tests for Round 3 P0/P1/N1-N6 audit fixes.

All assertions test runtime behavior and HTTP/service contracts (no source read_text assertions).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from advisor.analysis.eastmoney_rotation import IndustryObservation, score_observation
from advisor.connectors import free_market_data as fmd
from advisor.connectors import fuyao_data_layer
from advisor.web import decision_overview, information_collection as ic
from advisor.web.data_freshness import (
    SHANGHAI,
    can_reuse_tier1_a_share,
    can_reuse_tier2_daily_release,
    can_reuse_tier3_overseas,
    can_reuse_tier4_low_freq,
    is_stale_reuse_reason,
    validate_fresh_tier2_date,
)
from advisor.web.db import ResearchDatabase
from advisor.web.industry_chain import IndustryChainService
from advisor.web.jobs import DataJobManager
from advisor.web.secrets import MemorySecretStore
from advisor.web.server import AdvisorRequestHandler, AdvisorWebApp, ConflictError, run as run_server


def test_p0_1_news_only_enforces_max_staleness_cap_and_marks_stale():
    now_tue = datetime(2026, 12, 22, 10, 30, tzinfo=SHANGHAI)  # Tuesday trading morning

    # 3-day-old Tier 1 cache MUST NOT be reused even in news_only
    ok_old, _ = can_reuse_tier1_a_share("2026-12-18T10:00:00+08:00", now_tue, refresh_mode="news_only")
    assert ok_old is False

    # Intraday yesterday cache reused within 24h after close MUST be tagged stale
    ok_stale, reason = can_reuse_tier1_a_share(
        "2026-12-21T10:30:00+08:00",
        datetime(2026, 12, 21, 19, 0, tzinfo=SHANGHAI),
        refresh_mode="news_only",
    )
    assert ok_stale is True
    assert is_stale_reuse_reason(reason) is True

    # Tier 2: 5-day-old data_date rejected in news_only; 1-day-lag tagged stale
    ok_t2_old, _ = can_reuse_tier2_daily_release("2026-12-14", "2026-12-21T10:00:00+08:00", now_tue, kind="pboc_omo", refresh_mode="news_only")
    assert ok_t2_old is False
    ok_t2_lag, r_t2 = can_reuse_tier2_daily_release("2026-12-21", "2026-12-21T10:00:00+08:00", now_tue, kind="pboc_omo", refresh_mode="news_only")
    assert ok_t2_lag is True
    assert is_stale_reuse_reason(r_t2) is True

    # Tier 3 & Tier 4: 4-day-old caches rejected in news_only
    ok_t3_old, _ = can_reuse_tier3_overseas("2026-12-17T06:00:00+08:00", now_tue, continuous=False, refresh_mode="news_only")
    assert ok_t3_old is False
    ok_t4_old, _ = can_reuse_tier4_low_freq("2026-12-17T10:00:00+08:00", now_tue, refresh_mode="news_only")
    assert ok_t4_old is False


def test_p0_2_free_55_industry_uses_unified_score_observation_formula(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "eastmoney_industry_mapping.yaml").write_text("mapping:\n  白酒: 酿酒行业\n  半导体: 半导体\n", encoding="utf-8")

    fake_boards = [
        {"code": "BK0477", "name": "酿酒行业", "price": 1000, "change_pct": 8.0, "amount_yi": 200.0, "main_net_inflow_yi": 20.0, "up_count": 30, "down_count": 5, "leader_name": "贵州茅台"},
        {"code": "BK1036", "name": "半导体", "price": 2000, "change_pct": 2.0, "amount_yi": 400.0, "main_net_inflow_yi": 10.0, "up_count": 60, "down_count": 40, "leader_name": "中芯国际"},
    ]
    monkeypatch.setattr(fmd, "fetch_eastmoney_all_boards", lambda *a, **kw: fake_boards)
    monkeypatch.setattr(fmd, "_http_get_json", lambda *a, **kw: {"data": {"diff": [{"f12": "000001", "f124": 1797663600}]}})

    res = fmd.fetch_free_55_industry_rotation(tmp_path, now=datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI))
    assert res["formula_version"] == "rotation_v2_unified"
    assert len(res["ranking"]) == 2
    by_ind = {r["industry"]: r for r in res["ranking"]}

    # Verify exact parity with score_observation (including risk_score penalty for +8% single-day jump)
    expected_baijiu = score_observation(
        IndustryObservation("酿酒行业", [res["data_as_of"]], [8.0], [200.0], [20.0]),
        benchmark_return=res["benchmark_return"],
    )
    assert by_ind["白酒"]["total_score"] == expected_baijiu["total_score"]
    assert by_ind["白酒"]["risk_score"] > 0
    assert by_ind["白酒"]["formula_version"] == "rotation_v2_unified"


def test_p0_3_get_overview_never_blocks_or_writes_synchronously_and_single_flights(tmp_path: Path, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_refresh(project_root, secrets, *, refresh_mode="smart", now=None):
        calls["n"] += 1
        started.set()
        release.wait(timeout=3.0)
        return {"enabled": True, "summary": "done"}

    monkeypatch.setattr(decision_overview, "refresh_overview_market_batches", slow_refresh)
    monkeypatch.setattr(decision_overview, "fetch_macro_thermometer", lambda **kw: {"temperature": 55, "broad_macro": {}, "market_sentiment": {}})
    monkeypatch.setattr(decision_overview, "fetch_etf_snapshot", lambda *a, **kw: {"online": False, "sector_flows": []})
    with decision_overview._ROTATION_REFRESH_LOCK:
        decision_overview._ROTATION_REFRESH_STATE["in_flight"] = False
        decision_overview._ROTATION_REFRESH_STATE["last_ts"] = 0.0

    db = ResearchDatabase(tmp_path / "ov.sqlite3")
    t0 = time.monotonic()
    ov1 = decision_overview.build_decision_overview(db, tmp_path, auto_refresh_rotation=True)
    ov2 = decision_overview.build_decision_overview(db, tmp_path, auto_refresh_rotation=True)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.8  # Non-blocking even though slow_refresh waits up to 3s
    assert ov1["market_rotation"]["refresh_in_flight"] is True
    assert ov2["market_rotation"]["refresh_in_flight"] is True
    assert started.wait(timeout=1.0)
    assert calls["n"] == 1  # Single-flight prevented duplicate concurrent refresh
    release.set()


def test_p0_4_n2_n5_tier2_date_validation_fallback_discount_and_omo_sanity(tmp_path: Path, monkeypatch):
    # N5: OMO parser rejects out-of-range rate & flags stale date
    now_mon = datetime(2026, 12, 21, 10, 30, tzinfo=SHANGHAI)  # Monday after 09:20 -> expects 2026-12-21
    stale_omo = fuyao_data_layer._parse_pboc_omo_text(
        "央行开展1000亿元7天期逆回购操作",
        "今日有500亿元逆回购到期，实现净投放500亿元，利率为99.5%",
        "2026-12-18 09:20",
        now=now_mon,
    )
    assert stale_omo is not None
    assert stale_omo["stale"] is True
    assert stale_omo["rate_pct"] is None  # 99.5% rejected by sanity range [0.5, 5.0]
    assert stale_omo["auto_parsed"] is True

    # Strictly rejecting stale OMO when require_current_date=True
    assert fuyao_data_layer._parse_pboc_omo_text(
        "央行开展1000亿元逆回购", "净投放500亿元", "2026-12-18 09:20", now=now_mon, require_current_date=True
    ) is None

    # P0-#4 + N2: Stale fetched bonds/OMO & cached_fallback margin MUST discount coverage (< 1.0)
    monkeypatch.setattr(fuyao_data_layer, "discover", lambda home=None: {})
    monkeypatch.setattr(fuyao_data_layer, "_fetch_bond_yields", lambda: {"date": "2026-12-16", "cn10y": 1.85, "us10y": 4.20})
    monkeypatch.setattr(fuyao_data_layer, "_fetch_global_market_anchors", lambda: {"vix": {"value": 16.0}, "usdcny": {"value": 7.10}})
    monkeypatch.setattr(fuyao_data_layer, "_fetch_margin_rzrq", lambda: {})  # triggers fallback from previous snapshot
    monkeypatch.setattr(fuyao_data_layer, "_fetch_pboc_omo_auto", lambda: stale_omo)
    monkeypatch.setattr(fuyao_data_layer, "_fetch_policy_news", lambda project_root=None: [])

    with fuyao_data_layer._CACHE_LOCK:
        fuyao_data_layer._MACRO_CACHE["ts"] = 0.0
        fuyao_data_layer._MACRO_CACHE["data"] = None

    db = ResearchDatabase(tmp_path / "macro.sqlite3")
    # Seed a prior snapshot with margin so fallback activates
    db.save_macro_snapshot("2026-12-18", {
        "fetched_at": "2026-12-18T16:00:00+08:00",
        "market_sentiment": {"margin": {"date": "2026-12-17", "total_balance_yi": 18000.0, "net_buy_yi": 20.0}},
    })
    res = fuyao_data_layer.fetch_macro_thermometer(refresh_mode="force_all", bypass_cooldown=True, db=db, project_root=tmp_path, now=now_mon)
    bm = res["broad_macro"]
    ms = res["market_sentiment"]
    # OMO + CN10Y + US10Y are stale (0.65 * 0.5 = 0.325) + VIX + CNY fresh (0.35) => coverage = 0.68 < 1.0
    assert bm["coverage"] < 0.80
    assert "央行逆回购净投放" in bm["stale_components"]
    assert "中国 10Y 国债收益率" in bm["stale_components"]
    assert "单日融资净买入" in ms["fallback_components"]
    assert "单日融资净买入(缓存回退)" in ms["missing_components"]
    assert res["threshold_version"] == "2.2.0"


def test_p0_5_industry_cache_uses_real_trade_date_and_invalidates_on_leader_earnings(tmp_path: Path, monkeypatch):
    sunday = datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI)
    calls = {"bundle": 0}
    fake_bundle = {
        "chain_name": "光模块",
        "fetched_at": sunday.isoformat(timespec="seconds"),
        "date": "2026-12-18",
        "data_as_of": "2026-12-18",
        "constituents": {
            "data_as_of": "2026-12-18",
            "count": 1,
            "companies": [{"code": "300308.SZ", "ticker": "300308", "name": "中际旭创", "market_cap_yi": 5298.6}],
        },
    }

    def fake_fetch(chain, now=None):
        calls["bundle"] += 1
        return fake_bundle

    monkeypatch.setattr(ic, "fetch_free_industry_chain_bundle", fake_fetch)
    req = ic.RecipeRegistry().build("industry", {"chain_name": "光模块"}, "unified")[1]  # industry.constituents

    # Run 1 on Sunday -> data_as_of MUST be Friday 2026-12-18, NOT Sunday 2026-12-20
    p1 = ic.EastmoneyResearchProvider(tmp_path, connector=None, refresh_mode="smart", now=sunday)
    r1 = p1.fetch(req, subject={"chain_name": "光模块"}, mode="unified", focus="")
    assert r1["payload"]["data_as_of"] == "2026-12-18"
    assert r1["data_cutoff"] == "2026-12-18"
    assert calls["bundle"] == 1

    # Run 2 with NO new leader earnings announcement -> cache reused
    p2 = ic.EastmoneyResearchProvider(tmp_path, connector=None, refresh_mode="smart", now=sunday)
    monkeypatch.setattr(p2, "_has_new_leader_earnings_announcement", lambda tickers, since: False)
    r2 = p2.fetch(req, subject={"chain_name": "光模块"}, mode="unified", focus="")
    assert r2["payload"]["cached"] is True
    assert calls["bundle"] == 1

    # Run 3 WITH new leader earnings announcement -> cache INVALIDATED and refetched!
    p3 = ic.EastmoneyResearchProvider(tmp_path, connector=None, refresh_mode="smart", now=sunday)
    monkeypatch.setattr(p3, "_has_new_leader_earnings_announcement", lambda tickers, since: True)
    r3 = p3.fetch(req, subject={"chain_name": "光模块"}, mode="unified", focus="")
    assert r3["payload"]["cached"] is False
    assert calls["bundle"] == 2


def test_p0_6_pass2_leader_backfill_rejects_unrelated_random_6digit_codes(monkeypatch):
    monkeypatch.setattr(fmd, "fetch_free_eastmoney_news", lambda *a, **kw: [])
    # Mock snapshots: 688122 (西部超导) co-occurs by name+code; 600519 (贵州茅台) appears only as stray code without name
    monkeypatch.setattr(
        fmd,
        "fetch_free_stock_rich_snapshots",
        lambda codes: [
            {"code": "688122.SH", "ticker": "688122", "name": "西部超导", "market_cap_yi": 338.0},
            {"code": "600519.SH", "ticker": "600519", "name": "贵州茅台", "market_cap_yi": 18000.0},
        ],
    )
    monkeypatch.setattr(fmd, "fetch_free_stock_financial_trends", lambda *a, **kw: [])

    enr = fmd.audit_and_enrich_chain_gaps(
        "核聚变",
        constituents=[],
        reports=[],
        news=[
            {"title": "核聚变超导磁体突破：西部超导(688122)与编号600519对比", "summary": "核聚变产业提速"},
        ],
        financial_trends=[],
    )
    accepted_tickers = [c["ticker"] for c in enr["backfilled_companies"]]
    assert "688122" in accepted_tickers
    assert "600519" not in accepted_tickers
    assert any("600519" in r for r in enr["rejected_backfill_codes"])


def test_n1_n3_n4_n6_p1_10_server_pipeline_guards_omo_400_and_loopback_host(tmp_path: Path):
    db = ResearchDatabase(tmp_path / "srv.sqlite3")
    # Seed a crashed running pipeline run before app init (N1 crash recovery)
    stale_run = db.create_full_pipeline_run(profile_id="agy-local", include_premarket=False)
    assert stale_run["status"] == "running"
    assert stale_run["include_premarket"] is False

    secrets = MemorySecretStore()
    app = AdvisorWebApp(tmp_path, db=db, secrets=secrets)
    # N1: Stale running full_pipeline_run recovered on startup
    recovered = db.get_full_pipeline_run(stale_run["id"])
    assert recovered["status"] == "failed"

    # N3: Non-keyless model without API key rejected before creating run
    with pytest.raises(ValueError, match="API Key"):
        app.start_full_pipeline_run(profile_id="gemini-api", include_premarket=False)

    # N1: Concurrent active full_pipeline_run triggers ConflictError (409)
    active = db.create_full_pipeline_run(profile_id="agy-local", include_premarket=False)
    with pytest.raises(ConflictError):
        app.start_full_pipeline_run(profile_id="agy-local", include_premarket=False)
    db.update_full_pipeline_run(active["id"], status="completed")

    # N6: Non-loopback host rejected
    with pytest.raises(ValueError, match="回环"):
        run_server(host="0.0.0.0", port=0, project_root=tmp_path)

    # Start real local HTTP server to test N4 (/api/overview/omo -> 400 on missing params) and N1 HTTP 409
    server = ThreadingHTTPServer(("127.0.0.1", 0), AdvisorRequestHandler)
    server.app = app  # type: ignore[attr-defined]
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        headers = {"Content-Type": "application/json", "X-CSRF-Token": app.csrf_token}

        # N4: Missing injection_yi/maturity_yi -> 400 (NOT 500)
        req_bad_omo = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/overview/omo",
            data=json.dumps({"injection_yi": 100}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(req_bad_omo, timeout=3)
        assert exc_info.value.code == 400

        # N1: Active pipeline run -> HTTP 409
        db.create_full_pipeline_run(profile_id="agy-local", include_premarket=False)
        req_dup = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/overview/full-run",
            data=json.dumps({"profile_id": "agy-local", "include_premarket": False}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info2:
            opener.open(req_dup, timeout=3)
        assert exc_info2.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_p1_8_and_p1_9_jobs_free_indexes_honest_count_and_force_all_aggregate(tmp_path: Path, monkeypatch):
    from advisor.web import jobs as jobs_mod

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "eastmoney_industry_mapping.yaml").write_text("mapping:\n  白酒: 白酒\n", encoding="utf-8")

    db = ResearchDatabase(tmp_path / "jobs.sqlite3")
    mgr = DataJobManager(tmp_path, db, MemorySecretStore())

    # P1-#8: If free index fetch returns empty, premarket fallback reports 18 (NOT fake 19) with explicit error
    monkeypatch.setattr(jobs_mod, "fetch_free_a_share_indexes", lambda now=None: {"indexes": []})
    monkeypatch.setattr(jobs_mod, "fetch_free_55_industry_rotation", lambda root, now=None: {"ranking": [{"industry": "白酒"}]})
    monkeypatch.setattr(jobs_mod, "fetch_free_overseas_mapping", lambda now=None: {"items": [{"entity": "SPX"}]})
    monkeypatch.setattr(jobs_mod, "fetch_free_geopolitical_news", lambda now=None: {"items": [{"title": "news"}]})

    done, errs = mgr._run_free_fallback("premarket", datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI))
    assert done == 18
    assert any("六大指数" in e for e in errs)

    # P1-#9: force_all aggregate rejects stale pre-run batch files when min_fetched_at is set
    old_batch = mgr._batch_path("indexes", 0)
    mgr._write_atomic(old_batch, {
        "requested": ["上证指数"],
        "fetched_at": "2026-12-20T09:00:00+08:00",
        "response": {"indexes": [{"name": "上证指数", "code": "000001", "trade_date": "2026-12-18", "close": 3600}]},
    })
    mgr._aggregate_indexes(
        now=datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI),
        refresh_mode="force_all",
        min_fetched_at=datetime(2026, 12, 20, 19, 55, tzinfo=SHANGHAI),
    )
    out_idx = json.loads((tmp_path / "data_cache" / "processed" / "eastmoney_indexes_2026-12-20.json").read_text(encoding="utf-8"))
    assert out_idx["indexes"] == []
    assert out_idx["fresh_batch_count"] == 0


def test_p2_generate_routes_delegate_to_async_run_and_cap_wait_to_202(tmp_path: Path, monkeypatch):
    db = ResearchDatabase(tmp_path / "async_gen.sqlite3")
    app = AdvisorWebApp(tmp_path, db=db, secrets=MemorySecretStore())

    started = threading.Event()
    release = threading.Event()

    def slow_exec(module: str, body: dict, run_id: str = ""):
        started.set()
        release.wait(timeout=3.0)
        db.update_research_run(run_id, status="completed", stage="completed")
        return db.get_research_run(run_id) or {}

    monkeypatch.setattr(app, "_execute_research", slow_exec)
    t0 = time.monotonic()
    code, payload = app.start_and_wait_research_run(
        "industry",
        {"chain_name": "光模块", "profile_id": "agy-local"},
        max_wait_seconds=0.15,
    )
    elapsed = time.monotonic() - t0
    assert started.wait(timeout=1.0)
    assert code == 202
    assert elapsed < 0.8
    assert payload["status"] == "accepted"
    assert payload["poll_url"].startswith("/api/research-runs/")
    release.set()
    # Wait briefly for background thread to finish cleanly
    time.sleep(0.15)
    final_run = db.get_research_run(payload["run"]["id"])
    assert final_run["status"] == "completed"


def test_p2_db_modular_mixins_and_prune_prompt_logs(tmp_path: Path):
    from advisor.web.db_overview import OverviewMixin
    from advisor.web.db_reports import ReportsMixin
    from advisor.web.db_runs import RunsAndJobsMixin
    from advisor.web.db_workspace import WorkspaceMixin

    assert issubclass(ResearchDatabase, (ReportsMixin, WorkspaceMixin, RunsAndJobsMixin, OverviewMixin))

    db = ResearchDatabase(tmp_path / "prune.sqlite3")
    with db.connection() as conn:
        conn.execute(
            """INSERT INTO prompt_logs
               (id, request_id, module_name, prompt_version, provider, model_name, input_hash, input_summary,
                prompt_text, response_text, token_usage, response_format, status, error_message, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("old-1", "req-old-1", "stock", "1.0", "openai", "m", "h1", "s", "p", "ok", "{}", "markdown", "ok", "", "2020-01-01T00:00:00+00:00"),
        )
        conn.execute(
            """INSERT INTO prompt_logs
               (id, request_id, module_name, prompt_version, provider, model_name, input_hash, input_summary,
                prompt_text, response_text, token_usage, response_format, status, error_message, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("fresh-1", "req-fresh-1", "stock", "1.0", "openai", "m", "h2", "s", "p", "ok", "{}", "markdown", "ok", "", "2099-01-01T00:00:00+00:00"),
        )
        conn.commit()

    deleted = db.prune_prompt_logs(retention_days=30)
    assert deleted == 1
    with db.connection() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM prompt_logs ORDER BY id").fetchall()]
    assert ids == ["fresh-1"]


def test_p2_declarative_router_live_http_dispatch_and_crud(tmp_path: Path):
    from advisor.web.routes import list_registered_routes

    reg = list_registered_routes()
    assert len(reg["GET"]["exact"]) >= 20
    assert len(reg["POST"]["exact"]) >= 20
    assert len(reg["PUT"]["patterns"]) >= 5
    assert len(reg["DELETE"]["patterns"]) >= 5

    db = ResearchDatabase(tmp_path / "router.sqlite3")
    app = AdvisorWebApp(tmp_path, db=db, secrets=MemorySecretStore())
    server = ThreadingHTTPServer(("127.0.0.1", 0), AdvisorRequestHandler)
    server.app = app  # type: ignore[attr-defined]
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def req(method: str, path: str, payload: dict | None = None, csrf: bool = False):
        headers = {"Host": f"127.0.0.1:{port}"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-CSRF-Token"] = app.csrf_token
        r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with opener.open(r, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        code, health = req("GET", "/api/health")
        assert code == 200 and health["ok"] is True

        code, missing = req("GET", "/api/does-not-exist")
        assert code == 404 and "不存在" in missing["error"]

        # Without CSRF -> 403
        code, _ = req("POST", "/api/catalysts", {"title": "FOMC", "event_date": "2026-12-25"}, csrf=False)
        assert code == 403

        # Full CRUD cycle via declarative routes
        code, created = req("POST", "/api/catalysts", {"title": "FOMC 议息", "event_date": "2026-12-25"}, csrf=True)
        assert code == 201
        cid = created["item"]["id"]

        code, items = req("GET", "/api/catalysts")
        assert code == 200 and any(x["id"] == cid for x in items)

        code, updated = req("PUT", f"/api/catalysts/{cid}", {"title": "FOMC 议息（已更新）", "event_date": "2026-12-26"}, csrf=True)
        assert code == 200 and updated["item"]["title"] == "FOMC 议息（已更新）"

        code, deleted = req("DELETE", f"/api/catalysts/{cid}", csrf=True)
        assert code == 200 and deleted["deleted"] is True
    finally:
        server.shutdown()
        server.server_close()
