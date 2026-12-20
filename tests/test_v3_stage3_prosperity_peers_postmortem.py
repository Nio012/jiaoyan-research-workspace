from __future__ import annotations

from pathlib import Path

from advisor.analysis.industry_prosperity_and_peers import (
    compute_industry_quarterly_prosperity,
    summarize_peer_comp_rows,
)
from advisor.analysis.report_postmortem import evaluate_report_postmortem, refresh_stock_report_tracking
from advisor.web.db import ResearchDatabase
from http_smoke_helpers import LiveAdvisorServer


def test_industry_quarterly_prosperity_detects_active_restocking_cycle():
    samples = [
        {
            "code": "002138",
            "name": "顺络电子",
            "financials": [
                {"_owner": "002138", "report_date": "2026-06-30", "revenue_yoy_pct": 12.0, "profit_yoy_pct": 10.0, "gross_margin_pct": 33.0, "roe_pct": 11.0, "ocf_to_profit": 1.3},
                {"_owner": "002138", "report_date": "2026-09-30", "revenue_yoy_pct": 22.0, "profit_yoy_pct": 18.0, "gross_margin_pct": 34.5, "roe_pct": 12.5, "ocf_to_profit": 1.5},
            ],
            "balance": [
                {"report_date": "2026-06-30", "inventory_yoy_pct": 6.0, "debt_asset_ratio_pct": 45.0},
                {"report_date": "2026-09-30", "inventory_yoy_pct": 18.0, "debt_asset_ratio_pct": 46.0},
            ],
        },
        {
            "code": "300408",
            "name": "三环集团",
            "financials": [
                {"_owner": "300408", "report_date": "2026-06-30", "revenue_yoy_pct": 14.0, "profit_yoy_pct": 16.0, "gross_margin_pct": 42.0, "roe_pct": 10.0, "ocf_to_profit": 1.1},
                {"_owner": "300408", "report_date": "2026-09-30", "revenue_yoy_pct": 20.0, "profit_yoy_pct": 24.0, "gross_margin_pct": 43.2, "roe_pct": 11.5, "ocf_to_profit": 1.2},
            ],
            "balance": [
                {"report_date": "2026-06-30", "inventory_yoy_pct": 8.0, "debt_asset_ratio_pct": 22.0},
                {"report_date": "2026-09-30", "inventory_yoy_pct": 14.0, "debt_asset_ratio_pct": 23.0},
            ],
        },
    ]
    res = compute_industry_quarterly_prosperity(samples)
    assert res["available"] is True
    assert len(res["quarters"]) == 2
    assert res["inflection"]["revenue_yoy_latest_pct"] == 21.0
    assert res["inflection"]["revenue_yoy_accel_pp"] == 8.0
    assert "主动补库" in res["cycle_stage"]


def test_peer_comp_summary_computes_relative_valuation_and_margins():
    peers = [
        {"code": "002138", "name": "顺络电子", "is_target": True, "pe_ttm": 27.0, "gross_margin_pct": 34.2, "roe_pct": 12.0},
        {"code": "300408", "name": "三环集团", "is_target": False, "pe_ttm": 32.0, "gross_margin_pct": 42.5, "roe_pct": 10.5},
        {"code": "000636", "name": "风华高科", "is_target": False, "pe_ttm": 36.0, "gross_margin_pct": 18.0, "roe_pct": 4.2},
    ]
    out = summarize_peer_comp_rows("002138.SZ", "元件", peers)
    assert out["available"] is True
    assert out["peer_median"]["pe_ttm"] == 32.0
    assert out["target_relative"]["pe_vs_peer_median_pct"] == -15.6
    assert out["target_relative"]["roe_vs_median_pp"] == 1.5


def test_report_postmortem_60_120d_returns_excess_and_api_roundtrip(tmp_path: Path):
    # 130 trading days: stock +25% at 60d, +40% at 120d; HS300 +5% at 60d, +10% at 120d
    stock_bars = []
    bench_bars = []
    for i in range(130):
        d = f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}"
        s_price = 10.0 * (1.25 if i == 60 else (1.40 if i == 120 else 1.0 + i * 0.003))
        b_price = 4000.0 * (1.05 if i == 60 else (1.10 if i == 120 else 1.0 + i * 0.0008))
        stock_bars.append({"date": d, "close": round(s_price, 3)})
        bench_bars.append({"date": d, "close": round(b_price, 2)})

    pm = evaluate_report_postmortem("2026-01-01", stock_bars, bench_bars)
    assert pm["ret_60d"] == 25.0
    assert pm["ret_120d"] == 40.0
    assert pm["excess_60d"] == 20.0
    assert pm["excess_120d"] == 30.0
    assert "120D闭环" in pm["status"]

    # Live HTTP roundtrip for /api/reports/tracking & /api/reports/tracking/refresh
    with LiveAdvisorServer(tmp_path) as srv:
        srv.db.save_stock_deep_dive_report({
            "stock_code": "002138.SZ",
            "stock_name": "顺络电子",
            "report_date": "2026-12-20",
            "report_markdown": "# 顺络电子",
            "report_json": {},
            "source_list": [],
            "model_name": "test",
            "prompt_version": "1.0",
        })
        code, refreshed = srv.post_json("/api/reports/tracking/refresh", {})
        assert code == 200 and refreshed["updated"] == 1
        code, tracked = srv.get_json("/api/reports/tracking?type=stock")
        assert code == 200 and len(tracked) == 1
        assert tracked[0]["subject_code"] == "002138.SZ"
