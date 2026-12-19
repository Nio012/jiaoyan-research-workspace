"""Unified Decision Overview aggregator & one-click cross-dimensional synthesis engine."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.connectors.fuyao_data_layer import fetch_macro_thermometer
from advisor.connectors.research_mcp import discover
from advisor.llm import LLMClient
from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.db import ResearchDatabase

SHANGHAI = ZoneInfo("Asia/Shanghai")

SECTOR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("半导体/芯片", ("588200", "512480", "512760")),
    ("科技/AI通信", ("515000", "515880", "515980", "562500")),
    ("医药医疗", ("512170", "512010", "512290")),
    ("新能源/光伏", ("515790", "516160", "515030")),
    ("金融/券商", ("512880", "512000", "512800")),
    ("消费白酒", ("512690", "515170", "510150")),
    ("红利/央企", ("510880", "512890", "515950")),
)

_ETF_CACHE_LOCK = threading.Lock()
_ETF_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_ETF_TTL_SECONDS = 180.0


def _http_json(url: str, *, payload: dict[str, Any] | None = None, timeout: float = 2.5) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if payload is not None:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
    else:
        req = urllib.request.Request(url, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_etf_snapshot(etf_url: str, *, force: bool = False) -> dict[str, Any]:
    now_mono = time.monotonic()
    with _ETF_CACHE_LOCK:
        if not force and _ETF_CACHE["data"] is not None and (now_mono - _ETF_CACHE["ts"]) < _ETF_TTL_SECONDS:
            return _ETF_CACHE["data"]

    base = etf_url.rstrip("/")
    result: dict[str, Any] = {
        "online": False,
        "url": base,
        "latest_signal": None,
        "thresholds": {},
        "sector_flows": [],
        "error": "",
    }
    try:
        sig = _http_json(f"{base}/api/signals", timeout=3.0)
        result["online"] = True
        result["latest_signal"] = sig.get("latest")
        result["thresholds"] = sig.get("thresholds") or {}
    except Exception as exc:
        result["error"] = str(exc)
        return result

    # Pull recent 20-day net flow & return for 7 representative sector ETF groups
    sectors: list[dict[str, Any]] = []
    for label, codes in SECTOR_GROUPS:
        try:
            ana = _http_json(
                f"{base}/api/analyze",
                payload={"codes": list(codes), "benchmark": "sh000300", "flow_window": 20, "fwd_window": 20},
                timeout=3.5,
            )
            kpis = ana.get("kpis") or {}
            charts = ana.get("charts") or {}
            roll = charts.get("rolling_n_flow") or []
            flow_20d = roll[-1] if roll else None
            sectors.append({
                "sector": label,
                "codes": list(codes),
                "end_aum_yi": kpis.get("end_aum"),
                "flow_20d_yi": round(float(flow_20d), 2) if isinstance(flow_20d, (int, float)) else None,
                "latest_day_flow_yi": kpis.get("latest_day_flow"),
                "twr_pct": kpis.get("twr_pct"),
                "behavior_gap_pp": kpis.get("behavior_gap_pp"),
                "end_date": kpis.get("end_date"),
            })
        except Exception:
            continue

    sectors.sort(key=lambda item: float(item.get("flow_20d_yi") or -1e9), reverse=True)
    result["sector_flows"] = sectors
    with _ETF_CACHE_LOCK:
        _ETF_CACHE["ts"] = now_mono
        _ETF_CACHE["data"] = result
    return result


def compute_portfolio_health(watchlist: list[dict[str, Any]], stock_reports: list[dict[str, Any]]) -> dict[str, Any]:
    latest_by_code: dict[str, dict[str, Any]] = {}
    for rep in stock_reports:
        code = str(rep.get("stock_code") or "").upper()
        if code and code not in latest_by_code:
            latest_by_code[code] = rep

    role_weights: dict[str, float] = {}
    factor_weights: dict[str, float] = {}
    total_weight = 0.0
    enriched: list[dict[str, Any]] = []

    for item in watchlist:
        code = str(item.get("stock_code") or "").upper()
        weight = float(item.get("target_weight_pct") or 0.0)
        role = str(item.get("portfolio_role") or "观察池")
        factor = str(item.get("factor_tag") or "未分类")
        total_weight += weight
        role_weights[role] = round(role_weights.get(role, 0.0) + weight, 1)
        if weight > 0:
            factor_weights[factor] = round(factor_weights.get(factor, 0.0) + weight, 1)
        rep = latest_by_code.get(code)
        enriched.append({
            **item,
            "latest_report_id": rep.get("id") if rep else None,
            "latest_report_date": (rep.get("report_date") or "") if rep else "",
            "latest_report_chars": rep.get("report_chars") if rep else 0,
        })

    warnings: list[str] = []
    for factor, w in factor_weights.items():
        if total_weight > 0 and (w / total_weight) >= 0.45 and w >= 25:
            warnings.append(f"单一因子「{factor}」目标权重 {w:.0f}%（占组合 {w / total_weight * 100:.0f}%），存在集中暴露风险")
    sat_w = role_weights.get("高赔率期权卫星仓", 0.0)
    if total_weight > 0 and (sat_w / total_weight) > 0.25:
        warnings.append(f"「高赔率期权卫星仓」占比达 {sat_w / total_weight * 100:.0f}%，建议严控单只亏损上限")
    if total_weight > 100.0:
        warnings.append(f"目标仓位合计 {total_weight:.1f}% 超过 100%，请校准风险预算")

    return {
        "items": enriched,
        "total_weight_pct": round(total_weight, 1),
        "role_breakdown": role_weights,
        "factor_breakdown": factor_weights,
        "risk_warnings": warnings,
    }


def _headline_stance(macro: dict[str, Any], etf_sig: dict[str, Any] | None) -> dict[str, str]:
    sig = (etf_sig or {}).get("signal") or ""
    temp = macro.get("temperature")
    if sig == "BUY_HIGH_PROB":
        budget = "65%–85%（分 2–3 批左侧加仓）"
        stance = "国家队高胜率左侧护盘区"
        tone = "positive"
    elif sig == "SELL_TOP_WARN":
        budget = "30%–50%（逢高兑现、防范见顶）"
        stance = "高位派发预警区"
        tone = "danger"
    elif sig == "WATCH_BUY":
        budget = "55%–70%（低位蓄势、逢回调配置）"
        stance = "低位蓄势观察区"
        tone = "positive"
    elif sig == "WATCH_SELL":
        budget = "45%–60%（警惕高位筹码松动）"
        stance = "高位减持警示区"
        tone = "warning"
    else:
        if temp is not None and temp >= 70:
            budget = "55%–70%（结构进攻、不追极端拥挤）"
            stance = "中性偏暖 · 结构博弈"
            tone = "info"
        elif temp is not None and temp < 40:
            budget = "40%–55%（红利防御为主、保留现金）"
            stance = "弱势防御 · 控仓待信号"
            tone = "warning"
        else:
            budget = "50%–65%（均衡配置、精选景气）"
            stance = "中性震荡 · 均衡应对"
            tone = "info"

    spread = (macro.get("style_spreads") or {}).get("growth_vs_dividend_pp")
    if spread is not None and spread <= -1.0:
        style = "短线红利防御占优，成长宜逢回踩低吸"
    elif spread is not None and spread >= 1.0:
        style = "成长进攻占优，聚焦高景气与硬科技主线"
    else:
        style = macro.get("style_hint") or "红利底仓 + 景气进攻均衡"

    return {
        "stance": stance,
        "position_budget": budget,
        "style_tilt": style,
        "tone": tone,
    }


def build_decision_overview(
    db: ResearchDatabase,
    project_root: Path,
    *,
    etf_url: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    resolved_etf_url = (etf_url or os.environ.get("ETF_DASHBOARD_URL") or "http://127.0.0.1:8766").rstrip("/")
    macro = fetch_macro_thermometer(force=force_refresh)
    etf = fetch_etf_snapshot(resolved_etf_url, force=force_refresh)

    stock_reports = db.list_stock_deep_dive_reports()
    industry_reports = db.list_industry_chain_reports()
    daily_reports = db.list_reports()[:5]
    ideas = db.list_ideas("active")[:10]
    catalysts = db.list_catalysts(include_done=True)
    watchlist = db.list_watchlist()
    portfolio = compute_portfolio_health(watchlist, stock_reports)
    syntheses = db.list_overview_syntheses(limit=8)
    mcp_configs = discover()

    # Cross-map industry reports against ETF 20d sector flows
    sector_matrix: list[dict[str, Any]] = []
    for row in etf.get("sector_flows") or []:
        sec = row["sector"]
        matched_report = next(
            (r for r in industry_reports if any(tok in str(r.get("chain_name") or "") for tok in sec.split("/"))),
            None,
        )
        f20 = row.get("flow_20d_yi")
        twr = row.get("twr_pct")
        if isinstance(f20, (int, float)) and f20 > 5:
            flow_signal = "资金净流入"
        elif isinstance(f20, (int, float)) and f20 < -5:
            flow_signal = "资金净流出"
        else:
            flow_signal = "资金平衡"
        sector_matrix.append({
            **row,
            "flow_signal": flow_signal,
            "matched_industry_report_id": matched_report.get("id") if matched_report else None,
            "matched_industry_report_title": matched_report.get("report_title") if matched_report else "",
            "twr_pct": twr,
        })

    stance = _headline_stance(macro, etf.get("latest_signal"))
    return {
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "headline": stance,
        "macro": macro,
        "etf": etf,
        "sector_matrix": sector_matrix,
        "portfolio": portfolio,
        "catalysts": catalysts,
        "latest_reports": {
            "daily": daily_reports,
            "stocks": stock_reports[:8],
            "industry": industry_reports[:6],
        },
        "active_ideas": ideas,
        "syntheses": syntheses,
        "latest_synthesis": syntheses[0] if syntheses else None,
        "data_layer": {
            "fuyao_configured": sorted(k for k in mcp_configs if k.startswith("fuyao-")),
            "etf_online": etf["online"],
        },
    }


def synthesize_decision_overview(
    *,
    db: ResearchDatabase,
    secrets,
    client: LLMClient,
    project_root: Path,
    profile_id: str,
    user_focus: str = "",
    etf_url: str | None = None,
) -> dict[str, Any]:
    profile = db.get_profile(profile_id)
    if not profile or not profile.get("enabled"):
        raise ValueError("所选综合研判模型不存在或未启用")
    api_key = None if is_keyless_profile(profile) else secrets.get(profile_id)
    if not api_key and not is_keyless_profile(profile) and not getattr(client, "supports_mock_fallback", False):
        raise ValueError("该模型尚未保存 API Key")

    overview = build_decision_overview(db, project_root, etf_url=etf_url, force_refresh=False)

    # Pull brief excerpts of latest reports so synthesis is grounded in real research
    daily_excerpts = []
    for rep in (overview["latest_reports"]["daily"] or [])[:2]:
        full = db.get_report(int(rep["id"]))
        if full:
            daily_excerpts.append({
                "title": full.get("title"),
                "date": full.get("report_date"),
                "excerpt": str(full.get("markdown_content") or "")[:2200],
            })
    stock_excerpts = []
    for rep in (overview["latest_reports"]["stocks"] or [])[:5]:
        full = db.get_stock_deep_dive_report(str(rep["id"]))
        if full:
            stock_excerpts.append({
                "code": full.get("stock_code"),
                "name": full.get("stock_name"),
                "date": full.get("report_date"),
                "excerpt": str(full.get("report_markdown") or "")[:1800],
            })
    industry_excerpts = []
    for rep in (overview["latest_reports"]["industry"] or [])[:3]:
        full = db.get_industry_chain_report(str(rep["id"]))
        if full:
            industry_excerpts.append({
                "chain": full.get("chain_name"),
                "date": full.get("report_date"),
                "excerpt": str(full.get("report_markdown") or "")[:1400],
            })

    compact_context = {
        "generated_at": overview["generated_at"],
        "headline": overview["headline"],
        "macro_thermometer": overview["macro"],
        "etf_national_team_signal": overview["etf"].get("latest_signal"),
        "sector_etf_20d_flows": overview["sector_matrix"],
        "portfolio_health": overview["portfolio"],
        "upcoming_catalysts": [c for c in overview["catalysts"] if c.get("status") == "pending"][:12],
        "active_ideas": overview["active_ideas"][:8],
        "latest_daily_reports": daily_excerpts,
        "latest_stock_reports": stock_excerpts,
        "latest_industry_reports": industry_excerpts,
    }

    system_prompt = (
        "你是「椒盐研究」统一投研决策总控官。你的任务是把宏观风偏体温计、国家队与行业 ETF 资金流、"
        "最新盘前/行业/个股 v2.0 深度报告、核心观察池组合体检、未来硬催化剂日历以及历史观点记忆，整合成一份"
        "高度凝练、结论先行、可直接指导研究与风控纪律的一页式《椒盐研究统一综合研判》。\n"
        "硬性纪律：\n"
        "1. 严格使用简体中文与全角中文标点，阿拉伯数字，日期 YYYY-MM-DD；\n"
        "2. 严格区分【已核实实时数据 / 深度报告结论 / 模型推演 / 数据缺口】，数据不足直说不确定，绝不编造；\n"
        "3. 不输出无理由的直接下单/满仓喊单指令，而是给出情景判断、仓位风险预算区间、风格倾向与明确触发/证伪条件；\n"
        "4. 必须输出 5 个清晰章节：\n"
        "   - ## 1. 一句话总控定调与仓位风险预算\n"
        "   - ## 2. 宏观体温 × 国家队资金 × 行业 ETF 共振判断（主攻 / 左侧观察 / 拥挤警示）\n"
        "   - ## 3. 核心观察池逐只行动策略与硬证伪红线（Markdown 表格）\n"
        "   - ## 4. 近期硬催化剂应对清单与组合集中度提醒\n"
        "   - ## 5. 观点冲突检验与反共识警示"
    )
    user_prompt = (
        f"用户本次特别关注点：{user_focus or '无，按常规全维度综合研判输出'}\n\n"
        f"以下是系统刚刚采集并聚合的全维度实时快照（JSON）：\n"
        f"{json.dumps(compact_context, ensure_ascii=False)}"
    )

    answer, usage = client.complete(
        profile,
        api_key,
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        module_name="decision_overview_synthesis",
        prompt_version="overview-2.0.0",
        input_summary=f"unified_overview {user_focus[:120]}",
        response_format="markdown",
    )

    saved = db.save_overview_synthesis({
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "profile_id": profile_id,
        "model_name": str(profile.get("model") or profile.get("name") or ""),
        "user_focus": user_focus,
        "summary_markdown": answer,
        "context_json": {"usage": usage, "headline": overview["headline"], "macro_temp": overview["macro"].get("temperature")},
    })
    return saved
