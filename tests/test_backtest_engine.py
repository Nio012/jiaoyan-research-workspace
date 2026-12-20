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
