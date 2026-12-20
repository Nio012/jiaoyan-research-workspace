from __future__ import annotations

from advisor.analysis.stock_quant_anchors import (
    compute_chip_and_supply_check,
    compute_eps_revision,
    compute_lookahead_free_valuation_percentiles,
)


def test_valuation_percentiles_strictly_lookahead_free_by_notice_date():
    # 2024 annual EPS=1.0 (noticed 2025-03-20), 2025 annual EPS=2.0 (noticed 2026-04-20)
    financials = [
        {"report_date": "2024-12-31", "notice_date": "2025-03-20", "eps": 1.0, "bps": 5.0},
        {"report_date": "2025-12-31", "notice_date": "2026-04-20", "eps": 2.0, "bps": 6.0},
    ]
    # Price stays constant at 20.0 across both dates
    klines = [
        {"date": "2026-04-15", "close": 20.0},
        {"date": "2026-04-19", "close": 20.0},
        {"date": "2026-04-20", "close": 20.0},
    ]
    res_before = compute_lookahead_free_valuation_percentiles(klines[:2], financials)
    res_after = compute_lookahead_free_valuation_percentiles(klines, financials)

    # On 2026-04-19 (one day before 2025 annual notice_date), PE MUST use 2024 EPS=1.0 -> PE=20.0
    assert res_before["lookahead_free"] is True
    assert res_before["current_pe_ttm"] == 20.0
    assert res_before["latest_financial_report"] == "2024-12-31"
    # On 2026-04-20 (on notice_date), PE switches to 2025 EPS=2.0 -> PE=10.0
    assert res_after["current_pe_ttm"] == 10.0
    assert res_after["latest_financial_report"] == "2025-12-31"
    assert res_after["pe_ttm_3y"]["percentile"] <= 40.0


def test_eps_revision_90d_dedups_per_broker_and_flags_upgrade():
    reports = [
        # Recent 90d (as_of=2026-12-20 -> >= 2026-09-21)
        {"publish_date": "2026-12-01", "org": "中信证券", "eps_this_year": 1.60, "eps_next_year": 2.10, "rating": "买入"},
        {"publish_date": "2026-11-10", "org": "中信证券", "eps_this_year": 1.50, "eps_next_year": 1.95, "rating": "买入"},  # older same org ignored
        {"publish_date": "2026-11-20", "org": "国泰君安", "eps_this_year": 1.64, "eps_next_year": 2.14, "rating": "增持"},
        # Prior 91-210d
        {"publish_date": "2026-08-15", "org": "中信证券", "eps_this_year": 1.45, "eps_next_year": 1.90, "rating": "买入"},
        {"publish_date": "2026-08-01", "org": "国泰君安", "eps_this_year": 1.47, "eps_next_year": 1.92, "rating": "增持"},
    ]
    rev = compute_eps_revision(reports, as_of_date="2026-12-20")
    assert rev["available"] is True
    assert rev["recent_90d_orgs"] == 2
    assert rev["this_year_eps_recent_90d"] == 1.62
    assert rev["next_year_revision_pct"] > 10.0
    assert "显著上修" in rev["revision_label"]


def test_chip_and_supply_120d_flags_unlock_and_margin_crowding():
    unlocks = [
        {"free_date": "2027-02-15", "total_ratio_pct": 8.5, "lift_market_cap_wan": 180000.0, "share_type": "首发原股东限售股份"},
        {"free_date": "2025-05-01", "total_ratio_pct": 12.0, "lift_market_cap_wan": 200000.0, "share_type": "历史已解禁"},
    ]
    holders = [
        {"end_date": "2026-11-30", "holder_num": 95000, "change_pct": 14.5},
        {"end_date": "2026-09-30", "holder_num": 83000, "change_pct": 4.0},
        {"end_date": "2026-06-30", "holder_num": 80000, "change_pct": -1.0},
        {"end_date": "2026-03-31", "holder_num": 75000, "change_pct": -2.0},
    ]
    margins = [{"date": f"2026-10-{i:02d}", "rzye_yi": 5.0 + i * 0.1} for i in range(1, 31)] + [
        {"date": f"2026-11-{i:02d}", "rzye_yi": 8.0 + i * 0.15} for i in range(1, 31)
    ]
    chip = compute_chip_and_supply_check(unlocks, holders, margins, as_of_date="2026-12-20")
    assert len(chip["upcoming_unlocks_120d"]) == 1
    assert chip["upcoming_unlock_total_ratio_pct"] == 8.5
    assert chip["risk_level"] == "高供给/筹码风险预警"
    assert any("限售股解禁" in a for a in chip["risk_alerts"])
    assert any("股东户数大幅上升" in a for a in chip["risk_alerts"])
    assert any("融资余额" in a for a in chip["risk_alerts"])


def test_unlock_decimal_ratio_normalized_and_watchlist_quant_route(tmp_path):
    from advisor.analysis import stock_quant_anchors as sqa
    from http_smoke_helpers import LiveAdvisorServer

    # Verify decimal ratio (0.3378) -> 33.78%
    orig_get = sqa._http_get_json
    try:
        sqa._http_get_json = lambda *a, **kw: {
            "result": {
                "data": [
                    {
                        "FREE_DATE": "2027-01-27 00:00:00",
                        "CURRENT_FREE_SHARES": 152119.8,
                        "LIFT_MARKET_CAP": 6294717.0,
                        "TOTAL_RATIO": 0.0224,
                        "FREE_RATIO": 0.3378,
                        "FREE_SHARES_TYPE": "首发机构配售股份",
                    }
                ]
            }
        }
        rows = sqa.fetch_stock_unlock_schedule("688825.SH")
        assert rows[0]["total_ratio_pct"] == 2.24
        assert rows[0]["free_ratio_pct"] == 33.78
        chip = compute_chip_and_supply_check(rows, [], [], as_of_date="2026-12-20")
        assert chip["upcoming_unlock_free_ratio_pct"] == 33.78
        assert any("占流通盘 33.78%" in a for a in chip["risk_alerts"])
    finally:
        sqa._http_get_json = orig_get

    with LiveAdvisorServer(tmp_path) as srv:
        code, res = srv.post_json("/api/watchlist/quant-check", {"codes": ["688825.SH"]})
        assert code == 200 and "688825.SH" in res["results"]
