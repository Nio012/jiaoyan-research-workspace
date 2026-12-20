from __future__ import annotations

import sqlite3
from pathlib import Path

from advisor.analysis.horizon_industry_flow import (
    compute_board_multi_horizon_metrics,
    compute_etf_multi_horizon_flows,
    enrich_industry_rows_multi_horizon,
    match_industry_etf_spec,
    parse_eastmoney_fflow_klines,
)
from advisor.web.db import ResearchDatabase


def _make_fake_etf_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE etf_meta (code TEXT PRIMARY KEY, name TEXT, category TEXT, sub_category TEXT);
        CREATE TABLE etf_daily (code TEXT, trade_date TEXT, shares REAL, nav REAL, aum REAL);
        CREATE TABLE index_daily (code TEXT, trade_date TEXT, close REAL);
        """
    )
    conn.execute("INSERT INTO etf_meta VALUES ('512480', '半导体ETF', '行业主题', '半导体/芯片')")
    conn.execute("INSERT INTO etf_meta VALUES ('510300', '沪深300ETF', '宽基', '大盘/沪深300')")
    conn.execute("INSERT INTO etf_meta VALUES ('513050', '中概互联网ETF', '宽基', '港股/跨境')")
    # 130 trading days synthetic monotonic series
    for i in range(130):
        d = f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}"
        # Semis: steady share inflow (100 -> 165 亿份), NAV 1.0 -> 1.26
        sh_semi = 100.0 + i * 0.5
        nav_semi = 1.0 + i * 0.002
        conn.execute("INSERT INTO etf_daily VALUES (?,?,?,?,?)", ("512480", d, sh_semi, nav_semi, sh_semi * nav_semi))
        # Broad: flat shares
        conn.execute("INSERT INTO etf_daily VALUES (?,?,?,?,?)", ("510300", d, 200.0, 4.0, 800.0))
        # QDII with shares in raw units (份) and latest day nav/aum=None (regression test for unit scaling)
        sh_qdii = (400.0 + i * 0.2) * 1e8
        nav_qdii = None if i == 129 else 1.2
        aum_qdii = None if i == 129 else (sh_qdii * 1.2 / 1e8)
        conn.execute("INSERT INTO etf_daily VALUES (?,?,?,?,?)", ("513050", d, sh_qdii, nav_qdii, aum_qdii))
        # HS300 index: 3800 -> 4058 (+6.8%)
        conn.execute("INSERT INTO index_daily VALUES (?,?,?)", ("sh000300", d, 3800.0 + i * 2.0))
    conn.commit()
    conn.close()
    return path


def test_parse_fflow_klines_and_compute_60_120d_metrics_with_crowding():
    # 120 days of synthetic steady uptrend + moderate crowding vs overheated crowded board
    steady_klines = []
    crowded_klines = []
    for i in range(120):
        d = f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}"
        # Steady: +24% over 120d, steady positive inflow, moderate recent volume (~55th pct)
        close_s = 1000.0 + i * 2.0
        amt_s = 104.0 if i >= 115 else 80.0 + (i % 15) * 4.0
        main_s = amt_s * 0.025 * 1e8  # +2.5% main ratio
        steady_klines.append(f"{d},{main_s},0,0,0,{main_s*0.6},2.5,0,0,0,1.5,{close_s},0.2")

        # Overheated crowded: huge spike in last 5 days volume & negative 5d inflow
        close_c = 1000.0 + (i * 4.5 if i >= 60 else i * 0.5)
        amt_c = 450.0 if i >= 115 else 50.0 + (i % 10) * 3.0
        main_c = (-amt_c * 0.03 if i >= 115 else amt_c * 0.01) * 1e8
        pct_c = -3.0 if i >= 115 else 1.0
        crowded_klines.append(f"{d},{main_c},0,0,0,{main_c*0.5},{pct_c},0,0,0,0.5,{close_c},0.5")

    parsed_s = parse_eastmoney_fflow_klines(steady_klines)
    parsed_c = parse_eastmoney_fflow_klines(crowded_klines)
    assert len(parsed_s) == 120

    hs300 = {"20d": 1.0, "60d": 3.0, "120d": 6.0}
    etf_pos = {"group": "半导体/芯片", "codes": ["512480"], "flows_yi": {"20d": 12.0, "60d": 35.0, "120d": 68.0}, "flow_pct": {"60d": 18.0, "120d": 35.0}}
    m_steady = compute_board_multi_horizon_metrics(parsed_s, hs300_returns=hs300, etf_group_info=etf_pos)
    m_crowded = compute_board_multi_horizon_metrics(parsed_c, hs300_returns=hs300)

    assert m_steady["return_60d"] > 0 and m_steady["return_120d"] > 0
    assert m_steady["rs_60d"] > 0 and m_steady["rs_120d"] > 0
    assert m_steady["etf_flow_60d_yi"] == 35.0
    assert m_steady["crowding_label"] == "配置舒适区"
    assert m_crowded["crowding_120d_pct"] >= 90.0
    assert m_crowded["crowding_label"] == "高拥挤预警"
    assert m_steady["horizon_score"] > m_crowded["horizon_score"]


def test_etf_db_multi_horizon_and_sqlite_cache_reuse(tmp_path: Path):
    etf_db = _make_fake_etf_db(tmp_path / "etf_flow.db")
    summary = compute_etf_multi_horizon_flows(etf_db)
    assert summary["available"] is True
    assert summary["benchmark_hs300"]["60d"] > 0
    assert abs(summary["category_summary"]["宽基"]["flows_yi"]["60d"]) < 200.0
    semi = summary["groups"]["半导体/芯片"]
    assert semi["flows_yi"]["60d"] > 20.0
    assert semi["flows_yi"]["120d"] > semi["flows_yi"]["60d"]
    assert match_industry_etf_spec("半导体")[0] == "半导体/芯片"

    # Seed SQLite industry_flow_daily and verify enrich reuses DB with zero remote calls
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    hist = [
        {
            "trade_date": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
            "close": 2000.0 + i * 3.0,
            "pct_chg": 0.2,
            "main_net_yi": 4.0,
            "super_large_net_yi": 2.5,
            "large_net_yi": 1.5,
            "main_net_pct": 1.8,
            "est_amount_yi": 180.0 + (i % 10) * 5.0,
        }
        for i in range(120)
    ]
    inserted = db.upsert_industry_flow_daily("BK1036", "半导体", hist)
    assert inserted == 120

    rows = [{"industry": "半导体", "board_code": "BK1036", "total_score": 52.0, "latest_change_pct": -0.5, "net_inflow": -1.2}]
    enriched, meta = enrich_industry_rows_multi_horizon(
        rows, db=db, etf_db_path=etf_db, fetch_remote_history=False
    )
    assert meta["formula_version"] == "v3_horizon_60_120d"
    assert meta["horizon_covered_count"] == 1
    assert meta["remote_fetched_count"] == 0
    row = enriched[0]
    assert row["formula_version"] == "v3_horizon_60_120d"
    assert row["short_term_score"] == 52.0
    assert row["etf_flow_60d_yi"] == semi["flows_yi"]["60d"]
    assert row["main_inflow_60d_yi"] == 240.0
    assert row["total_score"] > 65.0
