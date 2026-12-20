from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from advisor.connectors.free_market_data import _http_get_json, _to_float

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _clean_code6(stock_code: str) -> tuple[str, str]:
    raw = str(stock_code or "").strip().upper()
    digits = "".join(ch for ch in raw if ch.isdigit())
    code6 = digits[:6]
    if raw.endswith(".SH") or code6.startswith(("6", "9")):
        market = "sh"
    elif raw.endswith(".BJ") or code6.startswith(("4", "8")):
        market = "bj"
    else:
        market = "sz"
    return code6, market


def fetch_stock_daily_klines(
    stock_code: str,
    *,
    years: int = 5,
    timeout: float = 8.0,
    adjust: str = "qfq",
) -> list[dict[str, Any]]:
    """通过腾讯日 K 接口分段拉取近 3–5 年日线（支持 qfq 前复权 / hfq 后复权 / '' 不复权）。"""
    code6, market = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    sym = f"{market}{code6}"
    adj = adjust if adjust in ("qfq", "hfq", "") else "qfq"
    today = datetime.now(SHANGHAI_TZ).date()
    start_year = today.year - max(1, years)
    # 腾讯单次最多 ~640 根日 K，按 2 年分段拼接即可稳定覆盖 5 年
    segments: list[tuple[str, str]] = []
    cur = date(start_year, 1, 1)
    while cur <= today:
        seg_end = min(today, date(cur.year + 2, cur.month, min(cur.day, 28)))
        segments.append((cur.isoformat(), seg_end.isoformat()))
        cur = seg_end + timedelta(days=1)

    by_date: dict[str, dict[str, Any]] = {}
    for seg_start, seg_end in segments:
        param = f"{sym},day,{seg_start},{seg_end},640,{adj}" if adj else f"{sym},day,{seg_start},{seg_end},640"
        data = _http_get_json(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            params={"param": param},
            timeout=timeout,
            bypass_proxy=True,
        )
        node = ((data.get("data") or {}).get(sym)) or {}
        rows = node.get(f"{adj}day") if adj else None
        if not rows:
            rows = node.get("day") or node.get("qfqday") or node.get("hfqday") or []
        for r in rows:
            if not isinstance(r, list) or len(r) < 6:
                continue
            d = str(r[0])[:10]
            close = _to_float(r[2])
            vol = _to_float(r[5])
            if len(d) == 10 and close is not None and close > 0:
                by_date[d] = {
                    "date": d,
                    "open": _to_float(r[1]),
                    "close": round(close, 3),
                    "high": _to_float(r[3]),
                    "low": _to_float(r[4]),
                    "volume": vol,
                }
    return [by_date[d] for d in sorted(by_date)]


def fetch_stock_quarterly_financials(stock_code: str, *, limit: int = 28, timeout: float = 8.0) -> list[dict[str, Any]]:
    """从东财数据中心获取近 5–7 年季度核心财报（含真实公告披露日 NOTICE_DATE，杜绝未来函数）。"""
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_F10_FINANCE_MAINFINADATA",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code6}")',
            "pageNumber": 1,
            "pageSize": limit,
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    rows = ((res.get("result") or {}).get("data")) or []
    out: list[dict[str, Any]] = []
    for r in rows:
        report_date = str(r.get("REPORT_DATE") or "")[:10]
        notice_date = str(r.get("NOTICE_DATE") or r.get("UPDATE_DATE") or "")[:10]
        if len(report_date) != 10:
            continue
        # 若缺公告日则保守推后 45 天（年报推后 120 天），绝不提前泄漏未来财报
        if len(notice_date) != 10:
            rd = date.fromisoformat(report_date)
            lag = 120 if report_date.endswith("-12-31") else 45
            notice_date = (rd + timedelta(days=lag)).isoformat()
        out.append({
            "report_date": report_date,
            "report_type": str(r.get("REPORT_TYPE") or ""),
            "report_name": str(r.get("REPORT_DATE_NAME") or ""),
            "notice_date": notice_date,
            "eps": _to_float(r.get("EPSJB")),
            "bps": _to_float(r.get("BPS")),
            "revenue": _to_float(r.get("TOTALOPERATEREVE")),
            "net_profit": _to_float(r.get("PARENTNETPROFIT")),
            "revenue_yoy_pct": _to_float(r.get("TOTALOPERATEREVETZ")),
            "profit_yoy_pct": _to_float(r.get("PARENTNETPROFITTZ")),
            "deduct_profit_yoy_pct": _to_float(r.get("KCFJCXSYJLRTZ")),
            "gross_margin_pct": _to_float(r.get("XSMLL")),
            "net_margin_pct": _to_float(r.get("XSJLL")),
            "roe_pct": _to_float(r.get("ROEJQ")),
            "ocf": _to_float(r.get("NETCASH_OPERATE_PK")),
            "ocf_to_profit": _to_float(r.get("NCO_NETPROFIT")),
            "operate_cycle_days": _to_float(r.get("OPERATE_CYCLE")),
        })
    out.sort(key=lambda x: x["report_date"])
    return out


def fetch_stock_sellside_reports(stock_code: str, *, days_back: int = 220, timeout: float = 8.0) -> list[dict[str, Any]]:
    """获取近 220 天卖方研报盈利预测列表，用于计算 90 日一致预期 EPS 上修/下修。"""
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    today = datetime.now(SHANGHAI_TZ).date()
    begin = (today - timedelta(days=days_back)).isoformat()
    end = today.isoformat()
    res = _http_get_json(
        "https://reportapi.eastmoney.com/report/list",
        params={
            "industryCode": "*",
            "pageSize": 60,
            "industry": "*",
            "rating": "",
            "ratingChange": "",
            "beginTime": begin,
            "endTime": end,
            "pageNo": 1,
            "fields": "",
            "qType": 0,
            "code": code6,
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    items = res.get("data") or []
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        pub = str(it.get("publishDate") or "")[:10]
        if len(pub) != 10:
            continue
        out.append({
            "publish_date": pub,
            "org": str(it.get("orgSName") or it.get("orgName") or "").strip(),
            "title": str(it.get("title") or "").strip(),
            "rating": str(it.get("emRatingName") or "").strip(),
            "eps_this_year": _to_float(it.get("predictThisYearEps")),
            "eps_next_year": _to_float(it.get("predictNextYearEps")),
            "eps_next_two_year": _to_float(it.get("predictNextTwoYearEps")),
            "pe_this_year": _to_float(it.get("predictThisYearPe")),
        })
    out.sort(key=lambda x: x["publish_date"], reverse=True)
    return out


def fetch_stock_unlock_schedule(stock_code: str, *, timeout: float = 8.0) -> list[dict[str, Any]]:
    """获取限售股解禁计划（用于未来 120 日供给排雷）。"""
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_LIFT_STAGE",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code6}")',
            "pageNumber": 1,
            "pageSize": 20,
            "sortColumns": "FREE_DATE",
            "sortTypes": "-1",
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    rows = ((res.get("result") or {}).get("data")) or []
    out: list[dict[str, Any]] = []
    for r in rows:
        fdate = str(r.get("FREE_DATE") or "")[:10]
        if len(fdate) != 10:
            continue
        raw_total = _to_float(r.get("TOTAL_RATIO"))
        raw_free = _to_float(r.get("FREE_RATIO"))
        # 东财 RPT_LIFT_STAGE 的 TOTAL_RATIO / FREE_RATIO 以小数存储（如 0.3378 = 33.78%）
        total_pct = round(raw_total * 100.0, 2) if raw_total is not None and 0 < raw_total <= 1.0 else (round(raw_total, 2) if raw_total is not None else None)
        free_pct = round(raw_free * 100.0, 2) if raw_free is not None and 0 < raw_free <= 1.0 else (round(raw_free, 2) if raw_free is not None else None)
        out.append({
            "free_date": fdate,
            "free_shares_wan": _to_float(r.get("CURRENT_FREE_SHARES")) or _to_float(r.get("FREE_SHARES")),
            "lift_market_cap_wan": _to_float(r.get("LIFT_MARKET_CAP")),
            "total_ratio_pct": total_pct,
            "free_ratio_pct": free_pct,
            "share_type": str(r.get("FREE_SHARES_TYPE") or "").strip(),
            "holder_count": r.get("BATCH_HOLDER_NUM"),
        })
    return out


def fetch_stock_holder_counts(stock_code: str, *, limit: int = 6, timeout: float = 8.0) -> list[dict[str, Any]]:
    """获取近 6 期股东户数变化（筹码集中度指标）。"""
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_HOLDERNUM_DET",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code6}")',
            "pageNumber": 1,
            "pageSize": limit,
            "sortColumns": "END_DATE",
            "sortTypes": "-1",
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    rows = ((res.get("result") or {}).get("data")) or []
    out: list[dict[str, Any]] = []
    for r in rows:
        end_d = str(r.get("END_DATE") or "")[:10]
        if len(end_d) != 10:
            continue
        out.append({
            "end_date": end_d,
            "holder_num": int(r["HOLDER_NUM"]) if r.get("HOLDER_NUM") is not None else None,
            "change_pct": round(float(r["HOLDER_NUM_RATIO"]), 2) if r.get("HOLDER_NUM_RATIO") is not None else None,
            "avg_hold_shares": _to_float(r.get("HOLD_FOCUS") or r.get("AVG_MARKET_CAP")),
        })
    return out


def fetch_stock_margin_history(stock_code: str, *, limit: int = 65, timeout: float = 8.0) -> list[dict[str, Any]]:
    """获取近 60 日个股融资余额序列（杠杆筹码拥挤度）。"""
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_WEB_RZRQ_GGMX",
            "columns": "DATE,SCODE,RZYE,RZYEZB,RZMRE,RZCHE,RZJME",
            "filter": f'(SCODE="{code6}")',
            "pageNumber": 1,
            "pageSize": limit,
            "sortColumns": "DATE",
            "sortTypes": "-1",
        },
        timeout=timeout,
        bypass_proxy=True,
    )
    rows = ((res.get("result") or {}).get("data")) or []
    out: list[dict[str, Any]] = []
    for r in rows:
        d = str(r.get("DATE") or "")[:10]
        rzye = _to_float(r.get("RZYE"))
        if len(d) != 10 or rzye is None:
            continue
        out.append({
            "date": d,
            "rzye_yi": round(rzye / 1e8, 3),
            "rzyezb_pct": _to_float(r.get("RZYEZB")),
            "rzjme_yi": round((_to_float(r.get("RZJME")) or 0.0) / 1e8, 3),
        })
    out.sort(key=lambda x: x["date"])
    return out


def _ttm_eps_from_known(known_by_report_date: dict[str, dict[str, Any]], latest_report_date: str) -> float | None:
    """严格基于截至当日已披露财报计算 TTM EPS（无未来函数）。"""
    cur = known_by_report_date.get(latest_report_date)
    if not cur or cur.get("eps") is None:
        return None
    eps_cur = float(cur["eps"])
    if latest_report_date.endswith("-12-31"):
        return eps_cur
    year = int(latest_report_date[:4])
    mmdd = latest_report_date[4:]
    prev_annual = known_by_report_date.get(f"{year - 1}-12-31")
    prev_same = known_by_report_date.get(f"{year - 1}{mmdd}")
    if prev_annual and prev_same and prev_annual.get("eps") is not None and prev_same.get("eps") is not None:
        return round(eps_cur + float(prev_annual["eps"]) - float(prev_same["eps"]), 4)
    # 兜底：若历史早期缺上年同期，按已披露季度年化估算
    if mmdd == "-09-30":
        return round(eps_cur * 4.0 / 3.0, 4)
    if mmdd == "-06-30":
        return round(eps_cur * 2.0, 4)
    if mmdd == "-03-31":
        return round(eps_cur * 4.0, 4)
    return eps_cur


def _series_stats(values: list[float], current_val: float | None) -> dict[str, Any]:
    if not values or current_val is None:
        return {"count": 0, "percentile": None, "median": None, "p20": None, "p80": None, "min": None, "max": None}
    s = sorted(values)
    n = len(s)
    below = sum(1 for v in s if v <= current_val)
    return {
        "count": n,
        "percentile": round(below / n * 100.0, 1),
        "median": round(float(median(s)), 2),
        "p20": round(s[int(0.2 * (n - 1))], 2),
        "p80": round(s[int(0.8 * (n - 1))], 2),
        "min": round(s[0], 2),
        "max": round(s[-1], 2),
    }


def compute_lookahead_free_valuation_percentiles(
    klines: list[dict[str, Any]],
    financials: list[dict[str, Any]],
    *,
    hs300_returns: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    """无未来函数（Point-in-Time）日频 PE-TTM / PB 分位与 60D/120D 趋势回撤统计。"""
    if not klines:
        return {"available": False, "lookahead_free": True, "reason": "缺少历史日 K 线"}

    # 严格按 notice_date 推进已披露财报集合，确保任何历史交易日绝对不使用未来财报
    fin_by_notice = sorted(
        [f for f in financials if f.get("notice_date") and f.get("report_date")],
        key=lambda x: (x["notice_date"], x["report_date"]),
    )
    ptr = 0
    known: dict[str, dict[str, Any]] = {}
    latest_rep_date = ""
    latest_bps: float | None = None

    daily_pe: list[tuple[str, float]] = []
    daily_pb: list[tuple[str, float]] = []
    closes: list[float] = []

    for bar in klines:
        d = bar["date"]
        close = float(bar["close"])
        closes.append(close)
        while ptr < len(fin_by_notice) and fin_by_notice[ptr]["notice_date"] <= d:
            item = fin_by_notice[ptr]
            rd = item["report_date"]
            known[rd] = item
            if rd >= latest_rep_date:
                latest_rep_date = rd
                if item.get("bps") is not None and float(item["bps"]) > 0:
                    latest_bps = float(item["bps"])
            ptr += 1

        if latest_rep_date:
            ttm_eps = _ttm_eps_from_known(known, latest_rep_date)
            if ttm_eps is not None and ttm_eps > 0:
                pe = close / ttm_eps
                if 0.5 <= pe <= 500.0:
                    daily_pe.append((d, round(pe, 2)))
            if latest_bps is not None and latest_bps > 0:
                pb = close / latest_bps
                if 0.1 <= pb <= 100.0:
                    daily_pb.append((d, round(pb, 2)))

    latest_date = klines[-1]["date"]
    latest_close = closes[-1]
    cur_pe = daily_pe[-1][1] if daily_pe and daily_pe[-1][0] == latest_date else (daily_pe[-1][1] if daily_pe else None)
    cur_pb = daily_pb[-1][1] if daily_pb and daily_pb[-1][0] == latest_date else (daily_pb[-1][1] if daily_pb else None)

    def _window_vals(series: list[tuple[str, float]], days_approx: int) -> list[float]:
        return [v for _, v in series[-days_approx:]]

    pe_1y = _series_stats(_window_vals(daily_pe, 250), cur_pe)
    pe_3y = _series_stats(_window_vals(daily_pe, 750), cur_pe)
    pe_5y = _series_stats(_window_vals(daily_pe, 1250), cur_pe)
    pb_3y = _series_stats(_window_vals(daily_pb, 750), cur_pb)
    pb_5y = _series_stats(_window_vals(daily_pb, 1250), cur_pb)

    def _ret(w: int) -> float | None:
        if len(closes) < 2:
            return None
        base = closes[-w - 1] if len(closes) > w else closes[0]
        return round((closes[-1] / base - 1.0) * 100.0, 2) if base > 0 else None

    ret_20d, ret_60d, ret_120d, ret_250d = _ret(20), _ret(60), _ret(120), _ret(250)
    hs300 = hs300_returns or {}
    rs_60d = round(ret_60d - hs300["60d"], 2) if ret_60d is not None and hs300.get("60d") is not None else None
    rs_120d = round(ret_120d - hs300["120d"], 2) if ret_120d is not None and hs300.get("120d") is not None else None

    # 120D 最大回撤与距高点回撤
    tail_120 = closes[-120:] if len(closes) >= 120 else closes
    peak, mdd = tail_120[0], 0.0
    for c in tail_120:
        if c > peak:
            peak = c
        dd = (c / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
    dd_from_high = round((tail_120[-1] / max(tail_120) - 1.0) * 100.0, 2)

    p_anchor = pe_5y["percentile"] if pe_5y["count"] >= 200 else pe_3y["percentile"]
    if p_anchor is None:
        val_zone = "估值分位样本不足"
    elif p_anchor <= 25:
        val_zone = "历史低估区间（<=25% 分位）"
    elif p_anchor <= 50:
        val_zone = "中低合理区间（25%–50% 分位）"
    elif p_anchor <= 75:
        val_zone = "中高偏贵区间（50%–75% 分位）"
    else:
        val_zone = "历史高位警戒（>75% 分位，须严控 PE 压缩风险）"

    return {
        "available": True,
        "lookahead_free": True,
        "as_of_date": latest_date,
        "latest_close": latest_close,
        "latest_financial_report": latest_rep_date,
        "latest_financial_notice_date": (known.get(latest_rep_date) or {}).get("notice_date", ""),
        "kline_days": len(klines),
        "current_pe_ttm": cur_pe,
        "current_pb": cur_pb,
        "pe_ttm_1y": pe_1y,
        "pe_ttm_3y": pe_3y,
        "pe_ttm_5y": pe_5y,
        "pb_3y": pb_3y,
        "pb_5y": pb_5y,
        "valuation_zone": val_zone,
        "price_horizon": {
            "return_20d": ret_20d,
            "return_60d": ret_60d,
            "return_120d": ret_120d,
            "return_250d": ret_250d,
            "rs_60d_vs_hs300": rs_60d,
            "rs_120d_vs_hs300": rs_120d,
            "max_drawdown_120d_pct": round(mdd, 2),
            "drawdown_from_120d_high_pct": dd_from_high,
        },
    }


def compute_eps_revision(
    reports: list[dict[str, Any]],
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """按发布日期切分近 90 天 vs 前 91–210 天，计算卖方一致预期 EPS 上修/下修幅度。"""
    ref_d = date.fromisoformat(as_of_date[:10]) if as_of_date else datetime.now(SHANGHAI_TZ).date()
    cut_90 = (ref_d - timedelta(days=90)).isoformat()
    cut_210 = (ref_d - timedelta(days=210)).isoformat()

    recent_by_org: dict[str, dict[str, Any]] = {}
    prior_by_org: dict[str, dict[str, Any]] = {}
    for r in sorted(reports, key=lambda x: x.get("publish_date") or "", reverse=True):
        pub = str(r.get("publish_date") or "")[:10]
        org = str(r.get("org") or r.get("title") or "").strip()
        if not pub or not org:
            continue
        if pub >= cut_90:
            recent_by_org.setdefault(org, r)
        elif pub >= cut_210:
            prior_by_org.setdefault(org, r)

    def _agg(bucket: dict[str, dict[str, Any]], key: str) -> tuple[float | None, int]:
        vals = [float(v[key]) for v in bucket.values() if v.get(key) is not None and float(v[key]) > 0]
        return (round(float(median(vals)), 3), len(vals)) if vals else (None, 0)

    rec_this, n_rec_this = _agg(recent_by_org, "eps_this_year")
    pri_this, n_pri_this = _agg(prior_by_org, "eps_this_year")
    rec_next, n_rec_next = _agg(recent_by_org, "eps_next_year")
    pri_next, n_pri_next = _agg(prior_by_org, "eps_next_year")

    def _chg_pct(new_v: float | None, old_v: float | None) -> float | None:
        if new_v is None or old_v is None or old_v <= 0:
            return None
        return round((new_v / old_v - 1.0) * 100.0, 2)

    rev_this = _chg_pct(rec_this, pri_this)
    rev_next = _chg_pct(rec_next, pri_next)
    anchor_rev = rev_next if rev_next is not None else rev_this

    if anchor_rev is None:
        label = "卖方覆盖样本不足（无法判断预期修正方向）"
    elif anchor_rev >= 5.0:
        label = f"盈利预期显著上修（{anchor_rev:+.2f}%）"
    elif anchor_rev >= 1.5:
        label = f"盈利预期温和上修（{anchor_rev:+.2f}%）"
    elif anchor_rev <= -5.0:
        label = f"盈利预期明显下修（{anchor_rev:+.2f}%，警惕业绩证伪）"
    elif anchor_rev <= -1.5:
        label = f"盈利预期小幅下修（{anchor_rev:+.2f}%）"
    else:
        label = f"盈利预期基本稳定（{anchor_rev:+.2f}%）"

    return {
        "available": (n_rec_this > 0 or n_rec_next > 0),
        "as_of_date": ref_d.isoformat(),
        "recent_90d_orgs": len(recent_by_org),
        "prior_91_210d_orgs": len(prior_by_org),
        "this_year_eps_recent_90d": rec_this,
        "this_year_eps_prior": pri_this,
        "this_year_revision_pct": rev_this,
        "next_year_eps_recent_90d": rec_next,
        "next_year_eps_prior": pri_next,
        "next_year_revision_pct": rev_next,
        "revision_label": label,
        "recent_samples": [
            {
                "date": r["publish_date"],
                "org": r["org"],
                "eps_this_year": r["eps_this_year"],
                "eps_next_year": r["eps_next_year"],
                "rating": r["rating"],
            }
            for r in list(recent_by_org.values())[:6]
        ],
    }


def compute_chip_and_supply_check(
    unlocks: list[dict[str, Any]],
    holders: list[dict[str, Any]],
    margin_rows: list[dict[str, Any]],
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """60–120 日持股筹码与供给排雷：未来 120 天解禁 + 近 4 期股东户数 + 近 60 天融资余额趋势。"""
    ref_d = date.fromisoformat(as_of_date[:10]) if as_of_date else datetime.now(SHANGHAI_TZ).date()
    ref_str = ref_d.isoformat()
    horizon_120 = (ref_d + timedelta(days=180)).isoformat()  # 约覆盖 120 个交易日（~180 自然日）

    alerts: list[str] = []

    # 1. 未来 120 交易日解禁排雷
    upcoming_unlocks = [
        u for u in unlocks if ref_str <= str(u.get("free_date") or "")[:10] <= horizon_120
    ]
    upcoming_unlocks.sort(key=lambda x: x["free_date"])
    total_unlock_ratio = round(sum(float(u.get("total_ratio_pct") or 0.0) for u in upcoming_unlocks), 2)
    total_unlock_free_ratio = round(sum(float(u.get("free_ratio_pct") or 0.0) for u in upcoming_unlocks), 2)
    total_unlock_cap_yi = round(sum(float(u.get("lift_market_cap_wan") or 0.0) for u in upcoming_unlocks) / 1e4, 2)
    if upcoming_unlocks:
        free_note = f" / 占流通盘 {total_unlock_free_ratio:.2f}%" if total_unlock_free_ratio > 0 else ""
        if total_unlock_ratio >= 5.0 or total_unlock_free_ratio >= 10.0 or total_unlock_cap_yi >= 10.0:
            alerts.append(
                f"【高供给风险】未来 120 交易日内存在 {len(upcoming_unlocks)} 笔限售股解禁（占总股本 {total_unlock_ratio:.2f}%{free_note} / 约 ¥{total_unlock_cap_yi:.2f} 亿），建仓须避开解禁冲击窗口"
            )
        else:
            alerts.append(
                f"未来 120 交易日内有 {len(upcoming_unlocks)} 笔小额限售解禁（占总股本 {total_unlock_ratio:.2f}%{free_note} / 约 ¥{total_unlock_cap_yi:.2f} 亿）"
            )

    # 2. 近 4 期股东户数变化（筹码集中度）
    h_sorted = sorted(holders, key=lambda x: x.get("end_date") or "", reverse=True)
    latest_holder = h_sorted[0] if h_sorted else None
    holder_3p_chg: float | None = None
    if len(h_sorted) >= 4 and h_sorted[0].get("holder_num") and h_sorted[3].get("holder_num"):
        holder_3p_chg = round((h_sorted[0]["holder_num"] / h_sorted[3]["holder_num"] - 1.0) * 100.0, 2)
    elif len(h_sorted) >= 2 and h_sorted[0].get("holder_num") and h_sorted[-1].get("holder_num"):
        holder_3p_chg = round((h_sorted[0]["holder_num"] / h_sorted[-1]["holder_num"] - 1.0) * 100.0, 2)

    holder_trend = "数据缺失"
    if latest_holder and latest_holder.get("change_pct") is not None:
        c1 = float(latest_holder["change_pct"])
        if c1 <= -5.0 or (holder_3p_chg is not None and holder_3p_chg <= -10.0 and c1 <= 0):
            holder_trend = f"筹码趋于集中（最新一期 {c1:+.2f}%）"
        elif c1 >= 10.0:
            holder_trend = f"筹码明显分散（最新一期 {c1:+.2f}%，散户接盘警惕）"
            alerts.append(f"股东户数大幅上升（最新一期 {c1:+.2f}%），存在高位派发风险")
        elif holder_3p_chg is not None and holder_3p_chg >= 20.0:
            holder_trend = f"中周期筹码偏分散（近3期累计 {holder_3p_chg:+.1f}%，最新一期 {c1:+.2f}%）"
            alerts.append(f"近 3 期股东户数累计上升 {holder_3p_chg:+.1f}%，须关注高位浮筹消化")
        else:
            holder_trend = f"筹码结构平稳（最新一期 {c1:+.2f}%）"

    # 3. 近 60 日融资余额趋势（杠杆筹码）
    m_sorted = sorted(margin_rows, key=lambda x: x.get("date") or "")
    margin_summary: dict[str, Any] = {"available": False}
    if len(m_sorted) >= 2:
        latest_m = m_sorted[-1]
        base_20 = m_sorted[-21] if len(m_sorted) > 20 else m_sorted[0]
        base_60 = m_sorted[-60] if len(m_sorted) >= 60 else m_sorted[0]
        chg_20d = round((latest_m["rzye_yi"] / base_20["rzye_yi"] - 1.0) * 100.0, 2) if base_20["rzye_yi"] > 0 else None
        chg_60d = round((latest_m["rzye_yi"] / base_60["rzye_yi"] - 1.0) * 100.0, 2) if base_60["rzye_yi"] > 0 else None
        vals = [x["rzye_yi"] for x in m_sorted]
        pct_60d = round(sum(1 for v in vals if v <= latest_m["rzye_yi"]) / len(vals) * 100.0, 1)
        margin_summary = {
            "available": True,
            "as_of": latest_m["date"],
            "rzye_yi": latest_m["rzye_yi"],
            "rzyezb_pct": latest_m.get("rzyezb_pct"),
            "change_20d_pct": chg_20d,
            "change_60d_pct": chg_60d,
            "percentile_60d": pct_60d,
        }
        if pct_60d >= 90.0 and (chg_60d or 0.0) >= 25.0:
            alerts.append(f"融资余额处于近 60 日 {pct_60d:.0f}% 高位（60 日增幅 {chg_60d:+.1f}%），短中期杠杆筹码偏拥挤")

    risk_level = (
        "高供给/筹码风险预警"
        if any("【高供给风险】" in a for a in alerts) or len(alerts) >= 2
        else ("需关注筹码变量" if alerts else "筹码与供给结构健康")
    )

    return {
        "as_of_date": ref_str,
        "risk_level": risk_level,
        "risk_alerts": alerts,
        "upcoming_unlocks_120d": upcoming_unlocks,
        "upcoming_unlock_total_ratio_pct": total_unlock_ratio,
        "upcoming_unlock_free_ratio_pct": total_unlock_free_ratio,
        "upcoming_unlock_market_cap_yi": total_unlock_cap_yi,
        "holder_counts": h_sorted[:4],
        "holder_3p_change_pct": holder_3p_chg,
        "holder_trend": holder_trend,
        "margin_60d": margin_summary,
    }


def fetch_stock_quant_anchors(
    stock_code: str,
    *,
    project_root: Path | None = None,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """并发拉取个股第二阶段全部硬量化锚：3–5 年无未来函数估值分位 + 90 日一致预期修正 + 120 日筹码排雷。"""
    code6, market = _clean_code6(stock_code)
    norm_code = f"{code6}.{market.upper()}" if len(code6) == 6 else str(stock_code)
    if len(code6) != 6 or os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
        return {"available": False, "stock_code": norm_code, "reason": "mock 模式或非 A 股 6 位代码"}

    # 从本地 etf_flow.db 获取沪深 300 同期 60D/120D 基准收益用于算个股 RS
    hs300_ret: dict[str, float | None] = {}
    try:
        from advisor.analysis.horizon_industry_flow import compute_etf_multi_horizon_flows

        etf_sum = compute_etf_multi_horizon_flows(project_root=project_root)
        hs300_ret = etf_sum.get("benchmark_hs300") or {}
    except Exception:
        hs300_ret = {}

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        f_kline = pool.submit(fetch_stock_daily_klines, norm_code, years=5)
        f_fin = pool.submit(fetch_stock_quarterly_financials, norm_code, limit=28)
        f_rep = pool.submit(fetch_stock_sellside_reports, norm_code, days_back=220)
        f_unlock = pool.submit(fetch_stock_unlock_schedule, norm_code)
        f_holder = pool.submit(fetch_stock_holder_counts, norm_code, limit=6)
        f_margin = pool.submit(fetch_stock_margin_history, norm_code, limit=65)

        def _safe(fut, label: str):
            try:
                return fut.result()
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                return []

        klines = _safe(f_kline, "日K线")
        financials = _safe(f_fin, "季度财务")
        reports = _safe(f_rep, "卖方盈利预测")
        unlocks = _safe(f_unlock, "限售解禁")
        holders = _safe(f_holder, "股东户数")
        margins = _safe(f_margin, "融资余额")

    ref_date = as_of_date or (klines[-1]["date"] if klines else datetime.now(SHANGHAI_TZ).date().isoformat())
    valuation = compute_lookahead_free_valuation_percentiles(klines, financials, hs300_returns=hs300_ret)
    eps_rev = compute_eps_revision(reports, as_of_date=ref_date)
    chip = compute_chip_and_supply_check(unlocks, holders, margins, as_of_date=ref_date)

    return {
        "available": bool(valuation.get("available") or eps_rev.get("available") or chip.get("holder_counts")),
        "stock_code": norm_code,
        "as_of_date": ref_date,
        "valuation_percentiles": valuation,
        "eps_revision_90d": eps_rev,
        "chip_and_supply_120d": chip,
        "recent_financials_4q": financials[-4:] if financials else [],
        "errors": errors,
    }
