from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from advisor.backtest.data_feed import BacktestDataFeed, PanelData
from advisor.backtest.strategy import StrategySpec, build_strategy

A_SHARE_STAMP_DUTY_RATE = 0.0005  # A 股卖出印花税 0.05% (5 bps)，ETF 免印花税
MIN_ANNUALIZATION_DAYS = 60


def _price_limit_ratio(code: str, name: str = "") -> float:
    upper_name = str(name or "").upper()
    if "ST" in upper_name:
        return 0.05
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())[:6]
    if digits.startswith(("300", "301", "688", "689", "588")):
        return 0.20
    if digits.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def _tradability_block_reason(panel: PanelData, code: str, idx: int, side: str) -> str:
    """区分：代码不在面板 / 尚未上市 / 真实停牌（不再把未上市或缺代码统称停牌）。"""
    if code not in panel.close:
        return f"代码 {code} 不在历史数据面板中（无法{'买入' if side == 'buy' else '卖出'}）"
    status = panel.day_status(code, idx)
    if status == "unlisted":
        return f"标的尚未上市（无法{'买入' if side == 'buy' else '卖出'}）"
    if status == "suspended":
        return "停牌无法买入（保留现金）" if side == "buy" else "停牌无法卖出（锁仓顺延）"
    px = panel.close[code][idx]
    if px is None or px <= 0:
        return "当日无有效价格（无法成交）"
    return ""


def _check_limit_block(panel: PanelData, code: str, idx: int, side: str) -> str:
    """检查一字涨停买不进 / 一字跌停卖不出（需要完整 OHLC 数据）。"""
    if idx <= 0 or code not in panel.close:
        return ""
    prev_c = panel.close[code][idx - 1]
    op = (panel.open_px.get(code) or [None])[idx] if code in panel.open_px else None
    hi = (panel.high_px.get(code) or [None])[idx] if code in panel.high_px else None
    lo = (panel.low_px.get(code) or [None])[idx] if code in panel.low_px else None
    if not (prev_c and op and hi and lo and prev_c > 0):
        return ""
    name = (panel.assets.get(code) or {}).get("name", "")
    lim = _price_limit_ratio(code, name)
    if side == "buy":
        if op >= prev_c * (1.0 + lim - 0.002) and lo >= op * 0.999:
            return f"一字涨停(≥+{lim*100:.0f}%)无法买入"
    elif side == "sell":
        if op <= prev_c * (1.0 - lim + 0.002) and hi <= op * 1.001:
            return f"一字跌停(≤-{lim*100:.0f}%)无法卖出"
    return ""


def _compute_metrics(
    dates: list[str],
    raw_navs: list[float],
    bench_navs: list[float | None],
    cash_pcts: list[float],
    total_turnover: float,
    total_fee_drag: float,
    total_stamp_drag: float,
) -> dict[str, Any]:
    """使用全精度 nav 序列计算全部绩效指标，仅在输出阶段取整；短样本(<60天)禁用年化防止失真。"""
    n = len(raw_navs)
    if n < 2:
        return {}
    trading_days = n - 1
    total_ret = (raw_navs[-1] / raw_navs[0] - 1.0) * 100.0
    years = max(1e-6, trading_days / 252.0)

    daily_rets = [(raw_navs[i] / raw_navs[i - 1] - 1.0) for i in range(1, n) if raw_navs[i - 1] > 0]
    mean_r = sum(daily_rets) / len(daily_rets) if daily_rets else 0.0
    var = sum((r - mean_r) ** 2 for r in daily_rets) / len(daily_rets) if daily_rets else 0.0
    ann_vol = math.sqrt(var) * math.sqrt(252) * 100.0

    peak = raw_navs[0]
    peak_d = dates[0]
    mdd = 0.0
    mdd_start, mdd_end = dates[0], dates[0]
    for d, v in zip(dates, raw_navs):
        if v > peak:
            peak = v
            peak_d = d
        dd = (v / peak - 1.0) * 100.0 if peak > 0 else 0.0
        if dd < mdd:
            mdd = dd
            mdd_start, mdd_end = peak_d, d

    # 样本不足 60 个交易日时，不出年化收益 / 夏普 / Calmar（避免 29 天算出 167% 年化误导）
    if trading_days >= MIN_ANNUALIZATION_DAYS:
        cagr_val: float | None = ((raw_navs[-1] / raw_navs[0]) ** (1.0 / years) - 1.0) * 100.0 if raw_navs[-1] > 0 else -100.0
        sharpe_val: float | None = ((cagr_val - 2.0) / ann_vol) if ann_vol > 1e-4 else None
        calmar_val: float | None = (cagr_val / abs(mdd)) if abs(mdd) > 1e-4 else None
    else:
        cagr_val = None
        sharpe_val = None
        calmar_val = None

    def _rolling_win_rate(w: int) -> float | None:
        if n <= w:
            return None
        wins = sum(1 for i in range(w, n) if raw_navs[i] > raw_navs[i - w])
        return round(wins / (n - w) * 100.0, 1)

    # N3：基准缺失时严格返回 None，不得伪造 0.0%
    valid_bench = [b for b in bench_navs if b is not None and b > 0]
    if len(bench_navs) == n and bench_navs[0] and bench_navs[-1] and len(valid_bench) >= 2:
        bench_ret: float | None = (bench_navs[-1] / bench_navs[0] - 1.0) * 100.0
        excess_ret: float | None = total_ret - bench_ret
    else:
        bench_ret = None
        excess_ret = None

    ann_turnover = round(total_turnover / years * 100.0, 1) if trading_days >= MIN_ANNUALIZATION_DAYS else round(total_turnover * 100.0, 1)
    avg_cash = round(sum(cash_pcts) / len(cash_pcts), 1) if cash_pcts else 0.0
    max_cash = round(max(cash_pcts), 1) if cash_pcts else 0.0

    return {
        "trading_days": trading_days,
        "start_date": dates[0],
        "end_date": dates[-1],
        "total_return_pct": round(total_ret, 2),
        "cagr_pct": round(cagr_val, 2) if cagr_val is not None else None,
        "ann_volatility_pct": round(ann_vol, 2) if trading_days >= MIN_ANNUALIZATION_DAYS else None,
        "sharpe": round(sharpe_val, 2) if sharpe_val is not None else None,
        "max_drawdown_pct": round(mdd, 2),
        "max_drawdown_period": f"{mdd_start} ~ {mdd_end}" if abs(mdd) > 1e-6 else None,
        "calmar": round(calmar_val, 2) if calmar_val is not None else None,
        "win_rate_60d_pct": _rolling_win_rate(60),
        "win_rate_120d_pct": _rolling_win_rate(120),
        "benchmark_return_pct": round(bench_ret, 2) if bench_ret is not None else None,
        "excess_return_pct": round(excess_ret, 2) if excess_ret is not None else None,
        "avg_cash_pct": avg_cash,
        "max_cash_pct": max_cash,
        "ann_turnover_pct": ann_turnover,
        "total_fee_drag_pct": round(total_fee_drag * 100.0, 2),
        "stamp_duty_drag_pct": round(total_stamp_drag * 100.0, 2),
    }


class BacktestEngine:
    """对标 RQAlpha/Qlib 的 A 股通用策略回测引擎：
    - 个股强制后复权(HFQ)、ETF 采用累计净值(acc_nav)，杜绝减法前复权失真；
    - 统一执行口径：全量标的具备 OHLC 时统一 T+1 开盘价成交，含纯净值 ETF 的组合统一 T+1 收盘/净值成交（绝不混合两套时间腿）；
    - 拦截停牌不可交易、未上市、一字涨停买不进、一字跌停卖不出；
    - 严格零杠杆守卫（卖单被拦截时，新买入增量按剩余现金比例缩减，保证仓位总和 <= 100%）；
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

    @staticmethod
    def _all_assets_have_open(panel: PanelData, resolved: StrategySpec) -> bool:
        """仅当策略涉及的全部资产均具备 open_px 时才使用 T+1 开盘价，避免混合组合两条腿相差一天（N2）。"""
        if not panel.open_px:
            return False
        if resolved.fixed_weights:
            codes = [panel.resolve_code(c) for c in resolved.fixed_weights]
            relevant = [c for c in codes if c]
        elif resolved.universe == "custom" and resolved.custom_codes:
            relevant = [c for c in (panel.resolve_code(x) for x in resolved.custom_codes) if c]
        else:
            relevant = list(panel.close.keys())
        if resolved.defensive_asset:
            dc = panel.resolve_code(resolved.defensive_asset)
            if dc:
                relevant.append(dc)
        if not relevant:
            return False
        return all(c in panel.open_px and any(v is not None for v in panel.open_px[c]) for c in relevant)

    def run(
        self,
        panel: PanelData,
        spec: StrategySpec | dict[str, Any],
        *,
        warmup_days: int | None = None,
    ) -> dict[str, Any]:
        resolved = spec if isinstance(spec, StrategySpec) else StrategySpec.from_dict(spec)
        strategy = build_strategy(resolved)
        n = len(panel.dates)
        run_warnings: list[str] = list(panel.warnings)

        # 上轮第 1 条：预检 fixed_weights 缺失代码，绝不静默丢弃
        if resolved.fixed_weights:
            unmatched = [k for k in resolved.fixed_weights if panel.resolve_code(k) is None]
            if len(unmatched) == len(resolved.fixed_weights):
                return {"name": resolved.name, "error": f"fixed_weights 中所有代码均未在历史数据面板中匹配：{', '.join(unmatched)}"}
            if unmatched:
                run_warnings.append(f"以下 fixed_weights 代码未能匹配历史数据（已跳过）：{', '.join(unmatched)}")

        # 上轮第 4 条：按策略实际最大因子窗口自动设定预热期，可用天数不足时显式报错（不静默截成 5 天）
        req_warmup = resolved.required_warmup_days() if warmup_days is None else max(0, int(warmup_days))
        start_idx = req_warmup
        if n - start_idx < 10:
            return {
                "name": resolved.name,
                "error": f"有效交易日不足（总交易日 {n} 天，策略因子需预热 {req_warmup} 天，剩余仅 {max(0, n - start_idx)} 天，至少需 10 天）",
            }

        use_t1_open = self._all_assets_have_open(panel, resolved)
        execution_mode = "t1_open" if use_t1_open else "t1_close"
        if not use_t1_open and any(any(v is not None for v in arr) for arr in panel.open_px.values()):
            run_warnings.append("组合包含缺少开盘价的标的（如纯净值 ETF），已统一采用 T+1 收盘价口径成交以防混合组合两腿错位")
        fee_rate = resolved.fee_bps / 10000.0

        nav = 1.0
        cur_weights: dict[str, float] = {}
        pending_target: dict[str, float] | None = None
        pending_note = ""

        out_dates: list[str] = []
        raw_navs: list[float] = []
        out_bench: list[float | None] = []
        cash_pcts: list[float] = []
        rebalances: list[dict[str, Any]] = []
        blocked_orders: list[dict[str, Any]] = []
        total_turnover = 0.0
        total_fee_drag = 0.0
        total_stamp_drag = 0.0

        # 上轮第 2 条：首日基准与净值严格对齐同一基期
        # - t1_open：i=start_idx 收盘出信号并记起点，i=start_idx+1 开盘成交吃首日日内收益
        # - t1_close：i=start_idx 收盘出信号，i=start_idx+1 收盘建仓后以 i=start_idx+1 为策略与基准共同起点 1.0
        record_start_idx = start_idx if use_t1_open else min(start_idx + 1, n - 1)
        bench_base: float | None = None
        if record_start_idx < len(panel.benchmark_close):
            b0 = panel.benchmark_close[record_start_idx]
            if b0 and b0 > 0:
                bench_base = float(b0)
            else:
                bench_base = next((float(b) for b in panel.benchmark_close[record_start_idx:] if b and b > 0), None)

        last_rebal_idx = -9999

        for i in range(start_idx, n):
            prev_close_map = {c: (panel.close[c][i - 1] if i > 0 else None) for c in panel.close}
            cur_close_map = {c: panel.close[c][i] for c in panel.close}
            cur_open_map = (
                {c: (panel.open_px[c][i] if (c in panel.open_px and panel.open_px[c][i]) else panel.close[c][i]) for c in panel.close}
                if use_t1_open
                else cur_close_map
            )

            if pending_target is not None:
                # 1a. 先结算旧持仓从昨收到今日成交价（t1_open=隔夜段，t1_close=整日段）的收益
                if i > start_idx and cur_weights:
                    nav, cur_weights = self._settle_return(cur_weights, prev_close_map, cur_open_map, nav)

                # 1b. 撮合调仓：严格拦截不可交易与一字涨跌停，且保证总仓位 <= 100%（N1）
                executed_weights: dict[str, float] = {}
                day_buy_vol = 0.0
                day_sell_vol = 0.0
                day_stamp_cost = 0.0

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
                        reason = _tradability_block_reason(panel, k, i, "sell") or _check_limit_block(panel, k, i, "sell")
                        if reason:
                            executed_weights[k] = old_w
                            blocked_orders.append({"date": panel.dates[i], "code": k, "side": "sell", "reason": reason})
                        else:
                            sell_amt = abs(diff)
                            day_sell_vol += sell_amt
                            if (panel.assets.get(k) or {}).get("asset_type") == "stock":
                                day_stamp_cost += sell_amt * A_SHARE_STAMP_DUTY_RATE
                            if tgt_w > 0:
                                executed_weights[k] = tgt_w
                    else:  # 买入或加仓
                        reason = _tradability_block_reason(panel, k, i, "buy") or _check_limit_block(panel, k, i, "buy")
                        if reason:
                            if old_w > 0:
                                executed_weights[k] = old_w
                            blocked_orders.append({"date": panel.dates[i], "code": k, "side": "buy", "reason": reason})
                        else:
                            planned_buys[k] = tgt_w

                # N1 修复：把 planned_buys 标的的旧仓位一并计入已占用资金，仅对“新增买入增量”按可用现金比例缩放
                existing_in_buys = sum(cur_weights.get(k, 0.0) for k in planned_buys)
                base_occupied = sum(executed_weights.values()) + existing_in_buys
                avail_for_deltas = max(0.0, 1.0 - base_occupied)
                desired_deltas = {k: max(0.0, tgt_w - cur_weights.get(k, 0.0)) for k, tgt_w in planned_buys.items()}
                total_desired_delta = sum(desired_deltas.values())
                scale = min(1.0, avail_for_deltas / total_desired_delta) if total_desired_delta > 1e-9 else 1.0

                for k, delta in desired_deltas.items():
                    old_w = cur_weights.get(k, 0.0)
                    actual_delta = delta * scale
                    final_w = old_w + actual_delta
                    day_buy_vol += actual_delta
                    if final_w > 1e-6:
                        executed_weights[k] = final_w

                # 硬守卫：绝不允许任何隐性杠杆 > 100%
                total_exec_w = sum(executed_weights.values())
                if total_exec_w > 1.0001:
                    run_warnings.append(f"{panel.dates[i]} 调仓后权重和 {total_exec_w*100:.2f}% 超过 100%，已强制等比缩放至 100%")
                    executed_weights = {k: v / total_exec_w for k, v in executed_weights.items()}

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
                            "weight_pct": round(w * 100.0, 2),
                        }
                        for c, w in sorted(cur_weights.items(), key=lambda x: x[1], reverse=True)
                    ],
                    "cash_pct": round(max(0.0, 1.0 - sum(cur_weights.values())) * 100.0, 2),
                    "note": pending_note,
                })
                pending_target = None
                pending_note = ""

                # 1c. 若为 T+1 开盘模式，结算日内段（open -> close）归属新持仓
                if use_t1_open:
                    nav, cur_weights = self._settle_return(cur_weights, cur_open_map, cur_close_map, nav)
            else:
                if i > start_idx and cur_weights:
                    nav, cur_weights = self._settle_return(cur_weights, prev_close_map, cur_close_map, nav)

            # 2. 记录净值与基准（严格从 record_start_idx 开始，保证策略与基准起点零错位）
            if i >= record_start_idx:
                out_dates.append(panel.dates[i])
                raw_navs.append(nav)
                cash_pcts.append(max(0.0, 1.0 - sum(cur_weights.values())) * 100.0)
                b_cur = panel.benchmark_close[i] if i < len(panel.benchmark_close) else None
                if bench_base and b_cur and b_cur > 0:
                    out_bench.append(b_cur / bench_base)
                else:
                    out_bench.append(None)

            # 3. 收盘后检查是否触发调仓信号（严格仅读取 <= i 的数据，生成 T+1 执行指令）
            if (i - last_rebal_idx) >= resolved.rebalance_days and i < n - 1:
                target, note = strategy.target_weights(panel, i)
                pending_target = target
                pending_note = note
                last_rebal_idx = i

        metrics = _compute_metrics(out_dates, raw_navs, out_bench, cash_pcts, total_turnover, total_fee_drag, total_stamp_drag)
        if metrics.get("trading_days", 0) < MIN_ANNUALIZATION_DAYS:
            run_warnings.append(f"有效样本仅 {metrics.get('trading_days', 0)} 个交易日（不足 {MIN_ANNUALIZATION_DAYS} 天），已隐藏年化收益与夏普比率以防失真")

        step = max(1, len(out_dates) // 260)
        sampled_dates = out_dates[::step]
        sampled_navs = [round(v, 4) for v in raw_navs[::step]]
        sampled_bench = [round(v, 4) if v is not None else None for v in out_bench[::step]]
        if sampled_dates and sampled_dates[-1] != out_dates[-1]:
            sampled_dates.append(out_dates[-1])
            sampled_navs.append(round(raw_navs[-1], 4))
            sampled_bench.append(round(out_bench[-1], 4) if out_bench[-1] is not None else None)

        exec_note = (
            f"复权：{panel.adjustment_method} · 统一口径：{'T+1 开盘价成交' if use_t1_open else 'T+1 收盘/净值成交'} · "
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
            "rebalances": rebalances,
            "rebalance_count": len(rebalances),
            "blocked_orders_count": len(blocked_orders),
            "blocked_orders": blocked_orders[:30],
            "warnings": run_warnings,
            "warmup_days": req_warmup,
            "lookahead_free": True,
            "execution_mode": execution_mode,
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
    if len(strategies) > 5:
        raise ValueError(f"单次最多同时对比 5 条策略（当前传入 {len(strategies)} 条）")
    specs = [StrategySpec.from_dict(s) for s in strategies]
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
            "口径：个股后复权(HFQ) + ETF累计净值(acc_nav)，混合组合统一 T+1 收盘/净值成交（纯个股统一 T+1 开盘成交），含停牌/涨跌停拦截与个股卖出 0.05% 印花税；提示：自定义标的组合存在事后选股幸存者偏差，仅用于检验仓位配比与回撤压力。"
            if has_custom
            else "口径：基于本地现存 78 只 ETF 池（累计净值 acc_nav + 严格 T+1 成交 + 双边费率滑点，免印花税；不含历史上已清盘 ETF，仍可能存在一定池内幸存者偏差）。"
        ),
    }
