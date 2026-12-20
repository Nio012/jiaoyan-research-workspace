"""Tests for market-session-aware tiered data caching & unified overview merge."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from advisor.connectors import fuyao_data_layer
from advisor.web.data_freshness import (
    SHANGHAI,
    a_share_market_phase,
    batch_file_reusable,
    can_reuse_tier1_a_share,
    can_reuse_tier2_daily_release,
    can_reuse_tier3_overseas,
    can_reuse_tier4_low_freq,
)
from advisor.web.db import ResearchDatabase
from advisor.web.decision_overview import load_overview_market_rotation
from advisor.web.information_collection import (
    AStockDataProvider,
    EastmoneyResearchProvider,
    InformationCollectionService,
    RecipeRegistry,
)


def test_tier1_intraday_cache_invalidates_after_close_and_freezes_post_close():
    # Trading day: Friday 2026-12-18
    intraday_fetch = datetime(2026, 12, 18, 10, 30, tzinfo=SHANGHAI)
    post_close_fetch = datetime(2026, 12, 18, 15, 8, tzinfo=SHANGHAI)

    # 1. During trading hours: 2 minutes later -> reuse; 10 minutes later -> refetch
    ok_2m, _ = can_reuse_tier1_a_share(intraday_fetch, datetime(2026, 12, 18, 10, 32, tzinfo=SHANGHAI))
    assert ok_2m is True
    ok_10m, _ = can_reuse_tier1_a_share(intraday_fetch, datetime(2026, 12, 18, 10, 40, tzinfo=SHANGHAI))
    assert ok_10m is False

    # 2. Critical anti-miss rule: intraday 10:30 cache MUST invalidate after 15:05 close
    ok_after_close, reason = can_reuse_tier1_a_share(intraday_fetch, datetime(2026, 12, 18, 15, 10, tzinfo=SHANGHAI))
    assert ok_after_close is False
    assert "收盘" in reason

    # 3. Post-close 15:08 cache MUST stay frozen in evening and across weekend (Sunday 2026-12-20)
    ok_evening, _ = can_reuse_tier1_a_share(post_close_fetch, datetime(2026, 12, 18, 21, 0, tzinfo=SHANGHAI))
    assert ok_evening is True
    ok_sunday, _ = can_reuse_tier1_a_share(post_close_fetch, datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI))
    assert ok_sunday is True

    # 4. Midday break (12:15) reuses 11:32 snapshot
    ok_midday, _ = can_reuse_tier1_a_share(
        datetime(2026, 12, 18, 11, 32, tzinfo=SHANGHAI),
        datetime(2026, 12, 18, 12, 15, tzinfo=SHANGHAI),
    )
    assert ok_midday is True

    # 5. force_all always bypasses cache
    ok_force, _ = can_reuse_tier1_a_share(post_close_fetch, datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI), refresh_mode="force_all")
    assert ok_force is False


def test_tier2_daily_release_and_tier3_overseas_and_tier4_invalidation():
    # PBOC OMO released for today -> reuse; yesterday's OMO after 09:20 -> refetch
    ok_omo_today, _ = can_reuse_tier2_daily_release(
        "2026-12-18",
        "2026-12-18T09:25:00+08:00",
        datetime(2026, 12, 18, 14, 0, tzinfo=SHANGHAI),
        kind="pboc_omo",
    )
    assert ok_omo_today is True
    ok_omo_old, _ = can_reuse_tier2_daily_release(
        "2026-12-17",
        "2026-12-17T09:25:00+08:00",
        datetime(2026, 12, 18, 10, 0, tzinfo=SHANGHAI),
        kind="pboc_omo",
    )
    assert ok_omo_old is False

    # ETF on Sunday 2026-12-20 with Friday 2026-12-18 data -> reuse
    ok_etf_weekend, _ = can_reuse_tier2_daily_release(
        "2026-12-18",
        "2026-12-19T19:00:00+08:00",
        datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI),
        kind="etf",
    )
    assert ok_etf_weekend is True

    # Tier 3 overseas continuous anchors frozen on Sunday
    ok_ovs_weekend, _ = can_reuse_tier3_overseas(
        "2026-12-19T06:00:00+08:00",
        datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI),
        continuous=True,
    )
    assert ok_ovs_weekend is True

    # Tier 4 low-freq invalidates immediately when new earnings announcement arrives
    ok_t4, _ = can_reuse_tier4_low_freq(
        "2026-12-20T10:00:00+08:00",
        datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI),
        invalidated_by_announcement=False,
    )
    assert ok_t4 is True
    ok_t4_inv, _ = can_reuse_tier4_low_freq(
        "2026-12-20T10:00:00+08:00",
        datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI),
        invalidated_by_announcement=True,
    )
    assert ok_t4_inv is False


def test_eastmoney_provider_reuses_closed_batches_retries_failed_and_always_refreshes_news(tmp_path: Path):
    config = tmp_path / "config"
    config.mkdir()
    mapping = "mapping:\n" + "\n".join(f"  行业{i}: 代理{i}" for i in range(55))
    (config / "eastmoney_industry_mapping.yaml").write_text(mapping, encoding="utf-8")
    (config / "overseas_pool.yaml").write_text("groups:\n  指数: [纳斯达克, 标普500, 恒生指数, 黄金, 原油, 美元指数]", encoding="utf-8")

    class FlakyEastmoney:
        def __init__(self):
            self.finance_calls = 0
            self.news_calls = 0
            self.fail_once = True

        def finance_data(self, query: str):
            self.finance_calls += 1
            # Fail batch containing 代理25 on first run only
            if self.fail_once and "代理25" in query:
                self.fail_once = False
                return {}
            return {
                "data": {
                    "searchDataResultDTO": {
                        "dataTableDTOList": [
                            {
                                "entityName": "代理0",
                                "nameMap": {"f3": "涨跌幅", "f6": "成交额", "f62": "主力净流入资金"},
                                "table": {"headName": ["2026-12-18(日)"], "f3": ["1.5%"], "f6": ["80亿"], "f62": ["2亿"]},
                            }
                        ]
                    }
                }
            }

        def search_news(self, query: str):
            self.news_calls += 1
            return {"news": [{"title": f"突发国际要闻 #{self.news_calls}", "published_at": "2026-12-20 19:05"}]}

    connector = FlakyEastmoney()
    t1 = datetime(2026, 12, 18, 16, 0, tzinfo=SHANGHAI)
    t2 = datetime(2026, 12, 18, 19, 0, tzinfo=SHANGHAI)
    reqs = {r.requirement_key: r for r in RecipeRegistry().build("premarket", {"target_date": "2026-12-18"}, "standard")}

    # Run 1 at 16:00 (post-close): 11 industry batches (batch 5 returns empty) + 1 news batch
    p1 = EastmoneyResearchProvider(tmp_path, connector, refresh_mode="smart", now=t1)
    r1_ind = p1.fetch(reqs["premarket.industry_rotation"], subject={"target_date": "2026-12-18"}, mode="standard", focus="")
    r1_geo = p1.fetch(reqs["premarket.geopolitics"], subject={"target_date": "2026-12-18"}, mode="standard", focus="")
    assert connector.finance_calls == 11
    assert connector.news_calls == 1
    assert r1_ind["payload"]["fetched_batches"] == 11
    assert r1_geo["payload"]["fetched_batches"] == 1

    # Run 2 at 19:00 (still post-close): 10 succeeded batches REUSED, only 1 failed batch RETRIED; news ALWAYS refreshed!
    p2 = EastmoneyResearchProvider(tmp_path, connector, refresh_mode="smart", now=t2)
    r2_ind = p2.fetch(reqs["premarket.industry_rotation"], subject={"target_date": "2026-12-18"}, mode="standard", focus="")
    r2_geo = p2.fetch(reqs["premarket.geopolitics"], subject={"target_date": "2026-12-18"}, mode="standard", focus="")
    assert connector.finance_calls == 12  # +1 partial retry only!
    assert connector.news_calls == 2  # Tier 0 news always refreshed!
    assert r2_ind["payload"]["reused_batches"] == 10
    assert r2_ind["payload"]["fetched_batches"] == 1
    assert r2_geo["payload"]["fetched_batches"] == 1

    # Overview market rotation loader picks up processed files seamlessly
    rot = load_overview_market_rotation(tmp_path)
    assert rot["industry"]["total_count"] >= 1
    assert len(rot["geopolitics"]["headlines"]) == 1
    assert "#2" in rot["geopolitics"]["headlines"][0]["title"]


def test_stock_provider_reuses_closed_bundle_and_invalidates_on_new_earnings_announcement(tmp_path: Path):
    class TrackingStockConnector:
        def __init__(self):
            self.bundle_calls = 0
            self.ann_calls = 0
            self.announcements = [{"title": "关于股份回购进展的公告"}]

        def _cninfo_announcements(self, code: str, page_size: int = 80):
            self.ann_calls += 1
            return list(self.announcements)

        def fetch_stock_bundle(self, code: str, name: str, mode: str):
            self.bundle_calls += 1
            return {
                "status": "loaded",
                "fetched_at": "2026-12-18T15:20:00+08:00",
                "market": {"quote": {"status": "loaded", "data": {"price": 115.45}}},
                "financial": {"income": {"status": "loaded", "data": [{"revenue": 100}]}},
                "business": {"f10": {"status": "loaded", "data": {"summary": "薄膜电容"}}},
                "announcements": {"cninfo": {"status": "loaded", "data": list(self.announcements)}},
                "research_and_expectations": {"reports": {"status": "loaded", "data": []}},
                "market_signals": {"fund_flow": {"status": "loaded", "data": []}},
                "risk_and_capital": {"lockup": {"status": "loaded", "data": []}},
            }

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    conn = TrackingStockConnector()
    cache_dir = tmp_path / "stock_cache"
    now_eve = datetime(2026, 12, 18, 20, 0, tzinfo=SHANGHAI)

    # First run fetches full bundle
    p1 = AStockDataProvider(conn, cache_root=cache_dir, refresh_mode="smart", now=now_eve)
    svc1 = InformationCollectionService(db, providers={"a_stock_data": p1})
    run1 = db.create_research_run(module="stock", subject={"stock_code": "600563.SH"}, request_payload={})
    svc1.collect(run_id=run1["id"], module="stock", subject=run1["subject"], mode="unified", focus="估值")
    assert conn.bundle_calls == 1

    # Second run post-close with no new earnings announcement -> skips full bundle, only refreshes Tier 0 announcements
    p2 = AStockDataProvider(conn, cache_root=cache_dir, refresh_mode="smart", now=now_eve)
    svc2 = InformationCollectionService(db, providers={"a_stock_data": p2})
    run2 = db.create_research_run(module="stock", subject={"stock_code": "600563.SH"}, request_payload={})
    svc2.collect(run_id=run2["id"], module="stock", subject=run2["subject"], mode="unified", focus="再看分红")
    assert conn.bundle_calls == 1
    assert conn.ann_calls == 1

    # Third run: new annual report announcement appears -> invalidates financials and re-fetches full bundle!
    conn.announcements = [{"title": "法拉电子2026年年度报告"}, {"title": "关于股份回购进展的公告"}]
    p3 = AStockDataProvider(conn, cache_root=cache_dir, refresh_mode="smart", now=now_eve)
    svc3 = InformationCollectionService(db, providers={"a_stock_data": p3})
    run3 = db.create_research_run(module="stock", subject={"stock_code": "600563.SH"}, request_payload={})
    svc3.collect(run_id=run3["id"], module="stock", subject=run3["subject"], mode="unified", focus="年报解读")
    assert conn.bundle_calls == 2
    assert conn.ann_calls == 2


def test_macro_thermometer_reuses_post_close_sections_and_always_refreshes_policy_news(tmp_path: Path, monkeypatch):
    calls = {"bonds": 0, "global": 0, "margin": 0, "omo": 0, "news": 0}

    monkeypatch.setattr(fuyao_data_layer, "discover", lambda home=None: {})
    monkeypatch.setattr(fuyao_data_layer, "_fetch_bond_yields", lambda: (calls.__setitem__("bonds", calls["bonds"] + 1) or {"date": "2026-12-18", "cn10y": 1.85, "cn2y": 1.25, "us10y": 4.25, "cn_us_spread_bp": -240.0}))
    monkeypatch.setattr(fuyao_data_layer, "_fetch_global_market_anchors", lambda: (calls.__setitem__("global", calls["global"] + 1) or {"vix": {"value": 16.2}, "dxy": {"value": 103.5}, "usdcny": {"value": 7.12}}))
    monkeypatch.setattr(fuyao_data_layer, "_fetch_margin_rzrq", lambda: (calls.__setitem__("margin", calls["margin"] + 1) or {"date": "2026-12-18", "total_balance_yi": 18200.0, "net_buy_yi": 45.0}))
    monkeypatch.setattr(fuyao_data_layer, "_fetch_pboc_omo_auto", lambda: (calls.__setitem__("omo", calls["omo"] + 1) or {"date": "2026-12-18", "injection_yi": 1500.0, "maturity_yi": 1000.0, "net_injection_yi": 500.0, "source": "央行"}))
    monkeypatch.setattr(fuyao_data_layer, "_fetch_policy_news", lambda project_root=None: (calls.__setitem__("news", calls["news"] + 1) or [{"time": "2026-12-20 19:00", "title": f"央行重磅新闻 #{calls['news']}", "tag": "央行/货币", "source": "快讯"}]))

    # Clear module cache
    with fuyao_data_layer._CACHE_LOCK:
        fuyao_data_layer._MACRO_CACHE["ts"] = 0.0
        fuyao_data_layer._MACRO_CACHE["data"] = None

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    sun_18 = datetime(2026, 12, 20, 18, 0, tzinfo=SHANGHAI)
    sun_19 = datetime(2026, 12, 20, 19, 0, tzinfo=SHANGHAI)

    res1 = fuyao_data_layer.fetch_macro_thermometer(refresh_mode="smart", bypass_cooldown=True, db=db, project_root=tmp_path, now=sun_18)
    assert calls == {"bonds": 1, "global": 1, "margin": 1, "omo": 1, "news": 1}
    assert res1["refresh_audit"]["fetched_count"] == 5

    # Run 2 one hour later on Sunday -> bonds/global/margin/omo ALL reused (0 calls), ONLY policy_news refreshed!
    res2 = fuyao_data_layer.fetch_macro_thermometer(refresh_mode="smart", bypass_cooldown=True, db=db, project_root=tmp_path, now=sun_19)
    assert calls == {"bonds": 1, "global": 1, "margin": 1, "omo": 1, "news": 2}
    assert res2["refresh_audit"]["reused_count"] == 4
    assert res2["refresh_audit"]["fetched_count"] == 1
    assert "#2" in res2["broad_macro"]["policy_news"][0]["title"]
    assert a_share_market_phase(sun_19)["phase"] == "holiday_or_weekend"


def test_quota_exhausted_eastmoney_rejected_and_falls_back_to_zero_quota_industry_bundle(tmp_path: Path, monkeypatch):
    from advisor.connectors.free_market_data import is_valid_eastmoney_api_response
    from advisor.web import information_collection as ic
    from advisor.web.industry_chain import IndustryChainService

    # 1. Quota-exhausted & null-data Eastmoney responses must be rejected (no false positives)
    assert is_valid_eastmoney_api_response({"status": -1, "message": "积分已用完", "data": None}) is False
    assert is_valid_eastmoney_api_response({"status": 0, "data": None}) is False
    assert is_valid_eastmoney_api_response({}) is False
    assert is_valid_eastmoney_api_response({"status": 0, "data": {"ok": True}}) is True

    # 2. Stub zero-quota bundle to verify end-to-end seamless fallback & structured fact sheet rendering
    stub_bundle = {
        "chain_name": "光模块",
        "fetched_at": "2026-12-20T20:00:00+08:00",
        "date": "2026-12-20",
        "market": {
            "primary_board": {"code": "BK1128", "name": "CPO概念", "change_pct": 2.35, "amount_yi": 412.5, "main_net_inflow_yi": 18.6, "up_count": 32, "down_count": 10, "leader_name": "中际旭创"},
            "related_boards": [],
            "leader_count": 2,
            "leaders_total_mcap_yi": 8053.1,
            "leaders_median_pe_ttm": 19.68,
            "leaders_avg_change_pct": 2.1,
        },
        "constituents": {
            "count": 2,
            "companies": [
                {"code": "300308.SZ", "ticker": "300308", "name": "中际旭创", "last_price": 472.2, "change_pct": 2.8, "market_cap_yi": 5298.6, "pe_ttm": 20.46, "pb": 12.4, "revenue_yi": 286.0, "revenue_yoy_pct": 178.1, "net_profit_yi": 58.2, "net_profit_yoy_pct": 215.0, "gross_margin_pct": 33.4, "net_margin_pct": 20.3, "roe_pct": 28.5, "main_net_inflow_yi": 6.2},
                {"code": "300502.SZ", "ticker": "300502", "name": "新易盛", "last_price": 389.0, "change_pct": 1.4, "market_cap_yi": 2754.5, "pe_ttm": 18.9, "pb": 10.1, "revenue_yi": 140.5, "revenue_yoy_pct": 162.0, "net_profit_yi": 34.1, "net_profit_yoy_pct": 198.4, "gross_margin_pct": 42.1, "net_margin_pct": 24.3, "roe_pct": 31.2, "main_net_inflow_yi": 3.5},
            ],
        },
        "reports": {
            "count": 1,
            "items": [{"kind": "龙头公司研报", "date": "2026-12-16", "org": "中信证券", "stock_name": "中际旭创", "rating": "买入", "eps_this_year": "18.5", "pe_this_year": "25.5", "eps_next_year": "24.2", "pe_next_year": "19.5", "title": "1.6T光模块放量超预期"}],
        },
        "news": {
            "count": 1,
            "items": [{"published_at": "2026-12-20 18:30", "source": "财联社", "title": "北美云厂商上调2027年光互连资本开支指引", "summary": "800G与1.6T需求共振"}],
        },
        "overseas": {
            "count": 1,
            "items": [{"entity": "英伟达", "symbol": "NVDA", "dates": ["2026-12-18"], "closes": ["145.20"], "change_1d_pct": 2.4, "change_20d_pct": 8.6}],
        },
    }
    bundle_calls = {"n": 0}

    def fake_bundle(chain: str, *, now=None):
        bundle_calls["n"] += 1
        return stub_bundle

    monkeypatch.setattr(ic, "fetch_free_industry_chain_bundle", fake_bundle)

    class ExhaustedConnector:
        def finance_data(self, query: str):
            return {"status": -1, "message": "积分已用完", "data": None}

        def search_news(self, query: str):
            return {"status": -1, "message": "积分已用完", "data": None}

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    provider = EastmoneyResearchProvider(tmp_path, ExhaustedConnector(), refresh_mode="smart", now=datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI))
    svc = InformationCollectionService(db, providers={"eastmoney_research": provider})
    run = db.create_research_run(module="industry", subject={"chain_name": "光模块"}, request_payload={})
    sealed = svc.collect(run_id=run["id"], module="industry", subject={"chain_name": "光模块"}, mode="unified", focus="1.6T进展")

    # All 5 industry requirements loaded from zero-quota fallback, fetched in a SINGLE bundled call!
    assert bundle_calls["n"] == 1
    assert sealed["completeness"] == 1.0
    assert not sealed["data_gaps"]

    # IndustryChainService produces dense Markdown fact sheet containing exact market cap, PE, growth & news
    chain_svc = IndustryChainService(tmp_path, db, secrets=None)
    built = chain_svc._input_from_sealed_snapshot(sealed, "光模块", "1.6T进展")
    sheet = built["structured_fact_sheet"]
    assert "5298.60" in sheet
    assert "中际旭创" in sheet
    assert "新易盛" in sheet
    assert "中信证券" in sheet
    assert "北美云厂商" in sheet
    assert "英伟达" in sheet
    premise = chain_svc._premise_table(built, datetime(2026, 12, 20, 20, 0, tzinfo=SHANGHAI))
    assert "CPO概念" in premise
    assert "2 家核心公司" in premise


def test_industry_advanced_financial_trends_report_fulltext_and_pass2_gap_enrichment(tmp_path: Path, monkeypatch):
    from advisor.connectors import free_market_data as fmd
    from advisor.web import information_collection as ic
    from advisor.web.industry_chain import IndustryChainService

    # 1. Profit cycle classification: rising revenue + rising gross margin + high OCF/NP
    diag_expand = fmd._classify_profit_cycle(
        annual=[
            {"period": "2025年报", "revenue_yoy_pct": 60.2, "net_profit_yoy_pct": 108.8, "gross_margin_pct": 42.0, "ocf_to_np": 0.94},
            {"period": "2024年报", "revenue_yoy_pct": 122.6, "net_profit_yoy_pct": 137.9, "gross_margin_pct": 33.8, "ocf_to_np": 0.85},
            {"period": "2023年报", "revenue_yoy_pct": 11.2, "net_profit_yoy_pct": 77.6, "gross_margin_pct": 33.0, "ocf_to_np": 0.82},
        ],
        quarterly=[{"period": "2026三季报", "revenue_yoy_pct": 178.1, "net_profit_yoy_pct": 211.8, "gross_margin_pct": 46.4}],
    )
    assert "量价齐升" in diag_expand["cycle_stage"]
    assert "盈利扩张" in diag_expand["margin_trend"]
    assert "优质" in diag_expand["cash_quality"]

    # Price war / margin compression diagnosis
    diag_squeeze = fmd._classify_profit_cycle(
        annual=[
            {"period": "2025年报", "revenue_yoy_pct": 28.0, "net_profit_yoy_pct": -15.0, "gross_margin_pct": 14.0, "ocf_to_np": 0.35},
            {"period": "2023年报", "revenue_yoy_pct": 40.0, "net_profit_yoy_pct": 55.0, "gross_margin_pct": 24.0, "ocf_to_np": 0.40},
        ],
        quarterly=[{"period": "2026三季报", "revenue_yoy_pct": 22.0, "net_profit_yoy_pct": -10.0, "gross_margin_pct": 13.5}],
    )
    assert "增收不增利" in diag_squeeze["cycle_stage"]
    assert "盈利承压" in diag_squeeze["margin_trend"]
    assert "偏弱" in diag_squeeze["cash_quality"]

    # 2. Pass 2 gap detection triggers targeted search + niche ticker backfill
    pass2_calls: list[str] = []

    def fake_news(keywords, *, limit_per_kw=8, max_total=8):
        pass2_calls.extend(keywords)
        return [
            {
                "title": "核聚变商业化提速，2030年市场规模预计超500亿美元，西部超导(688122)与002149深度受益",
                "published_at": "2026-12-19 15:00",
                "source": "券商中国",
                "summary": "超导磁体产能扩产与市占率集中度快速提升，技术路线向高温超导迭代。",
            }
        ]

    monkeypatch.setattr(fmd, "fetch_free_eastmoney_news", fake_news)
    monkeypatch.setattr(
        fmd,
        "fetch_free_stock_rich_snapshots",
        lambda codes: [
            {"code": "688122.SH", "ticker": "688122", "name": "西部超导", "last_price": 52.0, "change_pct": 1.8, "market_cap_yi": 338.0, "pe_ttm": 38.5, "pb": 5.1, "revenue_yi": 42.0, "revenue_yoy_pct": 18.0, "net_profit_yi": 8.5, "net_profit_yoy_pct": 22.0, "gross_margin_pct": 34.5, "net_margin_pct": 20.2, "roe_pct": 13.1, "main_net_inflow_yi": 0.9}
        ],
    )
    monkeypatch.setattr(fmd, "fetch_free_stock_financial_trends", lambda comps, max_companies=5: [])

    enr = fmd.audit_and_enrich_chain_gaps(
        "核聚变",
        constituents=[],
        reports=[],
        news=[{"title": "核聚变实验堆最新进展", "summary": "暂无完整量产数据"}],
        financial_trends=[],
    )
    assert enr["pass2_triggered"] is True
    assert len(pass2_calls) == 4  # All 4 fundamental dimensions triggered Pass 2
    assert enr["pass2_added_count"] >= 3
    assert len(enr["backfilled_companies"]) == 1
    assert enr["backfilled_companies"][0]["ticker"] == "688122"

    # 3. IndustryChainService renders trends + report fulltext + Pass 2 audit into structured_fact_sheet
    rich_bundle = {
        "chain_name": "光模块",
        "fetched_at": "2026-12-20T20:30:00+08:00",
        "date": "2026-12-20",
        "market": {"primary_board": {"code": "BK1136", "name": "光通信模块", "change_pct": -2.09, "amount_yi": 1466.9, "main_net_inflow_yi": -78.8, "up_count": 15, "down_count": 117, "leader_name": "中际旭创"}, "leader_count": 1, "leaders_total_mcap_yi": 5298.6, "leaders_median_pe_ttm": 20.46, "leaders_avg_change_pct": -1.31},
        "constituents": {
            "count": 1,
            "companies": [{"code": "300308.SZ", "ticker": "300308", "name": "中际旭创", "last_price": 452.0, "change_pct": -1.31, "market_cap_yi": 5298.6, "pe_ttm": 20.46, "pb": 5.62, "revenue_yi": 695.47, "revenue_yoy_pct": 178.13, "net_profit_yi": 222.38, "net_profit_yoy_pct": 211.81, "gross_margin_pct": 46.39, "net_margin_pct": 34.65, "roe_pct": 44.26, "main_net_inflow_yi": -8.13}],
            "financial_trends": [
                {
                    "code": "300308.SZ",
                    "name": "中际旭创",
                    "annual_3y": [
                        {"period": "2025年报", "revenue_yi": 382.4, "gross_margin_pct": 42.04},
                        {"period": "2024年报", "revenue_yi": 238.6, "gross_margin_pct": 33.80},
                        {"period": "2023年报", "revenue_yi": 107.2, "gross_margin_pct": 32.99},
                    ],
                    "recent_4_periods": [{"period": "2026三季报", "gross_margin_pct": 46.39}],
                    "diagnosis": diag_expand,
                }
            ],
        },
        "reports": {
            "count": 1,
            "fulltext_count": 1,
            "items": [{"kind": "龙头公司研报", "date": "2026-11-20", "org": "国盛证券", "stock_name": "中际旭创", "rating": "买入", "title": "1.6T光模块放量", "has_fulltext": True, "fulltext_excerpt": "预计2027年全球1.6T光模块出货量超1200万只，龙头份额稳居全球第一。", "pdf_url": "https://pdf.dfcfw.com/pdf/demo.pdf"}],
        },
        "news": {
            "count": 1,
            "items": [{"published_at": "2026-12-20 18:00", "source": "财联社", "title": "1.6T订单强劲", "summary": "景气延续"}],
            "gap_enrichment": {
                "pass1_gap_labels": ["竞争格局 / 市占率 / 国产替代"],
                "pass2_triggered": True,
                "pass2_added_count": 2,
                "dimension_coverage": {"competition_share": {"label": "竞争格局 / 市占率 / 国产替代", "pass1_hits": 1, "pass2_added": 2}},
                "pass2_evidence": {"competition_share": [{"published_at": "2026-12-18", "source": "证券时报", "title": "全球光模块CR3市占率突破55%", "summary": "头部厂商份额进一步集中"}]},
                "remaining_gaps": [],
            },
        },
        "overseas": {"count": 1, "items": [{"entity": "英伟达 (NVDA)", "symbol": "NVDA", "dates": ["2026-12-19"], "closes": ["141.22"], "change_1d_pct": 2.5}]},
    }
    monkeypatch.setattr(ic, "fetch_free_industry_chain_bundle", lambda chain, now=None: rich_bundle)

    db = ResearchDatabase(tmp_path / "advisor2.sqlite3")
    provider = EastmoneyResearchProvider(tmp_path, connector=None, refresh_mode="force_all", now=datetime(2026, 12, 20, 20, 30, tzinfo=SHANGHAI))
    svc = InformationCollectionService(db, providers={"eastmoney_research": provider})
    run = db.create_research_run(module="industry", subject={"chain_name": "光模块"}, request_payload={})
    sealed = svc.collect(run_id=run["id"], module="industry", subject={"chain_name": "光模块"}, mode="unified", focus="盈利趋势")

    chain_svc = IndustryChainService(tmp_path, db, secrets=None)
    built = chain_svc._input_from_sealed_snapshot(sealed, "光模块", "盈利趋势")
    sheet = built["structured_fact_sheet"]
    assert "核心龙头近3年及近4期财务趋势与盈利周期诊断" in sheet
    assert "量价齐升" in sheet
    assert "Top 券商研报正文核心摘录" in sheet
    assert "1200万只" in sheet
    assert "二阶段缺口检测与定向补搜闭环" in sheet
    assert "CR3市占率突破55%" in sheet
    premise = chain_svc._premise_table(built, datetime(2026, 12, 20, 20, 30, tzinfo=SHANGHAI))
    assert "自动精读券商研报 1 篇" in premise
    assert "Pass 2 缺口定向补搜 +2 条" in premise
