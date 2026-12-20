from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from typing import Any

from advisor.analysis.stock_quant_anchors import (
    _clean_code6,
    fetch_stock_daily_klines,
    fetch_stock_quarterly_financials,
)
from advisor.connectors.free_market_data import _http_get_json, _to_float


def _fetch_balance_rows(stock_code: str, *, limit: int = 8, timeout: float = 7.0) -> list[dict[str, Any]]:
    code6, _ = _clean_code6(stock_code)
    if len(code6) != 6:
        return []
    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_DMSK_FN_BALANCE",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,INDUSTRY_CODE,INDUSTRY_NAME,REPORT_DATE,TOTAL_ASSETS,FIXED_ASSET,INVENTORY,INVENTORY_RATIO,DEBT_ASSET_RATIO",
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
        rd = str(r.get("REPORT_DATE") or "")[:10]
        if len(rd) != 10:
            continue
        out.append({
            "code": str(r.get("SECURITY_CODE") or code6),
            "name": str(r.get("SECURITY_NAME_ABBR") or ""),
            "industry_code": str(r.get("INDUSTRY_CODE") or ""),
            "industry_name": str(r.get("INDUSTRY_NAME") or ""),
            "report_date": rd,
            "total_assets_yi": round((_to_float(r.get("TOTAL_ASSETS")) or 0.0) / 1e8, 2),
            "fixed_asset_yi": round((_to_float(r.get("FIXED_ASSET")) or 0.0) / 1e8, 2),
            "inventory_yi": round((_to_float(r.get("INVENTORY")) or 0.0) / 1e8, 2),
            "inventory_yoy_pct": _to_float(r.get("INVENTORY_RATIO")),
            "debt_asset_ratio_pct": _to_float(r.get("DEBT_ASSET_RATIO")),
        })
    out.sort(key=lambda x: x["report_date"])
    return out


def compute_industry_quarterly_prosperity(
    sample_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """聚合产业链核心样本公司的近 4 期季度财报，计算中观景气曲线与库存周期定位。"""
    by_period: dict[str, list[dict[str, Any]]] = {}
    for rec in sample_records:
        for row in rec.get("financials") or []:
            rd = str(row.get("report_date") or "")[:10]
            if len(rd) == 10:
                by_period.setdefault(rd, []).append(row)
        bal_by_rd = {str(b.get("report_date") or "")[:10]: b for b in (rec.get("balance") or [])}
        for rd, b in bal_by_rd.items():
            for row in by_period.get(rd, []):
                if row.get("_owner") == rec.get("code"):
                    row["inventory_yoy_pct"] = b.get("inventory_yoy_pct")
                    row["debt_asset_ratio_pct"] = b.get("debt_asset_ratio_pct")

    # 取样本覆盖数 >= max(1, len//2) 的最近 4 个报告期
    min_cov = max(1, min(3, len(sample_records) // 2 or 1))
    valid_periods = sorted(rd for rd, rows in by_period.items() if len(rows) >= min_cov)[-4:]

    def _med(rows: list[dict[str, Any]], key: str) -> float | None:
        vals = [float(r[key]) for r in rows if r.get(key) is not None]
        return round(float(median(vals)), 2) if vals else None

    quarters: list[dict[str, Any]] = []
    for rd in valid_periods:
        rows = by_period[rd]
        quarters.append({
            "report_date": rd,
            "sample_count": len(rows),
            "revenue_yoy_median_pct": _med(rows, "revenue_yoy_pct"),
            "profit_yoy_median_pct": _med(rows, "profit_yoy_pct"),
            "gross_margin_median_pct": _med(rows, "gross_margin_pct"),
            "roe_median_pct": _med(rows, "roe_pct"),
            "ocf_to_profit_median": _med(rows, "ocf_to_profit"),
            "inventory_yoy_median_pct": _med(rows, "inventory_yoy_pct"),
            "debt_ratio_median_pct": _med(rows, "debt_asset_ratio_pct"),
        })

    if not quarters:
        return {"available": False, "quarters": [], "cycle_stage": "样本财务不足"}

    latest = quarters[-1]
    prev = quarters[-2] if len(quarters) >= 2 else None
    rev_now = latest.get("revenue_yoy_median_pct")
    rev_prev = prev.get("revenue_yoy_median_pct") if prev else None
    gm_now = latest.get("gross_margin_median_pct")
    gm_prev = prev.get("gross_margin_median_pct") if prev else None
    inv_now = latest.get("inventory_yoy_median_pct")

    rev_accel = round(rev_now - rev_prev, 2) if (rev_now is not None and rev_prev is not None) else None
    gm_delta = round(gm_now - gm_prev, 2) if (gm_now is not None and gm_prev is not None) else None

    if rev_now is not None and rev_now >= 10.0 and (inv_now is None or inv_now >= 5.0) and (gm_delta is None or gm_delta >= -0.5):
        cycle_stage = "主动补库 / 景气扩张右侧"
    elif rev_now is not None and rev_now >= 0.0 and (rev_accel is not None and rev_accel > 2.0) and (inv_now is not None and inv_now < 5.0):
        cycle_stage = "被动去库 / 景气筑底拐点"
    elif rev_now is not None and rev_now < 0.0 and (inv_now is not None and inv_now > 10.0):
        cycle_stage = "被动补库 / 产能与库存承压"
    elif rev_now is not None and rev_now < 0.0:
        cycle_stage = "主动去库 / 景气下行探底"
    else:
        cycle_stage = "温和修复 / 景气分化"

    return {
        "available": True,
        "sample_companies": [
            {"code": rec.get("code"), "name": rec.get("name")}
            for rec in sample_records
            if rec.get("financials")
        ],
        "latest_report_date": latest["report_date"],
        "quarters": quarters,
        "inflection": {
            "revenue_yoy_latest_pct": rev_now,
            "revenue_yoy_accel_pp": rev_accel,
            "gross_margin_latest_pct": gm_now,
            "gross_margin_delta_pp": gm_delta,
            "inventory_yoy_latest_pct": inv_now,
        },
        "cycle_stage": cycle_stage,
    }


def fetch_industry_quarterly_prosperity(
    constituents: list[dict[str, Any]],
    *,
    max_samples: int = 8,
) -> dict[str, Any]:
    """并发拉取产业链头部成分股（默认前 8 家）近 6 期季报与资产负债表，聚合成行业季度景气仪表盘。"""
    if os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
        return {"available": False, "reason": "mock 模式跳过远程景气聚合", "quarters": []}

    picked: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in constituents or []:
        code6, _ = _clean_code6(str(item.get("code") or item.get("stock_code") or ""))
        if len(code6) != 6 or code6 in seen:
            continue
        seen.add(code6)
        picked.append((code6, str(item.get("name") or item.get("stock_name") or code6)))
        if len(picked) >= max_samples:
            break
    if not picked:
        return {"available": False, "reason": "无有效产业链成分股代码", "quarters": []}

    def _one(code6: str, name: str) -> dict[str, Any]:
        fins = fetch_stock_quarterly_financials(code6, limit=6, timeout=6.0)
        for f in fins:
            f["_owner"] = code6
        bals = _fetch_balance_rows(code6, limit=6, timeout=6.0)
        return {"code": code6, "name": name, "financials": fins, "balance": bals}

    records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(6, len(picked))) as pool:
        futs = [pool.submit(_one, c, n) for c, n in picked]
        for fut in futs:
            try:
                records.append(fut.result())
            except Exception:
                continue
    return compute_industry_quarterly_prosperity(records)


def _discover_same_industry_peers(stock_code: str, *, limit: int = 5) -> tuple[str, list[dict[str, Any]]]:
    """根据东财资产负债表细分行业码自动发现同赛道总资产排名前 N 的可比上市公司。"""
    own_bal = _fetch_balance_rows(stock_code, limit=1, timeout=6.0)
    if not own_bal or not own_bal[0].get("industry_code"):
        return "", []
    ind_code = own_bal[0]["industry_code"]
    ind_name = own_bal[0]["industry_name"]
    rep_date = own_bal[0]["report_date"]

    res = _http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_DMSK_FN_BALANCE",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,INDUSTRY_NAME,TOTAL_ASSETS,REPORT_DATE",
            "filter": f'(INDUSTRY_CODE="{ind_code}")(REPORT_DATE=\'{rep_date}\')',
            "pageNumber": 1,
            "pageSize": limit + 4,
            "sortColumns": "TOTAL_ASSETS",
            "sortTypes": "-1",
        },
        timeout=7.0,
        bypass_proxy=True,
    )
    rows = ((res.get("result") or {}).get("data")) or []
    code6, _ = _clean_code6(stock_code)
    peers: list[dict[str, Any]] = [{"code": code6, "name": own_bal[0]["name"], "is_target": True}]
    seen = {code6}
    for r in rows:
        c = str(r.get("SECURITY_CODE") or "")
        if len(c) != 6 or c in seen:
            continue
        seen.add(c)
        peers.append({"code": c, "name": str(r.get("SECURITY_NAME_ABBR") or c), "is_target": False})
        if len(peers) >= limit + 1:
            break
    return ind_name, peers


def summarize_peer_comp_rows(
    target_code: str,
    industry_name: str,
    raw_peers: list[dict[str, Any]],
) -> dict[str, Any]:
    """基于统一口径可比公司硬指标，计算标的在同赛道中的增速/盈利/估值相对位次。"""
    if not raw_peers:
        return {"available": False, "industry_name": industry_name, "peers": []}

    target6, _ = _clean_code6(target_code)
    valid_pes = [float(p["pe_ttm"]) for p in raw_peers if p.get("pe_ttm") is not None and 0 < float(p["pe_ttm"]) < 300]
    valid_gms = [float(p["gross_margin_pct"]) for p in raw_peers if p.get("gross_margin_pct") is not None]
    valid_roes = [float(p["roe_pct"]) for p in raw_peers if p.get("roe_pct") is not None]

    med_pe = round(float(median(valid_pes)), 2) if valid_pes else None
    med_gm = round(float(median(valid_gms)), 2) if valid_gms else None
    med_roe = round(float(median(valid_roes)), 2) if valid_roes else None

    target_row = next((p for p in raw_peers if _clean_code6(str(p.get("code") or ""))[0] == target6), None)
    pe_premium_pct: float | None = None
    if target_row and target_row.get("pe_ttm") and med_pe and med_pe > 0:
        pe_premium_pct = round((float(target_row["pe_ttm"]) / med_pe - 1.0) * 100.0, 1)

    return {
        "available": True,
        "industry_name": industry_name,
        "peer_count": len(raw_peers),
        "peer_median": {
            "pe_ttm": med_pe,
            "gross_margin_pct": med_gm,
            "roe_pct": med_roe,
        },
        "target_relative": {
            "pe_vs_peer_median_pct": pe_premium_pct,
            "gross_margin_vs_median_pp": (
                round(float(target_row["gross_margin_pct"]) - med_gm, 2)
                if target_row and target_row.get("gross_margin_pct") is not None and med_gm is not None
                else None
            ),
            "roe_vs_median_pp": (
                round(float(target_row["roe_pct"]) - med_roe, 2)
                if target_row and target_row.get("roe_pct") is not None and med_roe is not None
                else None
            ),
        },
        "peers": raw_peers,
    }


def fetch_peer_comp_matrix(
    stock_code: str,
    *,
    max_peers: int = 5,
) -> dict[str, Any]:
    """自动识别同细分赛道头部可比公司，并发拉取统一口径财务 + 60D/120D 走势 + PE-TTM 形成横向对比矩阵。"""
    if os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
        return {"available": False, "industry_name": "", "peers": [], "reason": "mock 模式"}

    ind_name, candidates = _discover_same_industry_peers(stock_code, limit=max_peers)
    if not candidates:
        return {"available": False, "industry_name": ind_name, "peers": []}

    def _one_peer(cand: dict[str, Any]) -> dict[str, Any]:
        c = cand["code"]
        fins = fetch_stock_quarterly_financials(c, limit=5, timeout=6.0)
        klines = fetch_stock_daily_klines(c, years=1, timeout=6.0)
        latest_f = fins[-1] if fins else {}
        closes = [float(k["close"]) for k in klines if k.get("close")]
        close_now = closes[-1] if closes else None

        def _ret(w: int) -> float | None:
            if len(closes) < 2:
                return None
            base = closes[-w - 1] if len(closes) > w else closes[0]
            return round((closes[-1] / base - 1.0) * 100.0, 2) if base > 0 else None

        # 计算 TTM EPS -> PE-TTM
        known = {f["report_date"]: f for f in fins}
        from advisor.analysis.stock_quant_anchors import _ttm_eps_from_known

        ttm_eps = _ttm_eps_from_known(known, latest_f["report_date"]) if latest_f.get("report_date") else None
        pe_ttm = round(close_now / ttm_eps, 2) if (close_now and ttm_eps and ttm_eps > 0) else None
        return {
            "code": c,
            "name": cand["name"],
            "is_target": bool(cand.get("is_target")),
            "report_date": latest_f.get("report_date") or "",
            "close": close_now,
            "pe_ttm": pe_ttm,
            "return_60d": _ret(60),
            "return_120d": _ret(120),
            "revenue_yoy_pct": latest_f.get("revenue_yoy_pct"),
            "profit_yoy_pct": latest_f.get("profit_yoy_pct"),
            "gross_margin_pct": latest_f.get("gross_margin_pct"),
            "roe_pct": latest_f.get("roe_pct"),
            "ocf_to_profit": latest_f.get("ocf_to_profit"),
        }

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
        futs = [pool.submit(_one_peer, cand) for cand in candidates]
        for fut in futs:
            try:
                rows.append(fut.result())
            except Exception:
                continue
    # 标的公司排第一位，其余按 PE-TTM/营收增速稳定排序
    rows.sort(key=lambda r: (0 if r.get("is_target") else 1, -(r.get("revenue_yoy_pct") or -999.0)))
    return summarize_peer_comp_rows(stock_code, ind_name, rows)
