from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from advisor.backtest import (
    BacktestDataFeed,
    BacktestEngine,
    BaseStrategy,
    PanelData,
    StrategyRegistry,
    StrategySpec,
    run_backtest_comparison,
)
from advisor.backtest.nl_parser import compile_nl_strategy, parse_nl_strategy_heuristic
from http_smoke_helpers import LiveAdvisorServer


def _make_panel(days: int = 80) -> PanelData:
    dates = [f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(days)]
    a_px = [1.0 if i < 10 else 1.5 for i in range(days)]
    b_px = [1.0 + i * 0.005 for i in range(days)]
    bond_px = [1.0 + i * 0.0002 for i in range(days)]
    bench_px = [4000.0 + i * 2.0 for i in range(days)]
    return PanelData(
        dates=dates,
        assets={
            "AAA": {"code": "AAA", "name": "脉冲资产A", "category": "行业主题", "sub_category": "科技", "asset_type": "etf"},
            "BBB": {"code": "BBB", "name": "稳健资产B", "category": "行业主题", "sub_category": "芯片", "asset_type": "etf"},
            "511090": {"code": "511090", "name": "30年国债ETF", "category": "宽基", "sub_category": "债券/防御", "asset_type": "etf"},
        },
        close={"AAA": a_px, "BBB": b_px, "511090": bond_px},
        daily_flow_yi={"AAA": [10.0 if i == 10 else 0.0 for i in range(days)], "BBB": [2.0] * days, "511090": [0.0] * days},
        aum_yi={"AAA": [100.0] * days, "BBB": [100.0] * days, "511090": [100.0] * days},
        benchmark_close=bench_px,
        market_series={"broad_daily_flow_yi": [5.0] * days, "sector_daily_flow_yi": [-5.0] * days},
    )


def _create_synthetic_etf_db(db_path: Path, days: int = 90) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE etf_meta (code TEXT PRIMARY KEY, name TEXT, category TEXT, sub_category TEXT);
        CREATE TABLE etf_daily (
            code TEXT, trade_date TEXT, shares REAL, nav REAL, acc_nav REAL, aum REAL,
            PRIMARY KEY (code, trade_date)
        );
        CREATE TABLE index_daily (code TEXT, trade_date TEXT, close REAL, PRIMARY KEY (code, trade_date));
        """
    )
    conn.executemany(
        "INSERT INTO etf_meta VALUES (?, ?, ?, ?)",
        [
            ("510300", "沪深300ETF", "宽基", "沪深300"),
            ("511090", "30年国债ETF", "宽基", "债券/防御"),
            ("588200", "科创芯片ETF", "行业主题", "半导体"),
            ("515880", "通信ETF", "行业主题", "通信"),
            ("512050", "A500ETF", "宽基", "中证A500"),
        ],
    )
    dates = [f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(days)]
    for i, d in enumerate(dates):
        conn.execute("INSERT INTO index_daily VALUES (?, ?, ?)", ("sh000300", d, 4000.0 + i * 3.0))
        conn.execute("INSERT INTO etf_daily VALUES (?, ?, ?, ?, ?, ?)", ("510300", d, 500.0 + i * 0.5, 4.0 + i * 0.004, 4.0 + i * 0.004, 2000.0 + i * 2.0))
        conn.execute("INSERT INTO etf_daily VALUES (?, ?, ?, ?, ?, ?)", ("511090", d, 100.0 + i * 0.2, 1.0 + i * 0.0003, 1.0 + i * 0.0003, 100.0 + i * 0.2))
        conn.execute("INSERT INTO etf_daily VALUES (?, ?, ?, ?, ?, ?)", ("588200", d, 120.0 + i * 1.0, 1.0 + i * 0.006, 1.0 + i * 0.006, 120.0 + i * 1.5))
        # 515880: listed from day 10 (days 0..9 unlisted), and has 12 data gap days (40..51)
        if i >= 10 and not (40 <= i <= 51):
            conn.execute("INSERT INTO etf_daily VALUES (?, ?, ?, ?, ?, ?)", ("515880", d, 80.0 + i * 0.5, 1.0 + i * 0.004, 1.0 + i * 0.004, 80.0 + i * 0.8))
        # 512050: missing last day (data gap, not suspension)
        if i < days - 1:
            conn.execute("INSERT INTO etf_daily VALUES (?, ?, ?, ?, ?, ?)", ("512050", d, 150.0 + i * 0.3, 1.0 + i * 0.002, 1.0 + i * 0.002, 150.0 + i * 0.5))
    conn.commit()
    conn.close()


def test_backtest_engine_enforces_strict_t_plus_1_and_fee_drag():
    panel = _make_panel(40)

    class SpikeChaser(BaseStrategy):
        def target_weights(self, p: PanelData, idx: int):
            return ({"AAA": 1.0}, "追涨A") if idx >= 10 else ({}, "空仓")

    StrategyRegistry.register("test_spike_chaser", SpikeChaser)
    engine = BacktestEngine()
    res_zero_fee = engine.run(
        panel,
        StrategySpec(name="追涨无费", strategy_type="test_spike_chaser", rebalance_days=1, fee_bps=0.0),
        warmup_days=0,
    )
    res_with_fee = engine.run(
        panel,
        StrategySpec(name="追涨含费", strategy_type="test_spike_chaser", rebalance_days=1, fee_bps=50.0),
        warmup_days=0,
    )

    assert res_zero_fee["metrics"]["total_return_pct"] == 0.0
    assert res_with_fee["metrics"]["total_return_pct"] < 0.0
    assert res_with_fee["metrics"]["total_fee_drag_pct"] > 0.0
    assert res_zero_fee["lookahead_free"] is True


def test_backtest_market_gate_switches_to_defensive_bond():
    panel = _make_panel(80)
    spec = StrategySpec(
        name="门禁防御测试",
        strategy_type="rule",
        universe="sector_etf",
        rebalance_days=10,
        top_n=1,
        market_gates=[{"factor": "sector_flow_20d_yi", "op": ">", "value": 0}],
        defensive_asset="511090",
        defensive_weight=0.0,
        fee_bps=0.0,
    )
    res = BacktestEngine().run(panel, spec, warmup_days=20)
    assert res["rebalance_count"] >= 1
    first_holdings = res["rebalances"][0]["holdings"]
    assert first_holdings == [{"code": "511090", "name": "30年国债ETF", "weight_pct": 100.0}]
    assert res["metrics"]["total_return_pct"] > 0.0


def test_backtest_blocks_limit_up_buy_limit_down_sell_and_suspension_with_stamp_duty():
    days = 15
    dates = [f"2026-06-{i + 1:02d}" for i in range(days)]
    close = [10.0, 10.0, 11.0, 11.0, 12.1, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    open_ = [10.0, 10.0, 11.0, 11.0, 11.0, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    high_ = [10.0, 10.0, 11.0, 11.0, 12.1, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    low_ = [10.0, 10.0, 11.0, 11.0, 11.0, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    trad = [True] * days
    trad[6] = False

    panel = PanelData(
        dates=dates,
        assets={"600001.SH": {"code": "600001.SH", "name": "主板测试股", "category": "自定义", "sub_category": "", "asset_type": "stock"}},
        close={"600001.SH": close},
        open_px={"600001.SH": open_},
        high_px={"600001.SH": high_},
        low_px={"600001.SH": low_},
        tradable={"600001.SH": trad},
        benchmark_close=[4000.0] * days,
        adjustment_method="个股后复权(HFQ)",
    )

    class ScriptedStrategy(BaseStrategy):
        def target_weights(self, p: PanelData, idx: int):
            if idx in (1, 3):
                return {"600001.SH": 1.0}, "buy"
            if idx in (5, 7, 9):
                return {}, "sell"
            return ({"600001.SH": 1.0} if idx in (4, 6, 8) else {}), "hold"

    StrategyRegistry.register("test_a_share_rules", ScriptedStrategy)
    res = BacktestEngine().run(
        panel,
        StrategySpec(name="A股规则严测", strategy_type="test_a_share_rules", rebalance_days=1, fee_bps=0.0),
        warmup_days=0,
    )
    reasons = [b["reason"] for b in res["blocked_orders"]]
    assert any("一字涨停" in r for r in reasons)
    assert any("停牌" in r for r in reasons)
    assert any("一字跌停" in r for r in reasons)
    assert res["metrics"]["stamp_duty_drag_pct"] == 0.05
    assert -1.2 <= res["metrics"]["total_return_pct"] <= -0.9
    # Short sample (<60 days) must NOT emit annualized metrics
    assert res["metrics"]["cagr_pct"] is None
    assert res["metrics"]["sharpe"] is None


def test_p0_n1_blocked_sell_never_creates_implicit_leverage():
    """N1 回归：旧仓 A 70% 停牌卖不出 + B 20%，目标信号 B 40% + C 40%，总权重不得超 100%。"""
    days = 15
    dates = [f"2026-07-{i + 1:02d}" for i in range(days)]
    flat = [10.0] * days
    trad_a = [True] * days
    trad_a[3] = False  # day 3: A suspended when sell executes!

    panel = PanelData(
        dates=dates,
        assets={
            "600001.SH": {"code": "600001.SH", "name": "股票A", "category": "自定义", "sub_category": "", "asset_type": "stock"},
            "600002.SH": {"code": "600002.SH", "name": "股票B", "category": "自定义", "sub_category": "", "asset_type": "stock"},
            "600003.SH": {"code": "600003.SH", "name": "股票C", "category": "自定义", "sub_category": "", "asset_type": "stock"},
        },
        close={"600001.SH": flat, "600002.SH": flat, "600003.SH": flat},
        open_px={"600001.SH": flat, "600002.SH": flat, "600003.SH": flat},
        high_px={"600001.SH": flat, "600002.SH": flat, "600003.SH": flat},
        low_px={"600001.SH": flat, "600002.SH": flat, "600003.SH": flat},
        tradable={"600001.SH": trad_a, "600002.SH": [True] * days, "600003.SH": [True] * days},
        benchmark_close=[4000.0] * days,
    )

    class RotationWhenASuspended(BaseStrategy):
        def target_weights(self, p: PanelData, idx: int):
            if idx <= 1:
                return {"600001.SH": 0.70, "600002.SH": 0.20}, "初始建仓"
            return {"600002.SH": 0.40, "600003.SH": 0.40}, "清A买BC"

    StrategyRegistry.register("test_n1_no_leverage", RotationWhenASuspended)
    res = BacktestEngine().run(
        panel,
        StrategySpec(name="N1防隐性杠杆", strategy_type="test_n1_no_leverage", rebalance_days=1, fee_bps=0.0),
        warmup_days=0,
    )
    # Inspect the rebalance executed on day 3 (2026-07-04)
    day3_rb = next(rb for rb in res["rebalances"] if rb["exec_date"] == "2026-07-04")
    total_w = sum(h["weight_pct"] for h in day3_rb["holdings"])
    assert total_w <= 100.01
    assert day3_rb["cash_pct"] >= 0.0
    w_map = {h["code"]: h["weight_pct"] for h in day3_rb["holdings"]}
    # A locked at 70%, remaining cash 10% split proportionally between B (+20% desired) and C (+40% desired) -> +3.33% and +6.67%
    assert w_map["600001.SH"] == 70.0
    assert 23.0 <= w_map["600002.SH"] <= 23.6
    assert 6.4 <= w_map["600003.SH"] <= 7.0


def test_p0_fixed_weights_code_normalization_and_missing_key_warnings():
    """上轮第1条回归：300308 <-> 300308.SZ、588200.SH <-> 588200 双向匹配，缺失键必报警告或错误。"""
    days = 25
    dates = [f"2026-08-{i + 1:02d}" for i in range(days)]
    px_a = [10.0 * (1.01 ** i) for i in range(days)]
    px_b = [2.0 * (1.005 ** i) for i in range(days)]
    panel = PanelData(
        dates=dates,
        assets={
            "300308.SZ": {"code": "300308.SZ", "name": "中际旭创", "category": "自定义", "sub_category": "", "asset_type": "stock"},
            "588200": {"code": "588200", "name": "科创芯片ETF", "category": "行业主题", "sub_category": "芯片", "asset_type": "etf"},
        },
        close={"300308.SZ": px_a, "588200": px_b},
        benchmark_close=[4000.0] * days,
    )
    # Write stock without suffix ("300308"), ETF with suffix ("588200.SH"), plus a nonexistent code
    spec = StrategySpec(
        name="代码归一化测试",
        strategy_type="fixed_weights",
        universe="custom",
        fixed_weights={"300308": 0.4, "588200.SH": 0.3, "999999": 0.2},
        rebalance_days=10,
        fee_bps=0.0,
    )
    res = BacktestEngine().run(panel, spec, warmup_days=0)
    assert "error" not in res
    holds = {h["code"]: h["weight_pct"] for h in res["rebalances"][0]["holdings"]}
    assert holds["300308.SZ"] == 40.0
    assert holds["588200"] == 30.0
    assert any("999999" in w for w in res["warnings"])

    # All codes missing -> must error instead of silently returning 100% cash
    spec_bad = StrategySpec(
        name="全缺失测试",
        strategy_type="fixed_weights",
        universe="custom",
        fixed_weights={"999999": 0.5},
        rebalance_days=10,
    )
    res_bad = BacktestEngine().run(panel, spec_bad, warmup_days=0)
    assert "error" in res_bad and "999999" in res_bad["error"]


def test_p1_day1_alignment_no_benchmark_shift_and_missing_benchmark_none():
    """上轮第2条 + N3 回归：100% 持有与基准完全同涨幅标的，超额必须为 0.0%；基准缺失输出 None 而非 0%。"""
    days = 70
    dates = [f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(days)]
    px = [10.0 * (1.005 ** i) for i in range(days)]
    # Case 1: t1_open (all assets have open == prev close)
    open_same_prev = [px[0]] + px[:-1]
    panel_open = PanelData(
        dates=dates,
        assets={"600001.SH": {"code": "600001.SH", "name": "同步股", "category": "自定义", "sub_category": "", "asset_type": "stock"}},
        close={"600001.SH": px},
        open_px={"600001.SH": open_same_prev},
        high_px={"600001.SH": px},
        low_px={"600001.SH": open_same_prev},
        benchmark_close=[v * 400.0 for v in px],
    )
    spec = StrategySpec(name="满仓同步", strategy_type="fixed_weights", fixed_weights={"600001.SH": 1.0}, rebalance_days=60, fee_bps=0.0)
    res_open = BacktestEngine().run(panel_open, spec, warmup_days=0)
    assert res_open["execution_mode"] == "t1_open"
    assert abs(res_open["metrics"]["excess_return_pct"]) < 0.01

    # Case 2: t1_close (ETF without open_px)
    panel_close = PanelData(
        dates=dates,
        assets={"588200": {"code": "588200", "name": "同步ETF", "category": "行业主题", "sub_category": "", "asset_type": "etf"}},
        close={"588200": px},
        benchmark_close=[v * 400.0 for v in px],
    )
    spec_etf = StrategySpec(name="满仓同步ETF", strategy_type="fixed_weights", fixed_weights={"588200": 1.0}, rebalance_days=60, fee_bps=0.0)
    res_close = BacktestEngine().run(panel_close, spec_etf, warmup_days=0)
    assert res_close["execution_mode"] == "t1_close"
    assert abs(res_close["metrics"]["excess_return_pct"]) < 0.01

    # Case 3 (N3): benchmark_close all None -> benchmark_return_pct & excess_return_pct MUST be None
    panel_no_bench = PanelData(
        dates=dates,
        assets={"588200": {"code": "588200", "name": "无基准ETF", "category": "行业主题", "sub_category": "", "asset_type": "etf"}},
        close={"588200": px},
        benchmark_close=[None] * days,
    )
    res_nb = BacktestEngine().run(panel_no_bench, spec_etf, warmup_days=0)
    assert res_nb["metrics"]["benchmark_return_pct"] is None
    assert res_nb["metrics"]["excess_return_pct"] is None
    assert all(v is None for v in res_nb["curve"]["benchmark_nav"])


def test_p1_factor_window_strict_full_length_and_auto_warmup_and_cash_metrics():
    """上轮第3、4、5条回归：因子窗口不足返 None；自动按最大因子回看预热；输出 avg_cash_pct/max_cash_pct。"""
    panel = _make_panel(140)
    # idx=70 has only 71 points -> 120d factors MUST return None (not partial 71-day sum)
    assert panel.factor_value("BBB", 70, "flow_120d_yi") is None
    assert panel.factor_value("BBB", 70, "flow_120d_pct") is None
    assert panel.factor_value("BBB", 70, "ret_120d") is None
    assert panel.market_factor(5, "broad_flow_20d_yi") is None
    assert panel.market_factor(19, "broad_flow_20d_yi") == 100.0
    assert panel.factor_value("BBB", 120, "flow_120d_yi") is not None

    # Auto warmup from ret_120d -> first rebalance happens at idx >= 120, never empty
    spec = StrategySpec(
        name="120D自动预热与单仓上限",
        strategy_type="rule",
        universe="sector_etf",
        rebalance_days=5,
        top_n=1,
        max_single_weight=0.40,
        rank_factors=[{"factor": "ret_120d", "weight": 1.0}],
        fee_bps=0.0,
    )
    assert spec.required_warmup_days() == 120
    res = BacktestEngine().run(panel, spec)  # warmup_days=None -> auto 120
    assert res["warmup_days"] == 120
    assert res["rebalances"][0]["holdings"], "自动预热后首次调仓不应为空仓"
    assert res["metrics"]["avg_cash_pct"] >= 59.0
    assert res["metrics"]["max_cash_pct"] >= 59.0


def test_p1_n2_mixed_stock_and_etf_unifies_execution_to_t1_close():
    """N2 回归：混合组合（个股有 open_px + ETF 无 open_px）必须统一按 t1_close 执行，不允许两条腿错位一天。"""
    days = 25
    dates = [f"2026-09-{i + 1:02d}" for i in range(days)]
    px = [10.0 + i * 0.1 for i in range(days)]
    panel = PanelData(
        dates=dates,
        assets={
            "300308.SZ": {"code": "300308.SZ", "name": "中际旭创", "category": "自定义", "sub_category": "", "asset_type": "stock"},
            "588200": {"code": "588200", "name": "科创芯片ETF", "category": "行业主题", "sub_category": "", "asset_type": "etf"},
        },
        close={"300308.SZ": px, "588200": px},
        open_px={"300308.SZ": px, "588200": [None] * days},
        benchmark_close=[4000.0] * days,
    )
    spec = StrategySpec(
        name="混合组合统一口径",
        strategy_type="fixed_weights",
        universe="custom",
        fixed_weights={"300308.SZ": 0.5, "588200": 0.5},
        rebalance_days=10,
        fee_bps=0.0,
    )
    res = BacktestEngine().run(panel, spec, warmup_days=0)
    assert res["execution_mode"] == "t1_close"
    assert any("统一采用 T+1 收盘价" in w for w in res["warnings"])


def test_p1_nl_parser_five_regression_cases_and_llm_whitelist():
    """上轮第6条回归：NL 解析器 5 处误解析 + LLM 幻觉因子白名单拦截。"""
    # 1. Window (60日) vs Rebalance (每20日调仓)
    s1 = parse_nl_strategy_heuristic("行业ETF 60日资金流前3，每20日调仓")
    assert s1["rebalance_days"] == 20
    assert s1["rank_factors"][0]["factor"] == "flow_60d_pct"

    # 2. Rebalance number (20) must not pollute default factor window (60)
    s2 = parse_nl_strategy_heuristic("每20日调仓，按资金流选前3")
    assert s2["rebalance_days"] == 20
    assert s2["rank_factors"][0]["factor"] == "flow_60d_pct"

    # 3. Chinese adjacent to 6-digit codes + "各一半"
    s3 = parse_nl_strategy_heuristic("持有300308和300502各一半，每30日再平衡")
    assert s3["strategy_type"] == "fixed_weights"
    assert s3["fixed_weights"] == {"300308": 0.5, "300502": 0.5}
    assert s3["rebalance_days"] == 30

    # 4. "沪深300趋势向上" market gate recognized
    s4 = parse_nl_strategy_heuristic("沪深300趋势向上时满仓行业ETF前3，每20日调仓")
    assert any(g["factor"] == "hs300_ret_60d" and g["op"] == ">" for g in s4["market_gates"])

    # 5. LLM returns hallucinated factor -> rejected & falls back to heuristic with warning
    class _FakeLLM:
        def complete(self, *args, **kwargs):
            return (
                '{"name":"幻觉策略","strategy_type":"rule","universe":"sector_etf","rebalance_days":20,"top_n":3,"rank_factors":[{"factor":"magic_alpha_99d","weight":1.0}]}',
                {},
            )

    class _FakeDB:
        def get_profile(self, pid):
            return {"id": pid, "provider": "openai_compatible", "model": "gpt-fake", "base_url": "http://localhost", "enabled": True}

    class _FakeSecrets:
        def get(self, key):
            return "fake-key"

    compiled = compile_nl_strategy(
        "每20日调仓，从行业ETF选60D资金流前3",
        db=_FakeDB(),
        secrets=_FakeSecrets(),
        client=_FakeLLM(),
        profile_id="p1",
    )
    assert compiled["compiler"] == "heuristic_fallback_invalid_llm_factors"
    assert any("magic_alpha_99d" in w for w in compiled["unparsed_warnings"])
    assert compiled["spec"]["rank_factors"][0]["factor"] == "flow_60d_pct"


def test_p2_n6_st_limit_5pct_mdd_zero_full_rebalances_and_spec_validation():
    """N6 回归：ST 5% 涨停拦截、MDD=0 显示 None、调仓记录不截断、超 5 策略报错、from_dict 严格校验。"""
    days = 40
    dates = [f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(days)]
    # Monotonic non-decreasing stock with a +5% one-word limit-up on day 2
    close = [10.0, 10.0, 10.5] + [10.5 + (i - 2) * 0.05 for i in range(3, days)]
    open_ = [10.0, 10.0, 10.5] + [10.5 + (i - 2) * 0.05 for i in range(3, days)]
    panel = PanelData(
        dates=dates,
        assets={"600009.SH": {"code": "600009.SH", "name": "*ST测试", "category": "自定义", "sub_category": "", "asset_type": "stock"}},
        close={"600009.SH": close},
        open_px={"600009.SH": open_},
        high_px={"600009.SH": close},
        low_px={"600009.SH": open_},
        benchmark_close=[4000.0] * days,
    )

    class AlwaysBuyEveryDay(BaseStrategy):
        def target_weights(self, p: PanelData, idx: int):
            if idx == 1:
                return {"600009.SH": 1.0}, "冲ST涨停"
            if idx == 2:
                return {"600009.SH": 0.5}, "半仓"
            return ({"600009.SH": 0.6} if idx % 2 == 0 else {"600009.SH": 0.4}), "高频调仓"

    StrategyRegistry.register("test_st_and_full_rb", AlwaysBuyEveryDay)
    res = BacktestEngine().run(
        panel,
        StrategySpec(name="ST与完整调仓", strategy_type="test_st_and_full_rb", rebalance_days=1, fee_bps=0.0),
        warmup_days=0,
    )
    assert any("一字涨停" in b["reason"] and "5%" in b["reason"] for b in res["blocked_orders"])
    # >30 rebalances must NOT be silently truncated to 30
    assert res["rebalance_count"] > 30
    assert len(res["rebalances"]) == res["rebalance_count"]
    # Monotonic uptrend with 0 fee -> MDD == 0 -> max_drawdown_period is None
    if res["metrics"]["max_drawdown_pct"] == 0.0:
        assert res["metrics"]["max_drawdown_period"] is None

    # >5 strategies must raise ValueError instead of silently slicing [:5]
    with pytest.raises(ValueError, match="最多同时对比 5 条"):
        run_backtest_comparison([{"name": f"S{i}"} for i in range(6)])

    # Invalid StrategySpec fields must raise clear ValueError
    with pytest.raises(ValueError, match="rebalance_days"):
        StrategySpec.from_dict({"rebalance_days": "not_a_number"})
    with pytest.raises(ValueError, match="fixed_weights"):
        StrategySpec.from_dict({"fixed_weights": {"300308": -0.2}})


def test_p2_data_feed_etf_missing_gap_not_suspended_and_hfq_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """N5 + 上轮第7、9条回归：ETF 偶发缺净值标 missing_gap 不按停牌锁仓；个股 HFQ 本地缓存生效。"""
    db_path = tmp_path / "etf_flow.db"
    _create_synthetic_etf_db(db_path, days=90)

    feed = BacktestDataFeed(project_root=tmp_path, etf_db_path=db_path)
    panel = feed.load_etf_universe()
    assert panel.day_status("515880", 5) == "unlisted"
    assert panel.day_status("515880", 40) == "missing_gap"
    assert panel.tradable["515880"][5] is False
    assert panel.tradable["515880"][40] is True  # missing_gap carries forward & does not lock as suspension
    assert any("数据缺口" in w for w in panel.warnings)

    # Custom stock HFQ disk cache: second call must hit cache without calling network again
    monkeypatch.setenv("ADVISOR_DATA_MODE", "live")
    fake_bars = [
        {"date": f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}", "open": 10.0, "close": 10.0 + i * 0.1, "high": 10.5 + i * 0.1, "low": 9.8, "volume": 10000}
        for i in range(40)
    ]
    with patch("advisor.backtest.data_feed.fetch_stock_daily_klines", return_value=fake_bars) as mock_fetch:
        p1 = feed.load_custom_assets(["300308.SZ"])
        p2 = feed.load_custom_assets(["300308.SZ"])
        assert "300308.SZ" in p1.close
        assert sum(1 for v in p1.close["300308.SZ"] if v is not None) >= 40
        assert "300308.SZ" in p2.close
        # Only fetched once; second call hits local HFQ cache (benchmark came from local etf_flow.db)
        assert mock_fetch.call_count == 1


def test_http_backtest_end_to_end_run_and_validation(tmp_path: Path):
    """上轮第7条回归：真实 ThreadingHTTPServer 端到端测试 /api/backtest/templates, /parse-nl, /run, /strategies。"""
    db_path = tmp_path / "etf_flow.db"
    _create_synthetic_etf_db(db_path, days=90)

    old_env = os.environ.get("ETF_FLOW_DB_PATH")
    os.environ["ETF_FLOW_DB_PATH"] = str(db_path)
    try:
        with LiveAdvisorServer(tmp_path) as srv:
            code, tpl = srv.get_json("/api/backtest/templates")
            assert code == 200 and len(tpl["templates"]) >= 4
            # Builtin template 1 should be the positive-return resonance template, not the negative-return 60D flow-only template
            assert "共振" in tpl["templates"][0]["name"]

            code, parsed = srv.post_json("/api/backtest/parse-nl", {"text": "行业ETF 60日资金流前2，每20日调仓"})
            assert code == 200
            assert parsed["spec"]["rebalance_days"] == 20
            assert parsed["spec"]["rank_factors"][0]["factor"] == "flow_60d_pct"

            code, run_res = srv.post_json(
                "/api/backtest/run",
                {"strategies": [parsed["spec"]]},
            )
            assert code == 200
            r0 = run_res["results"][0]
            assert "error" not in r0
            assert r0["execution_mode"] == "t1_close"
            assert "avg_cash_pct" in r0["metrics"]
            assert "stamp_duty_drag_pct" in r0["metrics"]
            assert "现存" in run_res["bias_notice"]

            # >5 strategies must return 400
            code_err, err_body = srv.post_json(
                "/api/backtest/run",
                {"strategies": [parsed["spec"]] * 6},
            )
            assert code_err == 400 and "最多同时对比 5 条" in err_body.get("error", "")

            # Save & delete roundtrip
            code, saved = srv.post_json("/api/backtest/strategies", {"name": "我的自研轮动", "spec": parsed["spec"]})
            assert code == 201 and saved["item"]["name"] == "我的自研轮动"
            sid = saved["item"]["id"]

            code, deleted = srv.delete_json(f"/api/backtest/strategies/{sid}")
            assert code == 200 and deleted["deleted"] is True
    finally:
        if old_env is None:
            os.environ.pop("ETF_FLOW_DB_PATH", None)
        else:
            os.environ["ETF_FLOW_DB_PATH"] = old_env
