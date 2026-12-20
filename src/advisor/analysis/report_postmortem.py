from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from advisor.analysis.horizon_industry_flow import default_etf_db_path
from advisor.analysis.stock_quant_anchors import fetch_stock_daily_klines


def _load_hs300_series(project_root: Path | None = None) -> list[dict[str, Any]]:
    db_path = default_etf_db_path(project_root)
    if db_path is None or not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT trade_date, close FROM index_daily WHERE code='sh000300' ORDER BY trade_date ASC"
        ).fetchall()
        return [{"date": str(r[0])[:10], "close": float(r[1])} for r in rows if r[1]]
    finally:
        conn.close()


def evaluate_report_postmortem(
    baseline_date: str,
    stock_klines: list[dict[str, Any]],
    benchmark_klines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按报告基准日对齐首个可交易日收盘价，计算 20D/60D/120D 区间收益、相对沪深 300 超额与最大回撤。"""
    base_str = str(baseline_date or "")[:10]
    bars = [b for b in sorted(stock_klines, key=lambda x: x["date"]) if b.get("date", "") >= base_str and b.get("close")]
    if not bars:
        return {
            "baseline_date": base_str,
            "baseline_price": None,
            "latest_price": None,
            "latest_date": "",
            "trading_days_elapsed": 0,
            "status": "待首个交易日入账",
        }

    base_bar = bars[0]
    base_price = float(base_bar["close"])
    latest_bar = bars[-1]
    latest_price = float(latest_bar["close"])
    elapsed = len(bars) - 1

    def _ret_at(offset: int) -> float | None:
        if len(bars) <= offset:
            return None
        return round((float(bars[offset]["close"]) / base_price - 1.0) * 100.0, 2)

    ret_20 = _ret_at(20)
    ret_60 = _ret_at(60)
    ret_120 = _ret_at(120)
    ret_latest = round((latest_price / base_price - 1.0) * 100.0, 2)

    # 期间最大回撤（最多取 120 个交易日）
    window_bars = bars[:121]
    peak = base_price
    mdd = 0.0
    for b in window_bars:
        c = float(b["close"])
        if c > peak:
            peak = c
        dd = (c / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd

    # 同期沪深 300 基准收益与超额
    bench_base: float | None = None
    excess_60: float | None = None
    excess_120: float | None = None
    if benchmark_klines:
        b_map = {b["date"]: float(b["close"]) for b in benchmark_klines if b.get("close")}
        bench_base = b_map.get(base_bar["date"])
        if bench_base and bench_base > 0:
            if ret_60 is not None and len(bars) > 60:
                b60 = b_map.get(bars[60]["date"])
                if b60:
                    excess_60 = round(ret_60 - (b60 / bench_base - 1.0) * 100.0, 2)
            if ret_120 is not None and len(bars) > 120:
                b120 = b_map.get(bars[120]["date"])
                if b120:
                    excess_120 = round(ret_120 - (b120 / bench_base - 1.0) * 100.0, 2)

    if elapsed >= 120:
        status = f"120D闭环（{ret_120:+.1f}%）" if ret_120 is not None else "120D闭环"
    elif elapsed >= 60:
        status = f"60D中期考核（{ret_60:+.1f}%）" if ret_60 is not None else "60D中期考核"
    elif elapsed >= 20:
        status = f"20D跟踪中（{ret_20:+.1f}%）" if ret_20 is not None else "20D跟踪中"
    else:
        status = f"观察期（已过 {elapsed} 交易日 · {ret_latest:+.1f}%）"

    return {
        "baseline_date": base_bar["date"],
        "baseline_price": round(base_price, 3),
        "benchmark_baseline": round(bench_base, 2) if bench_base is not None else None,
        "ret_20d": ret_20,
        "ret_60d": ret_60,
        "ret_120d": ret_120,
        "ret_latest": ret_latest,
        "excess_60d": excess_60,
        "excess_120d": excess_120,
        "max_drawdown_120d": round(mdd, 2),
        "latest_price": round(latest_price, 3),
        "latest_date": latest_bar["date"],
        "trading_days_elapsed": elapsed,
        "status": status,
    }


def refresh_stock_report_tracking(
    db: Any,
    project_root: Path | None = None,
    *,
    limit: int = 25,
) -> dict[str, Any]:
    """批量对已归档个股深度报告执行 20D/60D/120D 事后验真，写回 SQLite report_tracking_outcomes。"""
    reports = db.list_stock_deep_dive_reports()[:limit]
    if not reports:
        return {"updated": 0, "items": []}

    mock_mode = os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock"
    bench = _load_hs300_series(project_root) if not mock_mode else []
    kline_cache: dict[str, list[dict[str, Any]]] = {}
    updated = 0

    for rep in reports:
        code = str(rep.get("stock_code") or "").strip()
        if not code:
            continue
        if code not in kline_cache:
            kline_cache[code] = [] if mock_mode else fetch_stock_daily_klines(code, years=2, timeout=6.0)
        res = evaluate_report_postmortem(str(rep.get("report_date") or ""), kline_cache[code], bench)
        db.upsert_report_tracking({
            "report_type": "stock",
            "report_id": str(rep.get("id") or ""),
            "subject_code": code,
            "subject_name": str(rep.get("stock_name") or code),
            "baseline_date": res["baseline_date"] or str(rep.get("report_date") or ""),
            "baseline_price": res["baseline_price"],
            "benchmark_baseline": res.get("benchmark_baseline"),
            "ret_20d": res.get("ret_20d"),
            "ret_60d": res.get("ret_60d"),
            "ret_120d": res.get("ret_120d"),
            "excess_60d": res.get("excess_60d"),
            "excess_120d": res.get("excess_120d"),
            "max_drawdown_120d": res.get("max_drawdown_120d"),
            "latest_price": res.get("latest_price"),
            "latest_date": res.get("latest_date") or "",
            "status": res["status"],
        })
        updated += 1

    return {"updated": updated, "items": db.list_report_tracking(report_type="stock", limit=limit)}
