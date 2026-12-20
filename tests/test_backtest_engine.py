from __future__ import annotations

from pathlib import Path

from advisor.backtest import (
    BacktestEngine,
    BaseStrategy,
    PanelData,
    StrategyRegistry,
    StrategySpec,
)
from advisor.backtest.nl_parser import parse_nl_strategy_heuristic
from http_smoke_helpers import LiveAdvisorServer


def _make_panel(days: int = 80) -> PanelData:
    dates = [f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(days)]
    # Asset A jumps +50% on day 10 only, then flat -> T+1 execution must NOT capture day 10 jump
    a_px = [1.0 if i < 10 else 1.5 for i in range(days)]
    # Asset B steady uptrend
    b_px = [1.0 + i * 0.005 for i in range(days)]
    # Bond defensive asset steady +0.02%/day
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


def test_backtest_engine_enforces_strict_t_plus_1_and_fee_drag():
    panel = _make_panel(40)
    # Custom strategy that outputs 100% AAA on signal day i=10 (when AAA already jumped +50%)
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

    # Because AAA is flat after day 10 and T+1 fills at day 11, strategy MUST NOT capture day 10's +50% jump!
    assert res_zero_fee["metrics"]["total_return_pct"] == 0.0
    assert res_with_fee["metrics"]["total_return_pct"] < 0.0
    assert res_with_fee["metrics"]["total_fee_drag_pct"] > 0.0
    assert res_zero_fee["lookahead_free"] is True


def test_backtest_market_gate_switches_to_defensive_bond():
    panel = _make_panel(80)
    # sector_daily_flow_yi is negative (-5/day), so gate sector_flow_20d_yi > 0 MUST fail -> 100% into 511090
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


def test_nl_parser_and_backtest_http_api_roundtrip(tmp_path: Path):
    spec_rule = parse_nl_strategy_heuristic("每30日调仓，从行业ETF选60D净申赎前4，宽基与行业共振转正时满仓，否则半仓切30年国债511090")
    assert spec_rule["rebalance_days"] == 30
    assert spec_rule["top_n"] == 4
    assert spec_rule["defensive_asset"] == "511090"
    assert spec_rule["defensive_weight"] == 0.5
    assert len(spec_rule["market_gates"]) == 2

    spec_fixed = parse_nl_strategy_heuristic("300308.SZ 30%, 588200 20%, 513180 20% 每60日再平衡")
    assert spec_fixed["strategy_type"] == "fixed_weights"
    assert spec_fixed["fixed_weights"]["300308.SZ"] == 0.3
    assert spec_fixed["rebalance_days"] == 60

    with LiveAdvisorServer(tmp_path) as srv:
        code, tpl = srv.get_json("/api/backtest/templates")
        assert code == 200 and len(tpl["templates"]) >= 4

        code, parsed = srv.post_json("/api/backtest/parse-nl", {"text": "每20日调仓，从行业ETF选60D资金流前3"})
        assert code == 200 and parsed["spec"]["rebalance_days"] == 20

        code, saved = srv.post_json("/api/backtest/strategies", {"name": "我的自研轮动", "spec": parsed["spec"]})
        assert code == 201 and saved["item"]["name"] == "我的自研轮动"
        sid = saved["item"]["id"]

        code, deleted = srv.delete_json(f"/api/backtest/strategies/{sid}")
        assert code == 200 and deleted["deleted"] is True


def test_backtest_blocks_limit_up_buy_limit_down_sell_and_suspension_with_stamp_duty():
    # 15 days synthetic A-share stock (main board 10% limit)
    days = 15
    dates = [f"2026-06-{i + 1:02d}" for i in range(days)]
    # Day 2: one-word limit-up (+10%, open==low==high==close=11.0) -> buy must be blocked!
    # Day 4: normal buy at open=11.0, close=12.1 (+10% intraday belongs to new position!)
    # Day 6: suspended (tradable=False) -> sell must be blocked (locked)!
    # Day 8: one-word limit-down (-10%, open==high==low==close) -> sell must be blocked!
    # Day 10: normal sell -> executes & incurs 5 bps A-share stamp duty
    close = [10.0, 10.0, 11.0, 11.0, 12.1, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    open_ = [10.0, 10.0, 11.0, 11.0, 11.0, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    high_ = [10.0, 10.0, 11.0, 11.0, 12.1, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    low_  = [10.0, 10.0, 11.0, 11.0, 11.0, 12.1, 12.1, 12.1, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89, 10.89]
    trad  = [True] * days
    trad[6] = False  # Day 6 suspended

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
            # Signal day 1 -> T+1 day 2 (limit-up -> blocked!)
            # Signal day 3 -> T+1 day 4 (normal buy at open=11.0, eats intraday -> 12.1!)
            # Signal day 5 -> T+1 day 6 (suspended -> sell blocked!)
            # Signal day 7 -> T+1 day 8 (limit-down -> sell blocked, forced to take -10% drop!)
            # Signal day 9 -> T+1 day 10 (normal sell -> executes with 5 bps stamp duty!)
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
    # Bought at day 4 open (11.0), rode intraday to 12.1 (+10%), forced through day 8 limit-down to 10.89 (-10%), sold day 10 with 0.05% stamp duty:
    # 1.0 * (12.1/11.0) * (10.89/12.1) * (1 - 0.0005) = 0.99 * 0.9995 = 0.989505 -> total_return ~ -1.05%
    assert res["metrics"]["stamp_duty_drag_pct"] == 0.05
    assert -1.2 <= res["metrics"]["total_return_pct"] <= -0.9
