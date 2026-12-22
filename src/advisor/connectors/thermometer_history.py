"""Dual-Thermometer Historical Backfill & Benchmark Overlay Engine.

Provides 30D / 60D / 120D / 250D historical series for:
1. Broad Macro & Policy Liquidity Thermometer (CN10Y, US10Y, VIX, USDCNY + live OMO snapshots)
2. A-Share Market Sentiment & Leverage Thermometer (SH+SZ turnover rolling percentile, Margin net buy,
   short-term market breadth/momentum proxy, growth-vs-large risk appetite + live Tonghuashun snapshots)
3. Benchmark index overlay (HS300, SSEC, ChiNext, STAR50, CSI500, CSI1000) with same-day &
   strictly leak-free 20D-forward lead-lag correlations.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from advisor.analysis.horizon_industry_flow import default_etf_db_path
from advisor.connectors.fuyao_data_layer import _http_get_json, _http_get_text, _to_float
from advisor.web.data_freshness import SHANGHAI, latest_cn_closed_trading_day, shanghai_now

BENCHMARK_SPECS: tuple[tuple[str, str], ...] = (
    ("sh000300", "沪深300"),
    ("sh000001", "上证指数"),
    ("sz399006", "创业板指"),
    ("sh000688", "科创50"),
    ("sh000905", "中证500"),
    ("sh000852", "中证1000"),
)
BENCHMARK_MAP: dict[str, str] = dict(BENCHMARK_SPECS)

_HIST_LOCK = threading.Lock()
_HIST_MEM_CACHE: dict[str, Any] = {"ts": 0.0, "key": "", "data": None}


def _clamp(val: float, lo: float = 5.0, hi: float = 95.0) -> float:
    return round(max(lo, min(hi, val)), 1)


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = min(len(xs), len(ys))
    if n < 12:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    dx = sum((xs[i] - mx) ** 2 for i in range(n))
    dy = sum((ys[i] - my) ** 2 for i in range(n))
    if dx <= 1e-12 or dy <= 1e-12:
        return None
    return round(num / math.sqrt(dx * dy), 3)


def _fetch_bonds_history(limit: int = 280) -> dict[str, dict[str, float | None]]:
    data = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_WEB_TREASURYYIELD",
            "columns": "SOLAR_DATE,EMM00166466,EMG00001310",
            "pageSize": limit,
            "sortColumns": "SOLAR_DATE",
            "sortTypes": "-1",
        },
        timeout=8.0,
        retries=2,
        bypass_proxy=True,
    )
    rows = ((data or {}).get("result") or {}).get("data") or []
    out: dict[str, dict[str, float | None]] = {}
    for r in rows:
        dt = str(r.get("SOLAR_DATE") or "")[:10]
        if len(dt) != 10:
            continue
        out[dt] = {
            "cn10y": _to_float(r.get("EMM00166466")),
            "us10y": _to_float(r.get("EMG00001310")),
        }
    return out


def _fetch_margin_history(limit: int = 280) -> dict[str, dict[str, float | None]]:
    data = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_RZRQ_LSHJ",
            "columns": "DIM_DATE,RZRQYE,RZJME",
            "pageSize": limit,
            "sortColumns": "DIM_DATE",
            "sortTypes": "-1",
        },
        timeout=8.0,
        retries=2,
        bypass_proxy=True,
    )
    rows = ((data or {}).get("result") or {}).get("data") or []
    out: dict[str, dict[str, float | None]] = {}
    for r in rows:
        dt = str(r.get("DIM_DATE") or "")[:10]
        if len(dt) != 10:
            continue
        rz_raw = _to_float(r.get("RZJME"))
        bal_raw = _to_float(r.get("RZRQYE"))
        out[dt] = {
            "net_buy_yi": round(rz_raw / 1e8, 2) if rz_raw is not None else None,
            "balance_yi": round(bal_raw / 1e8, 2) if bal_raw is not None else None,
        }
    return out


def _fetch_yahoo_history(sym: str) -> dict[str, float]:
    payload = _http_get_json(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
        params={"range": "1y", "interval": "1d"},
        timeout=7.0,
        retries=2,
        bypass_proxy=False,
    )
    if not payload:
        payload = _http_get_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
            params={"range": "1y", "interval": "1d"},
            timeout=7.0,
            retries=1,
            bypass_proxy=True,
        )
    out: dict[str, float] = {}
    try:
        res = ((payload or {}).get("chart") or {}).get("result") or []
        if not res:
            return out
        stamps = res[0].get("timestamp") or []
        closes = (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        for ts, c in zip(stamps, closes):
            if ts is None or c is None:
                continue
            dt = datetime.fromtimestamp(int(ts), tz=SHANGHAI).strftime("%Y-%m-%d")
            out[dt] = round(float(c), 4)
    except Exception:
        return out
    return out


def _fetch_tencent_index_kline(symbol: str, limit: int = 280) -> dict[str, dict[str, float]]:
    text = _http_get_text(
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{limit},",
        timeout=7.0,
        retries=2,
        bypass_proxy=True,
    )
    if not text:
        return {}
    out: dict[str, dict[str, float]] = {}
    try:
        payload = json.loads(text)
        node = (payload.get("data") or {}).get(symbol) or {}
        days = node.get("day") or node.get("qfqday") or []
        for row in days:
            if not isinstance(row, list) or len(row) < 6:
                continue
            dt = str(row[0])[:10]
            close_v = _to_float(row[2])
            vol_v = _to_float(row[5])
            if len(dt) == 10 and close_v is not None and close_v > 0:
                out[dt] = {"close": round(close_v, 3), "vol": float(vol_v or 0.0)}
    except Exception:
        return out
    return out


def _load_etf_db_indices(project_root: Path | None, limit: int = 280) -> dict[str, dict[str, float]]:
    db_path = default_etf_db_path(project_root)
    if db_path is None or not db_path.is_file():
        return {}
    out: dict[str, dict[str, float]] = {}
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            for code, _ in BENCHMARK_SPECS:
                rows = conn.execute(
                    "SELECT trade_date, close FROM index_daily WHERE code=? ORDER BY trade_date DESC LIMIT ?",
                    (code, limit),
                ).fetchall()
                if rows:
                    out[code] = {str(r["trade_date"]): round(float(r["close"]), 3) for r in reversed(rows) if r["close"]}
        finally:
            conn.close()
    except Exception:
        return {}
    return out


def _ffill_value(series_map: dict[str, Any], target_date: str, sorted_keys: list[str]) -> Any:
    """Strictly leak-free forward fill: return latest available entry with key <= target_date."""
    if target_date in series_map:
        return series_map[target_date]
    lo, hi = 0, len(sorted_keys) - 1
    ans = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if sorted_keys[mid] <= target_date:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return series_map[sorted_keys[ans]] if ans >= 0 else None


def _build_mock_history(now: datetime | None = None) -> dict[str, Any]:
    cur = shanghai_now(now).date()
    dates: list[str] = []
    d = cur
    while len(dates) < 120:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d -= timedelta(days=1)
    dates.reverse()

    macro_scores: list[float] = []
    sent_scores: list[float] = []
    benchmarks: dict[str, list[float | None]] = {code: [] for code, _ in BENCHMARK_SPECS}
    for i, _dt in enumerate(dates):
        wave = math.sin(i / 10.0)
        macro_s = round(56.0 + 10.0 * math.sin(i / 14.0) + (i / 120.0) * 6.0, 1)
        sent_s = round(50.0 + 18.0 * wave + (i / 120.0) * 8.0, 1)
        macro_scores.append(max(10.0, min(90.0, macro_s)))
        sent_scores.append(max(10.0, min(90.0, sent_s)))
        base_map = {
            "sh000300": 3900.0,
            "sh000001": 3500.0,
            "sz399006": 2250.0,
            "sh000688": 1020.0,
            "sh000905": 5800.0,
            "sh000852": 6200.0,
        }
        for code, base in base_map.items():
            beta = 1.4 if code in ("sz399006", "sh000688") else 1.0
            benchmarks[code].append(round(base * (1.0 + 0.0012 * i * beta + 0.03 * wave * beta), 2))

    return {
        "as_of": dates[-1],
        "generated_at": shanghai_now(now).isoformat(timespec="seconds"),
        "dates": dates,
        "macro_scores": macro_scores,
        "sentiment_scores": sent_scores,
        "point_sources": ["backfill"] * len(dates),
        "benchmarks": benchmarks,
        "methodology": "Mock 离线测试历史序列",
    }


def _compute_full_history(project_root: Path | None, db=None, now: datetime | None = None) -> dict[str, Any]:
    if os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
        return _build_mock_history(now)

    etf_db_idx = _load_etf_db_indices(project_root, limit=280)

    kline_symbols = ("sh000001", "sz399001", "sh000300", "sz399006", "sh000688", "sh000905", "sh000852")
    with ThreadPoolExecutor(max_workers=8) as pool:
        f_bonds = pool.submit(_fetch_bonds_history, 280)
        f_margin = pool.submit(_fetch_margin_history, 280)
        f_vix = pool.submit(_fetch_yahoo_history, "%5EVIX")
        f_cny = pool.submit(_fetch_yahoo_history, "CNY%3DX")
        f_klines = {sym: pool.submit(_fetch_tencent_index_kline, sym, 280) for sym in kline_symbols}

        bonds_map = f_bonds.result() or {}
        margin_map = f_margin.result() or {}
        vix_map = f_vix.result() or {}
        cny_map = f_cny.result() or {}
        klines = {sym: (fut.result() or {}) for sym, fut in f_klines.items()}

    # Build master A-share trading calendar from sh000001 (fallback to etf_flow.db)
    sh_kl = klines.get("sh000001") or {}
    sz_kl = klines.get("sz399001") or {}
    dates = sorted(sh_kl.keys())
    if not dates and etf_db_idx.get("sh000300"):
        dates = sorted(etf_db_idx["sh000300"].keys())
    if not dates:
        return {
            "as_of": "",
            "generated_at": shanghai_now(now).isoformat(timespec="seconds"),
            "dates": [],
            "macro_scores": [],
            "sentiment_scores": [],
            "point_sources": [],
            "benchmarks": {code: [] for code, _ in BENCHMARK_SPECS},
            "methodology": "上游历史数据暂不可用",
        }
    dates = dates[-260:]

    # Live snapshots from SQLite (for dates where full intraday/close OMO & limit-up pools were captured)
    live_by_date: dict[str, dict[str, Any]] = {}
    if db is not None and hasattr(db, "list_macro_snapshots"):
        try:
            for row in db.list_macro_snapshots(limit=260):
                dt = str(row.get("snapshot_date") or "")[:10]
                payload = row.get("payload") or {}
                if len(dt) == 10 and isinstance(payload, dict):
                    live_by_date[dt] = payload
        except Exception:
            pass

    bond_keys = sorted(bonds_map.keys())
    margin_keys = sorted(margin_map.keys())
    vix_keys = sorted(vix_map.keys())
    cny_keys = sorted(cny_map.keys())

    # Merge benchmark closes (Tencent latest + etf_flow.db fallback)
    benchmarks: dict[str, list[float | None]] = {}
    for code, _ in BENCHMARK_SPECS:
        t_map = klines.get(code) or {}
        d_map = etf_db_idx.get(code) or {}
        arr: list[float | None] = []
        last_val: float | None = None
        for dt in dates:
            v = (t_map.get(dt) or {}).get("close")
            if v is None:
                v = d_map.get(dt)
            if v is not None:
                last_val = round(float(v), 3)
            arr.append(last_val)
        benchmarks[code] = arr

    # Precompute daily combined SH+SZ volume & returns for strictly leak-free rolling sentiment score
    sh_closes = [(sh_kl.get(dt) or {}).get("close") for dt in dates]
    sz_closes = [(sz_kl.get(dt) or {}).get("close") for dt in dates]
    comb_vols: list[float | None] = []
    for dt in dates:
        v1 = (sh_kl.get(dt) or {}).get("vol")
        v2 = (sz_kl.get(dt) or {}).get("vol")
        if v1 and v2:
            comb_vols.append(v1 + v2)
        elif v1:
            comb_vols.append(v1)
        else:
            comb_vols.append(None)

    hs300_arr = benchmarks.get("sh000300") or []
    cyb_arr = benchmarks.get("sz399006") or []

    macro_scores: list[float | None] = []
    sent_scores: list[float | None] = []
    point_sources: list[str] = []

    for i, dt in enumerate(dates):
        live = live_by_date.get(dt) or {}
        live_bm_score = _to_float((live.get("broad_macro") or {}).get("score"))
        live_ms_score = _to_float((live.get("market_sentiment") or {}).get("score"))

        # 1) Broad Macro historical score (same formulas as fuyao_data_layer.py)
        m_w_sum = 0.0
        m_w_tot = 0.0
        b_item = _ffill_value(bonds_map, dt, bond_keys) if bond_keys else None
        if isinstance(b_item, dict):
            cn10y = b_item.get("cn10y")
            us10y = b_item.get("us10y")
            if cn10y is not None:
                m_w_sum += _clamp(50.0 + (2.5 - cn10y) * 25.0) * 0.25
                m_w_tot += 0.25
            if us10y is not None:
                m_w_sum += _clamp(65.0 - (us10y - 3.8) * 25.0) * 0.25
                m_w_tot += 0.25
        vix_v = _ffill_value(vix_map, dt, vix_keys) if vix_keys else None
        if vix_v is not None:
            m_w_sum += _clamp(82.0 - (vix_v - 12.0) * 2.7) * 0.25
            m_w_tot += 0.25
        cny_v = _ffill_value(cny_map, dt, cny_keys) if cny_keys else None
        if cny_v is not None:
            m_w_sum += _clamp(55.0 + (7.10 - cny_v) * 60.0) * 0.25
            m_w_tot += 0.25

        hist_macro = round(m_w_sum / m_w_tot, 1) if m_w_tot > 0 else None
        final_macro = round(live_bm_score, 1) if live_bm_score is not None else hist_macro

        # 2) Market Sentiment historical score (strictly <= i rolling window, zero lookahead)
        s_w_sum = 0.0
        s_w_tot = 0.0
        cur_vol = comb_vols[i]
        if cur_vol is not None:
            win_vols = [v for v in comb_vols[max(0, i - 59): i + 1] if v is not None]
            if len(win_vols) >= 10:
                rank = sum(1 for v in win_vols if v <= cur_vol)
                vol_score = _clamp(rank / len(win_vols) * 100.0)
            else:
                vol_score = 50.0
            s_w_sum += vol_score * 0.35
            s_w_tot += 0.35

        m_item = _ffill_value(margin_map, dt, margin_keys) if margin_keys else None
        if isinstance(m_item, dict) and m_item.get("net_buy_yi") is not None:
            rz_net = float(m_item["net_buy_yi"])
            rz_score = _clamp(50.0 + (rz_net / 120.0) * 35.0)
            s_w_sum += rz_score * 0.25
            s_w_tot += 0.25

        # Market breadth/momentum proxy (equal-weighted SH & SZ 1D + 5D return)
        rets_1d: list[float] = []
        rets_5d: list[float] = []
        for arr in (sh_closes, sz_closes):
            if i >= 1 and arr[i] and arr[i - 1]:
                rets_1d.append((arr[i] / arr[i - 1] - 1.0) * 100.0)
            if i >= 5 and arr[i] and arr[i - 5]:
                rets_5d.append((arr[i] / arr[i - 5] - 1.0) * 100.0)
        if rets_1d or rets_5d:
            r1 = sum(rets_1d) / len(rets_1d) if rets_1d else 0.0
            r5 = sum(rets_5d) / len(rets_5d) if rets_5d else 0.0
            mom_score = _clamp(50.0 + r1 * 12.0 + r5 * 4.5)
            s_w_sum += mom_score * 0.25
            s_w_tot += 0.25

        # Growth risk appetite (ChiNext 5D vs HS300 5D)
        if i >= 5 and cyb_arr[i] and cyb_arr[i - 5] and hs300_arr[i] and hs300_arr[i - 5]:
            cyb_5 = (cyb_arr[i] / cyb_arr[i - 5] - 1.0) * 100.0
            hs_5 = (hs300_arr[i] / hs300_arr[i - 5] - 1.0) * 100.0
            risk_score = _clamp(50.0 + (cyb_5 - hs_5) * 6.0)
            s_w_sum += risk_score * 0.15
            s_w_tot += 0.15

        hist_sent = round(s_w_sum / s_w_tot, 1) if s_w_tot > 0 else None
        final_sent = round(live_ms_score, 1) if live_ms_score is not None else hist_sent

        macro_scores.append(final_macro)
        sent_scores.append(final_sent)
        point_sources.append("live" if (live_bm_score is not None or live_ms_score is not None) else "backfill")

    return {
        "as_of": dates[-1],
        "generated_at": shanghai_now(now).isoformat(timespec="seconds"),
        "dates": dates,
        "macro_scores": macro_scores,
        "sentiment_scores": sent_scores,
        "point_sources": point_sources,
        "benchmarks": benchmarks,
        "methodology": (
            "宏观历史按中债10Y/美债10Y/VIX/汇率同口径回算（含当日已录央行OMO实测快照）；"
            "情绪历史按两市成交量60D滚动分位+全市场融资净买入+大盘动量+双创风偏严格无未来函数回算，当日优先融合同花顺涨跌停实测分。"
        ),
    }


def _compute_series_stats(
    scores: list[float | None],
    bm_closes: list[float | None],
) -> dict[str, Any]:
    valid_pairs = [(i, s) for i, s in enumerate(scores) if isinstance(s, (int, float))]
    if not valid_pairs:
        return {
            "latest": None,
            "delta_5d": None,
            "delta_20d": None,
            "window_pct_rank": None,
            "corr_same_day": None,
            "corr_lead_20d": None,
        }
    latest_idx, latest_val = valid_pairs[-1]
    prev_5 = scores[latest_idx - 5] if latest_idx >= 5 else None
    prev_20 = scores[latest_idx - 20] if latest_idx >= 20 else None
    all_vals = [v for _, v in valid_pairs]
    pct_rank = round(sum(1 for v in all_vals if v <= latest_val) / len(all_vals) * 100.0, 1)

    # Same-day correlation against benchmark close
    sx, sy = [], []
    for s, c in zip(scores, bm_closes):
        if isinstance(s, (int, float)) and isinstance(c, (int, float)):
            sx.append(float(s))
            sy.append(float(c))
    corr_same = _pearson(sx, sy)

    # Strictly leak-free lead correlation: score[t] vs future 20D benchmark return
    lx, ly = [], []
    n = min(len(scores), len(bm_closes))
    for i in range(0, max(0, n - 20)):
        s = scores[i]
        c0 = bm_closes[i]
        c20 = bm_closes[i + 20]
        if isinstance(s, (int, float)) and isinstance(c0, (int, float)) and isinstance(c20, (int, float)) and c0 > 0:
            lx.append(float(s))
            ly.append((c20 / c0 - 1.0) * 100.0)
    corr_lead_20d = _pearson(lx, ly)

    return {
        "latest": round(float(latest_val), 1),
        "delta_5d": round(float(latest_val - prev_5), 1) if isinstance(prev_5, (int, float)) else None,
        "delta_20d": round(float(latest_val - prev_20), 1) if isinstance(prev_20, (int, float)) else None,
        "window_pct_rank": pct_rank,
        "corr_same_day": corr_same,
        "corr_lead_20d": corr_lead_20d,
    }


def get_thermometer_history(
    *,
    project_root: Path | None = None,
    db=None,
    days: int = 60,
    benchmark: str = "sh000300",
    force_refresh: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return dual-thermometer historical series aligned with the requested benchmark index."""
    days_clamped = max(15, min(260, int(days or 60)))
    bm_code = benchmark if benchmark in BENCHMARK_MAP else "sh000300"
    current = shanghai_now(now)
    closed_day = latest_cn_closed_trading_day(current).isoformat()
    cache_path = (Path(project_root) / "data_cache" / "processed" / "thermometer_history_v1.json") if project_root else None
    is_mock = os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock"

    raw_full: dict[str, Any] | None = None
    cache_key = f"{closed_day}:{'mock' if is_mock else 'live'}"

    with _HIST_LOCK:
        if (
            not force_refresh
            and _HIST_MEM_CACHE["data"] is not None
            and _HIST_MEM_CACHE["key"] == cache_key
            and (time.monotonic() - _HIST_MEM_CACHE["ts"]) < 900.0
        ):
            raw_full = _HIST_MEM_CACHE["data"]

    if raw_full is None and not force_refresh and not is_mock and cache_path and cache_path.is_file():
        try:
            disk = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(disk, dict) and str(disk.get("as_of") or "") >= closed_day and disk.get("dates"):
                raw_full = disk
        except Exception:
            raw_full = None

    if raw_full is None:
        raw_full = _compute_full_history(project_root, db=db, now=current)
        if raw_full.get("dates"):
            with _HIST_LOCK:
                _HIST_MEM_CACHE["ts"] = time.monotonic()
                _HIST_MEM_CACHE["key"] = cache_key
                _HIST_MEM_CACHE["data"] = raw_full
            if cache_path and not is_mock:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(raw_full, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass

    all_dates: list[str] = list(raw_full.get("dates") or [])
    all_macro: list[float | None] = list(raw_full.get("macro_scores") or [])
    all_sent: list[float | None] = list(raw_full.get("sentiment_scores") or [])
    all_src: list[str] = list(raw_full.get("point_sources") or [])
    bm_all: list[float | None] = list((raw_full.get("benchmarks") or {}).get(bm_code) or [])

    # Also overlay latest live SQLite snapshots on top of cached history so today's calibration reflects immediately
    if db is not None and hasattr(db, "list_macro_snapshots") and not is_mock and all_dates:
        try:
            date_idx = {d: i for i, d in enumerate(all_dates)}
            for row in db.list_macro_snapshots(limit=10):
                dt = str(row.get("snapshot_date") or "")[:10]
                idx = date_idx.get(dt)
                if idx is None:
                    continue
                pl = row.get("payload") or {}
                b_s = _to_float((pl.get("broad_macro") or {}).get("score"))
                m_s = _to_float((pl.get("market_sentiment") or {}).get("score"))
                if b_s is not None:
                    all_macro[idx] = round(b_s, 1)
                    all_src[idx] = "live"
                if m_s is not None:
                    all_sent[idx] = round(m_s, 1)
                    all_src[idx] = "live"
        except Exception:
            pass

    dates = all_dates[-days_clamped:]
    macro_scores = all_macro[-days_clamped:]
    sent_scores = all_sent[-days_clamped:]
    point_sources = all_src[-days_clamped:]
    bm_closes = bm_all[-days_clamped:] if bm_all else [None] * len(dates)

    # Benchmark cumulative return % relative to first valid close in the window
    first_close = next((c for c in bm_closes if isinstance(c, (int, float)) and c > 0), None)
    bm_pct = [
        round((c / first_close - 1.0) * 100.0, 2) if (first_close and isinstance(c, (int, float))) else None
        for c in bm_closes
    ]
    bm_window_ret = next((p for p in reversed(bm_pct) if p is not None), None)

    macro_stats = _compute_series_stats(macro_scores, bm_closes)
    sent_stats = _compute_series_stats(sent_scores, bm_closes)
    # Use full 1Y series for lead-20D correlation if selected window is too short (e.g. 30D)
    full_macro_stats = _compute_series_stats(all_macro, bm_all)
    full_sent_stats = _compute_series_stats(all_sent, bm_all)
    if macro_stats["corr_lead_20d"] is None:
        macro_stats["corr_lead_20d"] = full_macro_stats["corr_lead_20d"]
    if sent_stats["corr_lead_20d"] is None:
        sent_stats["corr_lead_20d"] = full_sent_stats["corr_lead_20d"]

    return {
        "as_of": dates[-1] if dates else "",
        "days": days_clamped,
        "available_days": len(all_dates),
        "benchmark": {"code": bm_code, "name": BENCHMARK_MAP[bm_code], "window_return_pct": bm_window_ret},
        "benchmarks": [{"code": c, "name": n} for c, n in BENCHMARK_SPECS],
        "dates": dates,
        "macro_scores": macro_scores,
        "sentiment_scores": sent_scores,
        "point_sources": point_sources,
        "benchmark_close": bm_closes,
        "benchmark_pct": bm_pct,
        "stats": {
            "macro": macro_stats,
            "sentiment": sent_stats,
        },
        "methodology": raw_full.get("methodology") or "",
    }
