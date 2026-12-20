from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from advisor.backtest.data_feed import BacktestDataFeed, PanelData
from advisor.backtest.strategy import StrategySpec, build_strategy

A_SHARE_STAMP_DUTY_RATE = 0.0005  # A 股卖出印花税 0.05% (5 bps)，ETF 免印花税


def _price_limit_ratio(code: str) -> float:
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())[:6]
    if digits.startswith(("300", "301", "688", "689", "588")):
        return 0.20
    if digits.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def _is_tradable(panel: PanelData, code: str, idx: int) -> bool:
    tr = panel.tradable.get(code)
    if tr is not None and idx < len(tr):
        return bool(tr[idx])
    px = (panel.close.get(code) or [None])[idx] if code in panel.close else None
    return px is not None and px > 0


def _check_limit_block(panel: PanelData, code: str, idx: int, side: str) -> str:
    """检查一字涨停买不进 / 一字跌停卖不出（需要完整 OHLC 数据）。返回拦截原因或空串。"""
    if idx <= 0:
        return ""
    prev_c = (panel.close.get(code) or [None])[idx - 1]
    op = (panel.open_px.get(code) or [None])[idx] if code in panel.open_px else None
    hi = (panel.high_px.get(code) or [None])[idx] if code in panel.high_px else None
    lo = (panel.low_px.get(code) or [None])[idx] if code in panel.low_px else None
    if not (prev_c and op and hi and lo and prev_c > 0):
        return ""
    lim = _price_limit_ratio(code)
    if side == "buy":
        if op >= prev_c * (1.0 + lim - 0.002) and lo >= op * 0.999:
            return f"一字涨停(≥+{lim*100:.0f}%)无法买入"
    elif side == "sell":
        if op <= prev_c * (1.0 - lim + 0.002) and hi <= op * 1.001:
            return f"一字跌停(≤-{lim*100:.0f}%)无法卖出"
    return ""


def _compute_metrics(
    dates: list[str],
    navs: list[float],
    bench_navs: list[float],
    total_turnover: float,
    total_fee_drag: float,
    total_stamp_drag: float,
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
    sharpe = ((cagr - 2.0) / ann_vol) if ann_vol > 1e-4 else 0.0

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
        "stamp_duty_drag_pct": round(total_stamp_drag * 100.0, 2),
    }


class BacktestEngine:
    """对标 RQAlpha/Qlib 的 A 股通用策略回测引擎：
    - 个股强制后复权(HFQ)、ETF 采用累计净值(acc_nav)，杜绝减法前复权失真；
    - 严格 T+1 执行（有 OHLC 标的按 T+1 开盘价两段式拆分隔夜/日内收益成交，纯净值 ETF 按 T+1 净值成交）；
    - 拦截停牌不可交易、一字涨停买不进、一字跌停卖不出；
    - 股票卖出自动计提 0.05% 印花税，ETF 免印花税。
    """

    @staticmethod
    def _settle_return(
        cur_weights: dict[str, float],
        price_from: dict[str, float | None],
        price_to: dict[str, float | None],
        nav: float,
    ) -> tuple[float, dict[str, float]]:
        if not cur_weights:
            return nav, {}
        seg_ret = 0.0
        drifted: dict[str, float] = {}
        for code, w in cur_weights.items():
            p0 = price_from.get(code)
            p1 = price_to.get(code)
            if p0 and p1 and p0 > 0:
                r = p1 / p0 - 1.0
                seg_ret += w * r
                drifted[code] = w * (1.0 + r)
            else:
                drifted[code] = w
        new_nav = nav * max(0.01, 1.0 + seg_ret)
        norm_div = 1.0 + seg_ret
        new_weights = {c: (v / norm_div) for c, v in drifted.items()} if norm_div > 0 else {}
        return new_nav, new_weights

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

        start_idx = 0 if (resolved.strategy_type == "fixed_weights" or resolved.fixed_weights) else min(warmup_days, max(0, n - 5))
        fee_rate = resolved.fee_bps / 10000.0
        has_any_open = bool(panel.open_px)

        nav = 1.0
        cur_weights: dict[str, float] = {}
        pending_target: dict[str, float] | None = None
        pending_note = ""

        out_dates: list[str] = []
        out_navs: list[float] = []
        out_bench: list[float] = []
        rebalances: list[dict[str, Any]] = []
        blocked_orders: list[dict[str, Any]] = []
        total_turnover = 0.0
        total_fee_drag = 0.0
        total_stamp_drag = 0.0

        bench_base = next((b for b in panel.benchmark_close[start_idx:] if b and b > 0), None)
        last_rebal_idx = -9999

        for i in range(start_idx, n):
            prev_close_map = {c: (panel.close[c][i - 1] if i > 0 else None) for c in panel.close}
            cur_close_map = {c: panel.close[c][i] for c in panel.close}
            # 若标的有 open_px 则用今日开盘价，否则（纯日终净值 ETF）用收盘净值
            cur_open_map = {
                c: (panel.open_px[c][i] if (c in panel.open_px and panel.open_px[c][i]) else panel.close[c][i])
                for c in panel.close
            }

            if pending_target is not None:
                # 1a. 先结算隔夜段（prev_close -> open）归属旧持仓
                if i > start_idx and cur_weights:
                    nav, cur_weights = self._settle_return(cur_weights, prev_close_map, cur_open_map, nav)

                # 1b. 在 T+1 开盘（或 ETF 净值）执行调仓，严格拦截停牌与一字涨跌停
                executed_weights: dict[str, float] = {}
                locked_weight = 0.0
                day_buy_vol = 0.0
                day_sell_vol = 0.0
                day_stamp_cost = 0.0

                # 先处理已有持仓的卖出拦截（停牌或一字跌停强制锁仓）
                all_keys = sorted(set(cur_weights) | set(pending_target))
                planned_buys: dict[str, float] = {}
                for k in all_keys:
                    old_w = cur_weights.get(k, 0.0)
                    tgt_w = pending_target.get(k, 0.0)
                    diff = tgt_w - old_w
                    if abs(diff) < 1e-6:
                        if old_w > 0:
                            executed_weights[k] = old_w
                        continue
                    if diff < 0:  # 卖出
                        reason = ""
                        if not _is_tradable(panel, k, i):
                            reason = "停牌无法卖出（锁仓顺延）"
                        else:
                            reason = _check_limit_block(panel, k, i, "sell")
                        if reason:
                            executed_weights[k] = old_w
                            locked_weight += old_w
                            blocked_orders.append({"date": panel.dates[i], "code": k, "side": "sell", "reason": reason})
                        else:
                            sell_amt = abs(diff)
                            day_sell_vol += sell_amt
                            if (panel.assets.get(k) or {}).get("asset_type") == "stock":
                                day_stamp_cost += sell_amt * A_SHARE_STAMP_DUTY_RATE
                            if tgt_w > 0:
                                executed_weights[k] = tgt_w
                    else:  # 买入（先校验是否停牌或一字涨停）
                        reason = ""
                        if not _is_tradable(panel, k, i):
                            reason = "停牌无法买入（保留现金）"
                        else:
                            reason = _check_limit_block(panel, k, i, "buy")
                        if reason:
                            if old_w > 0:
                                executed_weights[k] = old_w
                            blocked_orders.append({"date": panel.dates[i], "code": k, "side": "buy", "reason": reason})
                        else:
                            planned_buys[k] = tgt_w

                # 现金约束：若因停牌/跌停锁仓导致可用现金不足，按比例缩减新买入仓位，严禁隐性加杠杆
                used_without_buys = sum(executed_weights.values())
                avail_for_buys = max(0.0, 1.0 - used_without_buys)
                desired_buy_total = sum(planned_buys.values())
                scale_buy = min(1.0, avail_for_buys / desired_buy_total) if desired_buy_total > 1e-6 else 1.0
                for k, tgt_w in planned_buys.items():
                    old_w = cur_weights.get(k, 0.0)
                    final_w = max(old_w, round(tgt_w * scale_buy, 6))
                    day_buy_vol += max(0.0, final_w - old_w)
                    if final_w > 0:
                        executed_weights[k] = final_w

                turnover = (day_buy_vol + day_sell_vol) * 0.5
                comm_cost = (day_buy_vol + day_sell_vol) * fee_rate
                total_cost = comm_cost + day_stamp_cost
                nav *= max(0.01, 1.0 - total_cost)
                total_turnover += turnover
                total_fee_drag += comm_cost
                total_stamp_drag += day_stamp_cost
                cur_weights = {c: w for c, w in executed_weights.items() if w > 1e-6}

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

                # 1c. 再结算日内段（open -> close）归属新持仓（对无 open_px 的 ETF，open==close 收益为 0，无重复计算）
                nav, cur_weights = self._settle_return(cur_weights, cur_open_map, cur_close_map, nav)
            else:
                # 非调仓日：直接按 prev_close -> cur_close 结算当日收益
                if i > start_idx and cur_weights:
                    nav, cur_weights = self._settle_return(cur_weights, prev_close_map, cur_close_map, nav)

            # 2. 记录当日收盘净值与基准净值
            out_dates.append(panel.dates[i])
            out_navs.append(round(nav, 4))
            b_cur = panel.benchmark_close[i] if i < len(panel.benchmark_close) else None
            b_nav = round(b_cur / bench_base, 4) if (b_cur and bench_base) else (out_bench[-1] if out_bench else 1.0)
            out_bench.append(b_nav)

            # 3. 收盘后检查是否触发调仓信号（严格仅读取 <= i 的数据，生成 T+1 执行指令）
            if (i - last_rebal_idx) >= resolved.rebalance_days and i < n - 1:
                target, note = strategy.target_weights(panel, i)
                pending_target = target
                pending_note = note
                last_rebal_idx = i

        metrics = _compute_metrics(out_dates, out_navs, out_bench, total_turnover, total_fee_drag, total_stamp_drag)
        step = max(1, len(out_dates) // 260)
        sampled_dates = out_dates[::step]
        sampled_navs = out_navs[::step]
        sampled_bench = out_bench[::step]
        if sampled_dates[-1] != out_dates[-1]:
            sampled_dates.append(out_dates[-1])
            sampled_navs.append(out_navs[-1])
            sampled_bench.append(out_bench[-1])

        exec_note = (
            f"复权：{panel.adjustment_method} · 严格 T+1 {'开盘价(个股)/净值(ETF)' if has_any_open else '净值'}成交 · "
            f"单边费率 {resolved.fee_bps:.1f} bps + 个股卖出 5 bps 印花税 · 停牌/一字涨跌停拦截"
        )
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
            "blocked_orders_count": len(blocked_orders),
            "blocked_orders": blocked_orders[:20],
            "warnings": list(panel.warnings),
            "lookahead_free": True,
            "adjustment_method": panel.adjustment_method,
            "execution_convention": exec_note,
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
            "口径：个股采用后复权(HFQ)+T+1开盘价成交+停牌/涨跌停拦截+卖出0.05%印花税；提示：自定义组合回测含事后选股幸存者偏差，仅用于检验仓位配比与回撤。"
            if has_custom
            else "口径：全量行业/宽基 ETF 采用累计净值(acc_nav)+严格 T+1 成交+双边费率滑点（免印花税），无未来函数与幸存者偏差。"
        ),
    }
