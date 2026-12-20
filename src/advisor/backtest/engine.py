from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from advisor.backtest.data_feed import BacktestDataFeed, PanelData
from advisor.backtest.strategy import StrategySpec, build_strategy


def _compute_metrics(
    dates: list[str],
    navs: list[float],
    bench_navs: list[float],
    total_turnover: float,
    total_fee_drag: float,
) -> dict[str, Any]:
    n = len(navs)
    if n < 2:
        return {}
    total_ret = (navs[-1] / navs[0] - 1.0) * 100.0
    years = max(1e-6, (n - 1) / 252.0)
    cagr = ((navs[-1] / navs[0]) ** (1.0 / years) - 1.0) * 100.0 if navs[-1] > 0 else -100.0

    daily_rets = [(navs[i] / navs[i - 1] - 1.0) for i in range(1, n) if navs[i - 1] > 0]
    mean_r = sum(daily_rets) / len(daily_rets) if daily_rets else 0.0
    var = sum((r - mean_r) ** 2 for r in daily_rets) / len(daily_rets) if daily_rets else 0.0
    ann_vol = math.sqrt(var) * math.sqrt(252) * 100.0
    # 假设无风险利率 2.0%
    sharpe = ((cagr - 2.0) / ann_vol) if ann_vol > 1e-4 else 0.0

    # 最大回撤及对应起止日期
    peak = navs[0]
    peak_d = dates[0]
    mdd = 0.0
    mdd_start, mdd_end = dates[0], dates[0]
    for d, v in zip(dates, navs):
        if v > peak:
            peak = v
            peak_d = d
        dd = (v / peak - 1.0) * 100.0 if peak > 0 else 0.0
        if dd < mdd:
            mdd = dd
            mdd_start, mdd_end = peak_d, d

    calmar = (cagr / abs(mdd)) if abs(mdd) > 1e-4 else 0.0

    # 60D 与 120D 滚动持有胜率（贴合用户 60–120 日持股周期）
    def _rolling_win_rate(w: int) -> float | None:
        if n <= w:
            return None
        wins = sum(1 for i in range(w, n) if navs[i] > navs[i - w])
        return round(wins / (n - w) * 100.0, 1)

    bench_ret = ((bench_navs[-1] / bench_navs[0] - 1.0) * 100.0) if (len(bench_navs) == n and bench_navs[0] and bench_navs[-1]) else None
    excess_ret = round(total_ret - bench_ret, 2) if bench_ret is not None else None
    ann_turnover = round(total_turnover / years * 100.0, 1)

    return {
        "trading_days": n - 1,
        "start_date": dates[0],
        "end_date": dates[-1],
        "total_return_pct": round(total_ret, 2),
        "cagr_pct": round(cagr, 2),
        "ann_volatility_pct": round(ann_vol, 2),
        "sharpe": round(sharpe, 2),
        "max_drawdown_pct": round(mdd, 2),
        "max_drawdown_period": f"{mdd_start} ~ {mdd_end}",
        "calmar": round(calmar, 2),
        "win_rate_60d_pct": _rolling_win_rate(60),
        "win_rate_120d_pct": _rolling_win_rate(120),
        "benchmark_return_pct": round(bench_ret, 2) if bench_ret is not None else None,
        "excess_return_pct": excess_ret,
        "ann_turnover_pct": ann_turnover,
        "total_fee_drag_pct": round(total_fee_drag * 100.0, 2),
    }


class BacktestEngine:
    """严格 T+1 成交、扣除双边手续费与滑点、杜绝未来函数的通用策略回测执行器。"""

    def run(
        self,
        panel: PanelData,
        spec: StrategySpec | dict[str, Any],
        *,
        warmup_days: int = 60,
    ) -> dict[str, Any]:
        resolved = spec if isinstance(spec, StrategySpec) else StrategySpec.from_dict(spec)
        strategy = build_strategy(resolved)
        n = len(panel.dates)
        if n < 10:
            return {"name": resolved.name, "error": "历史交易日不足（至少需要 10 个交易日）"}

        # 固定权重策略无需 60 日预热，规则策略按因子窗口预热避免前段全空仓
        start_idx = 0 if (resolved.strategy_type == "fixed_weights" or resolved.fixed_weights) else min(warmup_days, max(0, n - 5))
        fee_rate = resolved.fee_bps / 10000.0

        nav = 1.0
        cur_weights: dict[str, float] = {}
        pending_target: dict[str, float] | None = None
        pending_note = ""

        out_dates: list[str] = []
        out_navs: list[float] = []
        out_bench: list[float] = []
        rebalances: list[dict[str, Any]] = []
        total_turnover = 0.0
        total_fee_drag = 0.0

        bench_base = next((b for b in panel.benchmark_close[start_idx:] if b and b > 0), None)
        last_rebal_idx = -9999

        for i in range(start_idx, n):
            # 1. 当日收益结算（按上一交易日收盘确立的持仓 cur_weights 吃 i-1 -> i 的价格涨跌）
            if i > start_idx and cur_weights:
                day_ret = 0.0
                drifted: dict[str, float] = {}
                for code, w in cur_weights.items():
                    p0 = panel.close.get(code, [None])[i - 1]
                    p1 = panel.close.get(code, [None])[i]
                    if p0 and p1 and p0 > 0:
                        r = p1 / p0 - 1.0
                        day_ret += w * r
                        drifted[code] = w * (1.0 + r)
                    else:
                        drifted[code] = w
                nav *= max(0.01, 1.0 + day_ret)
                # 归一化漂移后的实际权重（用于精确算下次调仓换手率）
                norm_div = 1.0 + day_ret
                cur_weights = {c: (v / norm_div) for c, v in drifted.items()} if norm_div > 0 else {}

            # 2. 严格 T+1 执行：昨天收盘产生的 pending_target 在今天 i 收盘成交并扣双边费率
            if pending_target is not None:
                all_keys = set(cur_weights) | set(pending_target)
                turnover = sum(abs(pending_target.get(k, 0.0) - cur_weights.get(k, 0.0)) for k in all_keys) * 0.5
                cost = turnover * fee_rate * 2.0  # 买+卖双边换手成本
                nav *= max(0.01, 1.0 - cost)
                total_turnover += turnover
                total_fee_drag += cost
                cur_weights = dict(pending_target)
                rebalances.append({
                    "exec_date": panel.dates[i],
                    "signal_date": panel.dates[i - 1] if i > 0 else panel.dates[i],
                    "turnover_pct": round(turnover * 100.0, 1),
                    "holdings": [
                        {
                            "code": c,
                            "name": (panel.assets.get(c) or {}).get("name", c),
                            "weight_pct": round(w * 100.0, 1),
                        }
                        for c, w in sorted(cur_weights.items(), key=lambda x: x[1], reverse=True)
                    ],
                    "cash_pct": round(max(0.0, 1.0 - sum(cur_weights.values())) * 100.0, 1),
                    "note": pending_note,
                })
                pending_target = None
                pending_note = ""

            # 3. 记录当日净值与基准净值
            out_dates.append(panel.dates[i])
            out_navs.append(round(nav, 4))
            b_cur = panel.benchmark_close[i] if i < len(panel.benchmark_close) else None
            b_nav = round(b_cur / bench_base, 4) if (b_cur and bench_base) else (out_bench[-1] if out_bench else 1.0)
            out_bench.append(b_nav)

            # 4. 收盘后检查是否触发调仓信号（严格仅读取 <= i 的数据，生成 T+1 执行指令）
            if (i - last_rebal_idx) >= resolved.rebalance_days and i < n - 1:
                target, note = strategy.target_weights(panel, i)
                pending_target = target
                pending_note = note
                last_rebal_idx = i

        metrics = _compute_metrics(out_dates, out_navs, out_bench, total_turnover, total_fee_drag)
        # 抽稀净值曲线至最多 260 点，保持前端 SVG 渲染流畅
        step = max(1, len(out_dates) // 260)
        sampled_dates = out_dates[::step]
        sampled_navs = out_navs[::step]
        sampled_bench = out_bench[::step]
        if sampled_dates[-1] != out_dates[-1]:
            sampled_dates.append(out_dates[-1])
            sampled_navs.append(out_navs[-1])
            sampled_bench.append(out_bench[-1])

        return {
            "name": resolved.name,
            "spec": resolved.to_dict(),
            "metrics": metrics,
            "curve": {
                "dates": sampled_dates,
                "nav": sampled_navs,
                "benchmark_nav": sampled_bench,
                "benchmark_name": panel.benchmark_name,
            },
            "rebalances": rebalances[-30:],
            "rebalance_count": len(rebalances),
            "warnings": list(panel.warnings),
            "lookahead_free": True,
            "execution_convention": f"严格 T+1 成交 · 单边费率+滑点 {resolved.fee_bps:.1f} bps",
        }


def run_backtest_comparison(
    strategies: list[dict[str, Any]],
    *,
    project_root: Path | None = None,
    etf_db_path: Path | None = None,
    start_date: str = "",
    end_date: str = "",
) -> dict[str, Any]:
    """统一入口：一次运行 1–5 个任意策略并在同一基准与时间轴上同图 PK。"""
    if not strategies:
        raise ValueError("请至少提供一个策略配置")
    specs = [StrategySpec.from_dict(s) for s in strategies[:5]]
    feed = BacktestDataFeed(project_root=project_root, etf_db_path=etf_db_path)
    engine = BacktestEngine()

    # 判断是否需要加载自定义股票日线，还是本地 ETF 库即可毫秒级覆盖
    custom_codes: list[str] = []
    need_etf_universe = False
    for sp in specs:
        if sp.universe == "custom" or sp.fixed_weights:
            custom_codes.extend(sp.custom_codes)
            custom_codes.extend(sp.fixed_weights.keys())
            if sp.defensive_asset:
                custom_codes.append(sp.defensive_asset)
        else:
            need_etf_universe = True

    etf_panel = feed.load_etf_universe(start_date=start_date, end_date=end_date) if need_etf_universe else None
    custom_panel = feed.load_custom_assets(custom_codes, start_date=start_date, end_date=end_date) if custom_codes else None

    results: list[dict[str, Any]] = []
    for sp in specs:
        panel = custom_panel if (sp.universe == "custom" or sp.fixed_weights) else etf_panel
        if panel is None:
            panel = feed.load_etf_universe(start_date=start_date, end_date=end_date)
        results.append(engine.run(panel, sp))

    has_custom = any(sp.universe == "custom" or sp.fixed_weights for sp in specs)
    return {
        "count": len(results),
        "results": results,
        "bias_notice": (
            "提示：自定义标的组合回测仅用于检验历史仓位配比、再平衡与最大回撤压力（存在事后选股幸存者偏差，不代表未来收益）。"
            if has_custom
            else "既定全量行业/宽基 ETF 池严格 T+1 滚动回测（已扣交易成本，无未来函数）。"
        ),
    }
