from __future__ import annotations

import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from advisor.analysis.horizon_industry_flow import default_etf_db_path
from advisor.analysis.stock_quant_anchors import _clean_code6, fetch_stock_daily_klines


@dataclass
class PanelData:
    """统一的多标的日频对齐数据面板（严格按交易日升序，供任意策略在 T 日切片读取 <= T 的历史数据）。"""

    dates: list[str]
    assets: dict[str, dict[str, Any]]  # code -> meta {name, category, sub_category, asset_type}
    # code -> list[float | None] aligned with `dates`
    close: dict[str, list[float | None]]
    open_px: dict[str, list[float | None]] = field(default_factory=dict)
    high_px: dict[str, list[float | None]] = field(default_factory=dict)
    low_px: dict[str, list[float | None]] = field(default_factory=dict)
    volume: dict[str, list[float | None]] = field(default_factory=dict)
    # 严禁将向前填充的停牌日当作可交易日：仅当当日真实有成交/披露行情时为 True
    tradable: dict[str, list[bool]] = field(default_factory=dict)
    daily_flow_yi: dict[str, list[float | None]] = field(default_factory=dict)
    aum_yi: dict[str, list[float | None]] = field(default_factory=dict)
    benchmark_close: list[float | None] = field(default_factory=list)
    benchmark_name: str = "沪深300"
    adjustment_method: str = "etf_acc_nav"
    # 全局市场级序列（如宽基/行业主题 ETF 聚合每日净申赎）
    market_series: dict[str, list[float | None]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def idx_by_date(self, target_date: str) -> int:
        for i, d in enumerate(self.dates):
            if d >= target_date:
                return i
        return len(self.dates) - 1

    def factor_value(self, code: str, idx: int, factor: str) -> float | None:
        """在时间索引 idx（含当日，绝不读取 idx+1）计算任意常用因子值。"""
        series = self.close.get(code)
        if not series or idx < 0 or idx >= len(series):
            return None
        cur = series[idx]
        if cur is None or cur <= 0:
            return None

        # 区间收益率：ret_Nd
        if factor.startswith("ret_") and factor.endswith("d"):
            try:
                w = int(factor[4:-1])
            except ValueError:
                return None
            if idx < w:
                return None
            base = series[idx - w]
            if base is None or base <= 0:
                return None
            return round((cur / base - 1.0) * 100.0, 4)

        # 相对基准超额收益：rs_Nd
        if factor.startswith("rs_") and factor.endswith("d"):
            try:
                w = int(factor[3:-1])
            except ValueError:
                return None
            ret = self.factor_value(code, idx, f"ret_{w}d")
            if ret is None or idx < w or len(self.benchmark_close) <= idx:
                return None
            b_cur = self.benchmark_close[idx]
            b_base = self.benchmark_close[idx - w]
            if not b_cur or not b_base or b_base <= 0:
                return None
            b_ret = (b_cur / b_base - 1.0) * 100.0
            return round(ret - b_ret, 4)

        # 距过去 N 日高点回撤：dd_from_high_Nd（负数，如 -15.2 表示距高点跌 15.2%）
        if factor.startswith("dd_from_high_") and factor.endswith("d"):
            try:
                w = int(factor[13:-1])
            except ValueError:
                return None
            start = max(0, idx - w + 1)
            win = [x for x in series[start : idx + 1] if x is not None and x > 0]
            if not win:
                return None
            hi = max(win)
            return round((cur / hi - 1.0) * 100.0, 4) if hi > 0 else None

        # 过去 N 日年化波动率：vol_Nd
        if factor.startswith("vol_") and factor.endswith("d"):
            try:
                w = int(factor[4:-1])
            except ValueError:
                return None
            if idx < w:
                return None
            rets: list[float] = []
            for j in range(idx - w + 1, idx + 1):
                p0, p1 = series[j - 1], series[j]
                if p0 and p1 and p0 > 0:
                    rets.append(p1 / p0 - 1.0)
            if len(rets) < max(5, w // 2):
                return None
            mean_r = sum(rets) / len(rets)
            var = sum((r - mean_r) ** 2 for r in rets) / len(rets)
            return round(math.sqrt(var) * math.sqrt(252) * 100.0, 4)

        # 过去 N 日累计申赎额（亿元）：flow_Nd_yi
        if factor.startswith("flow_") and factor.endswith("d_yi"):
            try:
                w = int(factor[5:-4])
            except ValueError:
                return None
            flows = self.daily_flow_yi.get(code)
            if not flows:
                return None
            start = max(0, idx - w + 1)
            vals = [x for x in flows[start : idx + 1] if x is not None]
            return round(sum(vals), 4) if vals else None

        # 过去 N 日净申赎率（占期初 AUM %）：flow_Nd_pct
        if factor.startswith("flow_") and factor.endswith("d_pct"):
            try:
                w = int(factor[5:-5])
            except ValueError:
                return None
            net_yi = self.factor_value(code, idx, f"flow_{w}d_yi")
            aums = self.aum_yi.get(code)
            if net_yi is None or not aums:
                return None
            base_idx = max(0, idx - w)
            base_aum = aums[base_idx] or aums[idx]
            if not base_aum or base_aum <= 0.2:
                return None
            return round(net_yi / base_aum * 100.0, 4)

        return None

    def market_factor(self, idx: int, factor: str) -> float | None:
        """计算市场级过滤信号（如 broad_flow_20d_yi, sector_flow_20d_yi, sector_flow_60d_yi, hs300_ret_20d）。"""
        if factor.startswith("hs300_ret_") and factor.endswith("d"):
            try:
                w = int(factor[10:-1])
            except ValueError:
                return None
            if idx < w or len(self.benchmark_close) <= idx:
                return None
            b0, b1 = self.benchmark_close[idx - w], self.benchmark_close[idx]
            return round((b1 / b0 - 1.0) * 100.0, 4) if (b0 and b1 and b0 > 0) else None

        for prefix, series_key in (("broad_flow_", "broad_daily_flow_yi"), ("sector_flow_", "sector_daily_flow_yi")):
            if factor.startswith(prefix) and factor.endswith("d_yi"):
                try:
                    w = int(factor[len(prefix) : -4])
                except ValueError:
                    return None
                arr = self.market_series.get(series_key)
                if not arr or idx >= len(arr):
                    return None
                start = max(0, idx - w + 1)
                vals = [x for x in arr[start : idx + 1] if x is not None]
                return round(sum(vals), 4) if vals else None
        return None


class BacktestDataFeed:
    """统一加载本地 ETF 3 年日频库 + 任意 A 股/ETF 5 年前复权日线，构造成无未来函数 PanelData。"""

    def __init__(self, project_root: Path | None = None, etf_db_path: Path | None = None) -> None:
        self.project_root = project_root
        self.etf_db_path = etf_db_path or default_etf_db_path(project_root)

    def load_etf_universe(
        self,
        *,
        start_date: str = "",
        end_date: str = "",
        codes: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> PanelData:
        if self.etf_db_path is None or not self.etf_db_path.is_file():
            return PanelData(dates=[], assets={}, close={}, warnings=["未找到本地 etf_flow.db 数据库"])

        conn = sqlite3.connect(str(self.etf_db_path))
        conn.row_factory = sqlite3.Row
        try:
            meta_rows = conn.execute("SELECT code, name, category, sub_category FROM etf_meta").fetchall()
            all_meta = {str(r["code"]): dict(r) for r in meta_rows}
            code_set = set(codes) if codes else None
            cat_set = set(categories) if categories else None

            idx_rows = conn.execute(
                "SELECT trade_date, close FROM index_daily WHERE code='sh000300' ORDER BY trade_date ASC"
            ).fetchall()
            dates = [
                str(r["trade_date"])[:10]
                for r in idx_rows
                if (not start_date or str(r["trade_date"])[:10] >= start_date)
                and (not end_date or str(r["trade_date"])[:10] <= end_date)
            ]
            if not dates:
                return PanelData(dates=[], assets={}, close={}, warnings=["所选日期区间内无基准交易日数据"])
            date_to_idx = {d: i for i, d in enumerate(dates)}
            bench_map = {str(r["trade_date"])[:10]: float(r["close"]) for r in idx_rows if r["close"]}
            bench_close = [bench_map.get(d) for d in dates]

            daily_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(etf_daily)").fetchall()}
            has_acc_nav = "acc_nav" in daily_cols
            sel = "code, trade_date, shares, nav, acc_nav, aum" if has_acc_nav else "code, trade_date, shares, nav, aum"
            rows = conn.execute(
                f"SELECT {sel} FROM etf_daily WHERE trade_date >= ? AND trade_date <= ? ORDER BY code ASC, trade_date ASC",
                (dates[0], dates[-1]),
            ).fetchall()

            raw_by_code: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                c = str(r["code"])
                raw_by_code.setdefault(c, []).append({
                    "date": str(r["trade_date"])[:10],
                    "shares": float(r["shares"] or 0.0),
                    "nav": float(r["nav"] or 0.0),
                    "acc_nav": float(r["acc_nav"] or 0.0) if has_acc_nav else 0.0,
                    "aum": float(r["aum"] or 0.0),
                })

            n = len(dates)
            close_map: dict[str, list[float | None]] = {}
            tradable_map: dict[str, list[bool]] = {}
            flow_map: dict[str, list[float | None]] = {}
            aum_map: dict[str, list[float | None]] = {}
            assets_out: dict[str, dict[str, Any]] = {}
            broad_daily = [0.0] * n
            sector_daily = [0.0] * n

            for c, pts in raw_by_code.items():
                meta = all_meta.get(c) or {"code": c, "name": c, "category": "", "sub_category": ""}
                # 自动单位归一化（与第一阶段保持一致，兼容 QDII 最新日 nav=None）
                ref_pt = next((p for p in reversed(pts) if p["shares"] > 0 and p["nav"] > 0 and p["aum"] > 0), None)
                if ref_pt is not None:
                    aum_is_yuan = ref_pt["aum"] > 1e6
                    aum_yi_ref = ref_pt["aum"] / 1e8 if aum_is_yuan else ref_pt["aum"]
                    scale_to_yi = aum_yi_ref / (ref_pt["shares"] * ref_pt["nav"])
                else:
                    max_sh = max((p["shares"] for p in pts), default=0.0)
                    aum_is_yuan = False
                    scale_to_yi = 1e-8 if max_sh > 1e5 else 1.0

                use_acc = sum(1 for p in pts if p["acc_nav"] > 0) >= len(pts) * 0.7
                c_arr: list[float | None] = [None] * n
                tr_arr: list[bool] = [False] * n
                f_arr: list[float | None] = [None] * n
                a_arr: list[float | None] = [None] * n

                prev_sh = 0.0
                for p in pts:
                    idx = date_to_idx.get(p["date"])
                    if idx is None:
                        continue
                    px = p["acc_nav"] if (use_acc and p["acc_nav"] > 0) else p["nav"]
                    if px > 0:
                        c_arr[idx] = round(px, 5)
                        tr_arr[idx] = True
                    aum_v = p["aum"] / 1e8 if aum_is_yuan else p["aum"]
                    if aum_v > 0:
                        a_arr[idx] = round(aum_v, 3)
                    flow_v = 0.0
                    if prev_sh > 0 and p["shares"] > 0 and p["nav"] > 0:
                        if abs(p["shares"] / prev_sh - 1.0) <= 0.6:
                            flow_v = (p["shares"] - prev_sh) * p["nav"] * scale_to_yi
                    if p["shares"] > 0:
                        prev_sh = p["shares"]
                    f_arr[idx] = round(flow_v, 4)
                    if meta.get("category") == "宽基":
                        broad_daily[idx] += flow_v
                    elif meta.get("category") == "行业主题":
                        sector_daily[idx] += flow_v

                # 仅向前填充缺失交易日估值（停牌/QDII T+1），tr_arr 保持 False 严禁停牌假成交
                last_px: float | None = None
                last_aum: float | None = None
                for i in range(n):
                    if c_arr[i] is not None:
                        last_px = c_arr[i]
                    elif last_px is not None:
                        c_arr[i] = last_px
                    if a_arr[i] is not None:
                        last_aum = a_arr[i]
                    elif last_aum is not None:
                        a_arr[i] = last_aum

                include = True
                if code_set is not None and c not in code_set:
                    include = False
                if cat_set is not None and meta.get("category") not in cat_set and (code_set is None or c not in code_set):
                    include = False
                if include:
                    assets_out[c] = {
                        "code": c,
                        "name": meta.get("name", c),
                        "category": meta.get("category", ""),
                        "sub_category": meta.get("sub_category", ""),
                        "asset_type": "etf",
                    }
                    close_map[c] = c_arr
                    tradable_map[c] = tr_arr
                    flow_map[c] = f_arr
                    aum_map[c] = a_arr

            return PanelData(
                dates=dates,
                assets=assets_out,
                close=close_map,
                tradable=tradable_map,
                daily_flow_yi=flow_map,
                aum_yi=aum_map,
                benchmark_close=bench_close,
                benchmark_name="沪深300",
                adjustment_method="ETF 累计净值(acc_nav)",
                market_series={
                    "broad_daily_flow_yi": [round(x, 3) for x in broad_daily],
                    "sector_daily_flow_yi": [round(x, 3) for x in sector_daily],
                },
            )
        finally:
            conn.close()

    def load_custom_assets(
        self,
        codes: list[str],
        *,
        start_date: str = "",
        end_date: str = "",
        years: int = 3,
    ) -> PanelData:
        """支持任意 A 股代码 + 本地 ETF 代码混合加载成统一 PanelData（供自定义持仓组合压力测试与因子回测）。"""
        etf_panel = self.load_etf_universe(start_date=start_date, end_date=end_date)
        etf_codes_available = set(etf_panel.assets.keys())

        clean_targets: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in codes:
            c6, mkt = _clean_code6(raw)
            if len(c6) != 6:
                continue
            key = c6 if c6 in etf_codes_available else f"{c6}.{mkt.upper()}"
            if key not in seen:
                seen.add(key)
                clean_targets.append((key, c6))

        remote_needed = [(key, c6) for key, c6 in clean_targets if key not in etf_codes_available]
        remote_klines: dict[str, list[dict[str, Any]]] = {}
        warnings: list[str] = list(etf_panel.warnings)

        if remote_needed:
            with ThreadPoolExecutor(max_workers=min(6, len(remote_needed))) as pool:
                # 严格遵循 RQAlpha/Qlib 复权铁律：收益率回测强制使用后复权 HFQ（杜绝减法前复权虚增高股息收益）
                futs = {pool.submit(fetch_stock_daily_klines, key, years=years, adjust="hfq"): key for key, _ in remote_needed}
                for fut, key in futs.items():
                    try:
                        pts = fut.result()
                    except Exception as exc:
                        pts = []
                        warnings.append(f"{key} 历史日线拉取失败：{exc}")
                    if pts:
                        remote_klines[key] = pts
                    else:
                        warnings.append(f"{key} 未获取到历史日线")

        # 确定公共交易日时间轴
        if etf_panel.dates:
            dates = list(etf_panel.dates)
            bench_close = list(etf_panel.benchmark_close)
            market_series = dict(etf_panel.market_series)
        else:
            all_dates = sorted({
                p["date"]
                for pts in remote_klines.values()
                for p in pts
                if (not start_date or p["date"] >= start_date) and (not end_date or p["date"] <= end_date)
            })
            dates = all_dates
            bench_close = [None] * len(dates)
            market_series = {}

        if not dates:
            return PanelData(dates=[], assets={}, close={}, warnings=warnings or ["无可用历史交易日"])

        date_to_idx = {d: i for i, d in enumerate(dates)}
        n = len(dates)
        assets_out: dict[str, dict[str, Any]] = {}
        close_map: dict[str, list[float | None]] = {}
        open_map: dict[str, list[float | None]] = {}
        high_map: dict[str, list[float | None]] = {}
        low_map: dict[str, list[float | None]] = {}
        vol_map: dict[str, list[float | None]] = {}
        tradable_map: dict[str, list[bool]] = {}
        flow_map: dict[str, list[float | None]] = {}
        aum_map: dict[str, list[float | None]] = {}

        for key, _c6 in clean_targets:
            if key in etf_codes_available:
                assets_out[key] = dict(etf_panel.assets[key])
                close_map[key] = list(etf_panel.close[key])
                tradable_map[key] = list(etf_panel.tradable.get(key) or [x is not None for x in close_map[key]])
                flow_map[key] = list(etf_panel.daily_flow_yi[key])
                aum_map[key] = list(etf_panel.aum_yi[key])
            elif key in remote_klines:
                c_arr: list[float | None] = [None] * n
                o_arr: list[float | None] = [None] * n
                h_arr: list[float | None] = [None] * n
                l_arr: list[float | None] = [None] * n
                v_arr: list[float | None] = [None] * n
                tr_arr: list[bool] = [False] * n
                for p in remote_klines[key]:
                    idx = date_to_idx.get(p["date"])
                    if idx is not None and p.get("close"):
                        c_arr[idx] = float(p["close"])
                        o_arr[idx] = float(p["open"]) if p.get("open") else float(p["close"])
                        h_arr[idx] = float(p["high"]) if p.get("high") else float(p["close"])
                        l_arr[idx] = float(p["low"]) if p.get("low") else float(p["close"])
                        vol = float(p["volume"] or 0.0)
                        v_arr[idx] = vol
                        tr_arr[idx] = vol > 0
                last_px: float | None = None
                for i in range(n):
                    if c_arr[i] is not None:
                        last_px = c_arr[i]
                    elif last_px is not None:
                        c_arr[i] = last_px  # 仅冻结估值，tr_arr[i] 保持 False 严禁停牌成交
                assets_out[key] = {"code": key, "name": key, "category": "自定义标的", "sub_category": "", "asset_type": "stock"}
                close_map[key] = c_arr
                open_map[key] = o_arr
                high_map[key] = h_arr
                low_map[key] = l_arr
                vol_map[key] = v_arr
                tradable_map[key] = tr_arr

        return PanelData(
            dates=dates,
            assets=assets_out,
            close=close_map,
            open_px=open_map,
            high_px=high_map,
            low_px=low_map,
            volume=vol_map,
            tradable=tradable_map,
            daily_flow_yi=flow_map,
            aum_yi=aum_map,
            benchmark_close=bench_close,
            benchmark_name=etf_panel.benchmark_name,
            adjustment_method="个股后复权(HFQ) + ETF累计净值(acc_nav)",
            market_series=market_series,
            warnings=warnings,
        )
