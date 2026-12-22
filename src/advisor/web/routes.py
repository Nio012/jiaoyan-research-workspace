from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from advisor.connectors.fuyao_data_layer import fetch_macro_thermometer
from advisor.connectors.research_mcp import connection_status
from advisor.connectors.thermometer_history import get_thermometer_history
from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.data_freshness import normalize_refresh_mode
from advisor.web.decision_overview import (
    build_decision_overview,
    extract_briefing_file,
    synthesize_decision_overview,
)
from advisor.web.stock_deep_dive import normalize_stock_code

RouteResult = tuple[int, Any]
ExactHandler = Callable[["RouteContext"], RouteResult]
PatternHandler = Callable[["RouteContext", re.Match[str]], RouteResult]

LARGE_BODY_POST_PATHS: frozenset[str] = frozenset(
    {"/api/stocks/documents/upload", "/api/briefings"}
)


class ApiError(RuntimeError):
    """带明确 HTTP 状态码的业务/路由异常，由 server 层统一转 JSON 错误响应。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(slots=True)
class RouteContext:
    app: Any
    path: str
    query: dict[str, list[str]]
    body: dict[str, Any]

    def q(self, key: str, default: str = "") -> str:
        values = self.query.get(key)
        return values[0] if values else default

    def q_bool(self, key: str) -> bool:
        return self.q(key, "0").lower() in {"1", "true", "yes"}


# ---------------------------------------------------------------------------
# 1. 系统健康、总览与宏观体温计
# ---------------------------------------------------------------------------


def _get_health(ctx: RouteContext) -> RouteResult:
    return 200, {"ok": True, "service": "a-share-research-advisor"}


def _get_etf_status(ctx: RouteContext) -> RouteResult:
    etf_url = os.environ.get("ETF_DASHBOARD_URL", "http://127.0.0.1:8766").rstrip("/")
    online = False
    detail = ""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{etf_url}/api/health", timeout=0.8) as resp:
            online = resp.status == 200
    except Exception as exc:
        detail = str(exc)
    return 200, {
        "online": online,
        "url": etf_url,
        "embed_url": f"{etf_url}/?embed=1",
        "detail": detail,
    }


def _get_bootstrap(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.bootstrap()


def _get_overview(ctx: RouteContext) -> RouteResult:
    force = ctx.q_bool("refresh")
    refresh_mode = ctx.q("refresh_mode")
    auto_rot = os.environ.get("ADVISOR_DATA_MODE", "").lower() != "mock"
    return 200, build_decision_overview(
        ctx.app.db,
        ctx.app.project_root,
        force_refresh=force,
        refresh_mode=refresh_mode or None,
        auto_refresh_rotation=auto_rot,
    )


def _get_macro_thermometer(ctx: RouteContext) -> RouteResult:
    force = ctx.q_bool("refresh")
    refresh_mode = ctx.q("refresh_mode")
    return 200, fetch_macro_thermometer(
        force=force,
        refresh_mode=refresh_mode or None,
        db=ctx.app.db,
        project_root=ctx.app.project_root,
    )


def _get_thermometer_history(ctx: RouteContext) -> RouteResult:
    try:
        days = int(ctx.q("days", "60") or 60)
    except ValueError:
        days = 60
    benchmark = ctx.q("benchmark", "sh000300") or "sh000300"
    force = ctx.q_bool("refresh")
    return 200, get_thermometer_history(
        project_root=ctx.app.project_root,
        db=ctx.app.db,
        days=days,
        benchmark=benchmark,
        force_refresh=force,
    )


def _get_full_run_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    run = ctx.app.db.get_full_pipeline_run(match.group(1))
    if not run:
        raise ApiError("推演任务不存在", 404)
    return 200, run


def _get_pipeline(ctx: RouteContext) -> RouteResult:
    return 200, {
        "pipeline": ctx.app.db.pipeline_status(ctx.app.project_root),
        "datasources": {
            "eastmoney": {"key_present": ctx.app.secrets.has_data_source("eastmoney")}
        },
        "research_runs": ctx.app.db.list_research_runs(),
    }


def _post_datasources_check(ctx: RouteContext) -> RouteResult:
    return 200, connection_status()


def _post_overview_synthesize(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    profile_id = str(body.get("profile_id") or "")
    user_focus = str(body.get("focus") or "").strip()
    refresh_mode = normalize_refresh_mode(
        body.get("refresh_mode"), force=bool(body.get("force_refresh"))
    )
    saved = synthesize_decision_overview(
        db=ctx.app.db,
        secrets=ctx.app.secrets,
        client=ctx.app.llm_client,
        project_root=ctx.app.project_root,
        profile_id=profile_id,
        user_focus=user_focus,
        refresh_mode=refresh_mode,
    )
    return 201, {
        "synthesis": saved,
        "syntheses": ctx.app.db.list_overview_syntheses(limit=12),
    }


def _post_overview_full_run(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    run = ctx.app.start_full_pipeline_run(
        profile_id=str(body.get("profile_id") or ""),
        focus=str(body.get("focus") or "").strip(),
        include_premarket=bool(body.get("include_premarket", False)),
        refresh_mode=normalize_refresh_mode(
            body.get("refresh_mode"), force=bool(body.get("force_refresh"))
        ),
    )
    return 202, run


def _post_overview_omo(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    raw_inj = body.get("injection_yi")
    raw_mat = body.get("maturity_yi")
    if raw_inj in (None, "") or raw_mat in (None, ""):
        raise ValueError(
            "缺少必填参数：injection_yi（投放额）和 maturity_yi（到期额）均为必填数值"
        )
    try:
        inj = float(raw_inj)
        mat = float(raw_mat)
    except (TypeError, ValueError) as exc:
        raise ValueError("injection_yi 和 maturity_yi 必须为有效数字") from exc
    if inj < 0 or mat < 0 or inj > 50000 or mat > 50000:
        raise ValueError("投放额与到期额须在 0–50000 亿元合理区间内")
    net = round(inj - mat, 2)
    rate = body.get("rate_pct")
    rate_val: float | None = None
    if rate not in (None, ""):
        try:
            rate_val = float(rate)
        except (TypeError, ValueError) as exc:
            raise ValueError("rate_pct 必须为有效数字") from exc
        if not (0.5 <= rate_val <= 5.0):
            raise ValueError("逆回购利率 rate_pct 须在 0.5%–5.0% 合理区间内")
    omo_payload = {
        "date": str(
            body.get("date")
            or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        )[:10],
        "injection_yi": round(inj, 2),
        "maturity_yi": round(mat, 2),
        "net_injection_yi": net,
        "rate_pct": rate_val,
        "headline": str(
            body.get("headline")
            or f"央行逆回购投放 {inj:.0f} 亿、到期 {mat:.0f} 亿，净{'投放' if net >= 0 else '回笼'} {abs(net):.0f} 亿"
        ),
        "source": str(body.get("source") or "手动/AI 校准"),
    }
    ctx.app.db.set_setting(
        "pboc_omo_latest", json.dumps(omo_payload, ensure_ascii=False)
    )
    refreshed = fetch_macro_thermometer(
        force=True,
        bypass_cooldown=True,
        db=ctx.app.db,
        project_root=ctx.app.project_root,
    )
    return 201, {"omo": omo_payload, "macro": refreshed}


# ---------------------------------------------------------------------------
# 2. 外部简报、催化剂与关注池
# ---------------------------------------------------------------------------


def _get_briefings(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_briefings()


def _post_briefings(ctx: RouteContext) -> RouteResult:
    warnings: list[str] = []
    payload = dict(ctx.body)
    if payload.get("content_base64"):
        extracted, warnings = extract_briefing_file(
            str(payload.get("filename") or "briefing.txt"),
            str(payload.get("content_base64") or ""),
        )
        payload["content_text"] = extracted
        payload["original_filename"] = str(payload.get("filename") or "")
        if not str(payload.get("title") or "").strip():
            payload["title"] = Path(payload["original_filename"]).stem
    item = ctx.app.db.save_briefing(payload)
    return 201, {
        "item": item,
        "briefings": ctx.app.db.list_briefings(),
        "warnings": warnings,
    }


def _put_briefing(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    body = ctx.body
    if "enabled" in body and len(body) == 1:
        item = ctx.app.db.toggle_briefing(match.group(1), bool(body["enabled"]))
    else:
        item = ctx.app.db.save_briefing(body, briefing_id=match.group(1))
    return 200, {"item": item, "briefings": ctx.app.db.list_briefings()}


def _delete_briefing(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, {
        "deleted": ctx.app.db.delete_briefing(match.group(1)),
        "briefings": ctx.app.db.list_briefings(),
    }


def _get_catalysts(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_catalysts()


def _post_catalysts(ctx: RouteContext) -> RouteResult:
    item = ctx.app.db.save_catalyst(ctx.body)
    return 201, {"item": item, "catalysts": ctx.app.db.list_catalysts()}


def _put_catalyst(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    item = ctx.app.db.save_catalyst(ctx.body, event_id=match.group(1))
    return 200, {"item": item, "catalysts": ctx.app.db.list_catalysts()}


def _delete_catalyst(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, {
        "deleted": ctx.app.db.delete_catalyst(match.group(1)),
        "catalysts": ctx.app.db.list_catalysts(),
    }


def _get_watchlist(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_watchlist()


def _post_watchlist(ctx: RouteContext) -> RouteResult:
    body = dict(ctx.body)
    if body.get("stock_code"):
        body["stock_code"] = normalize_stock_code(str(body["stock_code"]))
    item = ctx.app.db.save_watchlist_item(body)
    return 201, {"item": item, "watchlist": ctx.app.db.list_watchlist()}


def _delete_watchlist(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, {
        "deleted": ctx.app.db.delete_watchlist_item(match.group(1)),
        "watchlist": ctx.app.db.list_watchlist(),
    }


def _post_watchlist_quant_check(ctx: RouteContext) -> RouteResult:
    from concurrent.futures import ThreadPoolExecutor
    from advisor.analysis.stock_quant_anchors import fetch_stock_quant_anchors

    items = ctx.app.db.list_watchlist()
    codes = ctx.body.get("codes") if isinstance(ctx.body.get("codes"), list) else [it.get("stock_code") for it in items]
    norm_codes = [normalize_stock_code(str(c or "")) for c in codes if str(c or "").strip()]
    unique_codes = list(dict.fromkeys(c for c in norm_codes if c))[:20]

    def _one(code: str) -> tuple[str, dict[str, Any]]:
        raw = fetch_stock_quant_anchors(code, project_root=ctx.app.project_root)
        vp = raw.get("valuation_percentiles") or {}
        er = raw.get("eps_revision_90d") or {}
        ch = raw.get("chip_and_supply_120d") or {}
        ph = vp.get("price_horizon") or {}
        return code, {
            "available": bool(raw.get("available")),
            "stock_code": code,
            "as_of_date": raw.get("as_of_date") or "",
            "close": vp.get("latest_close"),
            "pe_ttm": vp.get("current_pe_ttm"),
            "pe_3y_pct": (vp.get("pe_ttm_3y") or {}).get("percentile"),
            "pe_5y_pct": (vp.get("pe_ttm_5y") or {}).get("percentile"),
            "pb": vp.get("current_pb"),
            "valuation_zone": vp.get("valuation_zone") or "",
            "return_60d": ph.get("return_60d"),
            "return_120d": ph.get("return_120d"),
            "eps_revision_pct": er.get("next_year_revision_pct") if er.get("next_year_revision_pct") is not None else er.get("this_year_revision_pct"),
            "eps_label": er.get("revision_label") or "",
            "risk_level": ch.get("risk_level") or "",
            "risk_alerts": ch.get("risk_alerts") or [],
            "upcoming_unlocks_count": len(ch.get("upcoming_unlocks_120d") or []),
            "upcoming_unlock_free_ratio_pct": ch.get("upcoming_unlock_free_ratio_pct") or 0,
            "upcoming_unlock_market_cap_yi": ch.get("upcoming_unlock_market_cap_yi") or 0,
            "holder_trend": ch.get("holder_trend") or "",
            "margin_60d_pct": (ch.get("margin_60d") or {}).get("percentile_60d"),
        }

    results: dict[str, dict[str, Any]] = {}
    if unique_codes:
        with ThreadPoolExecutor(max_workers=min(5, len(unique_codes))) as pool:
            for code, summary in pool.map(_one, unique_codes):
                results[code] = summary
    return 200, {"count": len(results), "results": results}


# ---------------------------------------------------------------------------
# 3. 报告、研究运行与后台数据任务
# ---------------------------------------------------------------------------


def _get_reports(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_reports(ctx.q("q"), ctx.q("frequency"))


def _get_report_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    report = ctx.app.db.get_report(int(match.group(1)))
    if not report:
        raise ApiError("报告不存在", 404)
    return 200, report


def _post_reports_generate(ctx: RouteContext) -> RouteResult:
    return ctx.app.start_and_wait_research_run("premarket", ctx.body)


def _post_reports_sync(ctx: RouteContext) -> RouteResult:
    return 200, {
        "result": ctx.app.db.sync_reports(ctx.app.project_root),
        "reports": ctx.app.db.list_reports(),
    }


def _delete_report(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    result = ctx.app.reports.delete(int(match.group(1)))
    result["reports"] = ctx.app.db.list_reports()
    return 200, result


def _get_research_runs(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_research_runs()


def _get_research_run_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    run = ctx.app.db.get_research_run(match.group(1))
    if not run:
        raise ApiError("研究运行不存在", 404)
    return 200, run


def _post_research_runs(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    module = str(body.get("module") or "")
    request = (
        body.get("request")
        if isinstance(body.get("request"), dict)
        else {key: value for key, value in body.items() if key != "module"}
    )
    return 202, ctx.app.start_research_run(module, request)


def _get_jobs(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_jobs()


def _post_jobs_start(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    return 202, ctx.app.jobs.start(
        str(body.get("job_type") or ""),
        bool(body.get("force")),
        refresh_mode=body.get("refresh_mode"),
    )


def _post_job_cancel(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, ctx.app.jobs.cancel(match.group(1))


# ---------------------------------------------------------------------------
# 4. 个股深度研究与产业链研究
# ---------------------------------------------------------------------------


def _get_stock_reports(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_stock_deep_dive_reports(ctx.q("q"))


def _get_stock_quant_anchors(ctx: RouteContext) -> RouteResult:
    from advisor.analysis.stock_quant_anchors import fetch_stock_quant_anchors

    code = normalize_stock_code(ctx.q("code"))
    if not code:
        raise ApiError("缺少股票代码参数 code", 400)
    return 200, fetch_stock_quant_anchors(code, project_root=ctx.app.project_root)


def _get_stock_peer_comp(ctx: RouteContext) -> RouteResult:
    from advisor.analysis.industry_prosperity_and_peers import fetch_peer_comp_matrix

    code = normalize_stock_code(ctx.q("code"))
    if not code:
        raise ApiError("缺少股票代码参数 code", 400)
    return 200, fetch_peer_comp_matrix(code, max_peers=5)


def _get_report_tracking(ctx: RouteContext) -> RouteResult:
    report_type = ctx.q("type")
    return 200, ctx.app.db.list_report_tracking(report_type=report_type)


def _post_report_tracking_refresh(ctx: RouteContext) -> RouteResult:
    from advisor.analysis.report_postmortem import refresh_stock_report_tracking

    return 200, refresh_stock_report_tracking(ctx.app.db, ctx.app.project_root)


def _get_backtest_templates(ctx: RouteContext) -> RouteResult:
    from advisor.backtest.nl_parser import SUPPORTED_ASSET_FACTORS, SUPPORTED_MARKET_FACTORS
    from advisor.backtest.strategy import BUILTIN_STRATEGY_TEMPLATES

    return 200, {
        "templates": BUILTIN_STRATEGY_TEMPLATES,
        "saved_strategies": ctx.app.db.list_backtest_strategies(),
        "asset_factors": SUPPORTED_ASSET_FACTORS,
        "market_factors": SUPPORTED_MARKET_FACTORS,
    }


def _post_backtest_run(ctx: RouteContext) -> RouteResult:
    from advisor.backtest.engine import run_backtest_comparison

    body = ctx.body
    strategies = body.get("strategies")
    if not isinstance(strategies, list) or not strategies:
        if isinstance(body.get("strategy"), dict):
            strategies = [body["strategy"]]
        else:
            raise ValueError("请提供至少一个策略配置 strategies")
    return 200, run_backtest_comparison(
        strategies,
        project_root=ctx.app.project_root,
        start_date=str(body.get("start_date") or "").strip(),
        end_date=str(body.get("end_date") or "").strip(),
    )


def _post_backtest_parse_nl(ctx: RouteContext) -> RouteResult:
    from advisor.backtest.nl_parser import compile_nl_strategy

    text = str(ctx.body.get("text") or "").strip()
    if not text:
        raise ValueError("策略自然语言描述不能为空")
    return 200, compile_nl_strategy(
        text,
        db=ctx.app.db,
        secrets=ctx.app.secrets,
        client=ctx.app.llm_client,
        profile_id=str(ctx.body.get("profile_id") or "").strip(),
    )


def _post_backtest_strategies(ctx: RouteContext) -> RouteResult:
    saved = ctx.app.db.save_backtest_strategy(ctx.body)
    return 201, {"item": saved, "saved_strategies": ctx.app.db.list_backtest_strategies()}


def _delete_backtest_strategy(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, {
        "deleted": ctx.app.db.delete_backtest_strategy(match.group(1)),
        "saved_strategies": ctx.app.db.list_backtest_strategies(),
    }


def _get_stock_report_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    report = ctx.app.db.get_stock_deep_dive_report(match.group(1))
    if not report:
        raise ApiError("个股报告不存在", 404)
    return 200, report


def _post_stock_documents_upload(ctx: RouteContext) -> RouteResult:
    return 201, ctx.app.stocks.save_cninfo_upload(ctx.body)


def _post_stock_reports_generate(ctx: RouteContext) -> RouteResult:
    return ctx.app.start_and_wait_research_run("stock", ctx.body)


def _post_stock_reports_import(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    code = normalize_stock_code(str(body.get("stock_code") or ""))
    name = str(body.get("stock_name") or code).strip()
    markdown = str(body.get("report_markdown") or "").strip()
    if not markdown:
        raise ValueError("导入的报告 Markdown 不能为空")
    report_date = str(
        body.get("report_date")
        or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    )
    saved = ctx.app.db.save_stock_deep_dive_report(
        {
            "stock_code": code,
            "stock_name": name,
            "report_date": report_date,
            "report_markdown": markdown,
            "report_json": {
                "research_mode": "unified",
                "imported": True,
                "source_note": str(body.get("source_note") or "Antigravity 深度研究导入"),
                "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(
                    timespec="seconds"
                ),
            },
            "source_list": [
                {
                    "type": "imported_markdown",
                    "note": str(body.get("source_note") or "Antigravity 深度研究导入"),
                }
            ],
            "model_name": str(body.get("model_name") or "Antigravity v2.0"),
            "prompt_version": "enterprise_fundamental_research-1.0",
        }
    )
    return 201, {
        "report": saved,
        "stock_reports": ctx.app.db.list_stock_deep_dive_reports(),
    }


def _get_industry_reports(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_industry_chain_reports(ctx.q("q"))


def _get_industry_report_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    report = ctx.app.db.get_industry_chain_report(match.group(1))
    if not report:
        raise ApiError("产业链报告不存在", 404)
    return 200, report


def _post_industry_reports_generate(ctx: RouteContext) -> RouteResult:
    return ctx.app.start_and_wait_research_run("industry", ctx.body)


# ---------------------------------------------------------------------------
# 5. 研究会话、自由对话、观点库与交易归因
# ---------------------------------------------------------------------------


def _get_research_sessions(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.sessions.list()


def _get_research_session_detail(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    session = ctx.app.sessions.get(match.group(1))
    session["messages"] = ctx.app.db.list_messages(session["conversation_id"], limit=1000)
    return 200, session


def _post_research_sessions(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    module = str(body.get("module") or "stock")
    subject = str(body.get("subject") or "").strip()
    if module == "stock":
        subject = normalize_stock_code(subject)
    session = ctx.app.sessions.create(module, subject, str(body.get("title") or subject))
    if body.get("questions"):
        merged = list(
            dict.fromkeys([q["text"] for q in session["questions"]] + body["questions"])
        )
        session = ctx.app.sessions.set_questions(session["id"], merged)
    return 201, session


def _post_research_session_chat(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    body = ctx.body
    session = ctx.app.sessions.get(match.group(1))
    content = str(body.get("content") or "").strip()
    if not content:
        raise ValueError("消息不能为空")
    if body.get("include_as_question", True):
        ctx.app.sessions.add_question(session["id"], content)
    result = ctx.app.chat.send(
        content, str(body.get("profile_id") or ""), session["conversation_id"]
    )
    result["session"] = ctx.app.sessions.get(session["id"])
    return 201, result


def _put_research_session(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, ctx.app.sessions.set_questions(
        match.group(1), ctx.body.get("questions", [])
    )


def _get_conversations(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_conversations()


def _get_conversation_messages(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, ctx.app.db.list_messages(match.group(1))


def _post_conversations(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    return 201, ctx.app.db.create_conversation(
        str(body.get("title") or "新对话"), body.get("profile_id"), body.get("model")
    )


def _post_chat(ctx: RouteContext) -> RouteResult:
    body = ctx.body
    result = ctx.app.chat.send(
        str(body.get("content") or "").strip(),
        str(body.get("profile_id") or ""),
        body.get("conversation_id"),
    )
    if body.get("save_as_idea"):
        user_messages = ctx.app.db.list_messages(result["conversation_id"], limit=2)
        source = user_messages[0] if user_messages else None
        result["idea"] = ctx.app.db.save_idea(
            {
                "title": str(body.get("idea_title") or body.get("content") or "对话观点")[:60],
                "content": str(body.get("content") or ""),
                "tags": body.get("idea_tags") or ["对话观点"],
                "conviction": body.get("conviction", 3),
                "time_horizon": body.get("time_horizon", "中期"),
                "source_conversation_id": result["conversation_id"],
                "source_message_id": source.get("id") if source else None,
            }
        )
    return 201, result


def _get_ideas(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_ideas(ctx.q("status"))


def _post_ideas(ctx: RouteContext) -> RouteResult:
    return 201, ctx.app.db.save_idea(ctx.body)


def _put_idea(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, ctx.app.db.save_idea(ctx.body, int(match.group(1)))


def _get_attribution_trades(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_trade_records()


def _post_attribution_trades(ctx: RouteContext) -> RouteResult:
    trade = ctx.app.attribution.save_trade(ctx.body)
    return 201, {"trade": trade, "trades": ctx.app.db.list_trade_records()}


def _get_attribution_reviews(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.db.list_trade_attributions()


def _post_attribution_reviews_generate(ctx: RouteContext) -> RouteResult:
    review = ctx.app.attribution.generate_review(ctx.body)
    return 201, {
        "review": review,
        "attributions": ctx.app.db.list_trade_attributions(),
    }


# ---------------------------------------------------------------------------
# 6. 模型配置与 API Key 密钥管理
# ---------------------------------------------------------------------------


def _attach_profile_key_present(app: Any, profile: dict[str, Any]) -> dict[str, Any]:
    profile["key_present"] = (
        False if is_keyless_profile(profile) else app.secrets.has(profile["id"])
    )
    return profile


def _get_profiles(ctx: RouteContext) -> RouteResult:
    return 200, ctx.app.profiles_safe()


def _post_profiles(ctx: RouteContext) -> RouteResult:
    profile = ctx.app.db.save_profile(ctx.body)
    return 201, _attach_profile_key_present(ctx.app, profile)


def _put_profile(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    body = dict(ctx.body)
    body["id"] = match.group(1)
    profile = ctx.app.db.save_profile(body)
    return 200, _attach_profile_key_present(ctx.app, profile)


def _post_profile_key(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    key = str(ctx.body.get("api_key") or "").strip()
    if not key:
        raise ApiError("API Key 不能为空", 400)
    ctx.app.secrets.set(match.group(1), key)
    return 200, {"saved": True, "key_present": True}


def _delete_profile_key(ctx: RouteContext, match: re.Match[str]) -> RouteResult:
    return 200, {
        "deleted": ctx.app.secrets.delete(match.group(1)),
        "key_present": False,
    }


def _post_eastmoney_key(ctx: RouteContext) -> RouteResult:
    key = str(ctx.body.get("api_key") or "").strip()
    if not key:
        raise ApiError("东方财富 API Key 不能为空", 400)
    ctx.app.secrets.set_data_source("eastmoney", key)
    return 200, {"saved": True, "key_present": True}


def _delete_eastmoney_key(ctx: RouteContext) -> RouteResult:
    return 200, {
        "deleted": ctx.app.secrets.delete_data_source("eastmoney"),
        "key_present": False,
    }


# ---------------------------------------------------------------------------
# 声明式路由注册表与分发入口
# ---------------------------------------------------------------------------


EXACT_ROUTES: dict[str, dict[str, ExactHandler]] = {
    "GET": {
        "/api/health": _get_health,
        "/api/etf/status": _get_etf_status,
        "/api/bootstrap": _get_bootstrap,
        "/api/overview": _get_overview,
        "/api/overview/thermometer-history": _get_thermometer_history,
        "/api/macro/thermometer": _get_macro_thermometer,
        "/api/briefings": _get_briefings,
        "/api/catalysts": _get_catalysts,
        "/api/watchlist": _get_watchlist,
        "/api/pipeline": _get_pipeline,
        "/api/reports": _get_reports,
        "/api/reports/tracking": _get_report_tracking,
        "/api/backtest/templates": _get_backtest_templates,
        "/api/research-runs": _get_research_runs,
        "/api/research-sessions": _get_research_sessions,
        "/api/conversations": _get_conversations,
        "/api/ideas": _get_ideas,
        "/api/profiles": _get_profiles,
        "/api/stocks/reports": _get_stock_reports,
        "/api/stocks/quant-anchors": _get_stock_quant_anchors,
        "/api/stocks/peer-comp": _get_stock_peer_comp,
        "/api/industry/reports": _get_industry_reports,
        "/api/attribution/trades": _get_attribution_trades,
        "/api/attribution/reviews": _get_attribution_reviews,
        "/api/jobs": _get_jobs,
    },
    "POST": {
        "/api/research-sessions": _post_research_sessions,
        "/api/research-runs": _post_research_runs,
        "/api/datasources/check": _post_datasources_check,
        "/api/stocks/documents/upload": _post_stock_documents_upload,
        "/api/reports/generate": _post_reports_generate,
        "/api/reports/sync": _post_reports_sync,
        "/api/reports/tracking/refresh": _post_report_tracking_refresh,
        "/api/backtest/run": _post_backtest_run,
        "/api/backtest/parse-nl": _post_backtest_parse_nl,
        "/api/backtest/strategies": _post_backtest_strategies,
        "/api/stocks/reports/generate": _post_stock_reports_generate,
        "/api/stocks/reports/import": _post_stock_reports_import,
        "/api/overview/synthesize": _post_overview_synthesize,
        "/api/overview/full-run": _post_overview_full_run,
        "/api/overview/omo": _post_overview_omo,
        "/api/briefings": _post_briefings,
        "/api/catalysts": _post_catalysts,
        "/api/watchlist": _post_watchlist,
        "/api/watchlist/quant-check": _post_watchlist_quant_check,
        "/api/industry/reports/generate": _post_industry_reports_generate,
        "/api/attribution/trades": _post_attribution_trades,
        "/api/attribution/reviews/generate": _post_attribution_reviews_generate,
        "/api/profiles": _post_profiles,
        "/api/datasources/eastmoney/key": _post_eastmoney_key,
        "/api/jobs/start": _post_jobs_start,
        "/api/conversations": _post_conversations,
        "/api/chat": _post_chat,
        "/api/ideas": _post_ideas,
    },
    "PUT": {},
    "DELETE": {
        "/api/datasources/eastmoney/key": _delete_eastmoney_key,
    },
}


PATTERN_ROUTES: dict[str, list[tuple[re.Pattern[str], PatternHandler]]] = {
    "GET": [
        (re.compile(r"/api/overview/full-runs/([a-f0-9]+)"), _get_full_run_detail),
        (re.compile(r"/api/research-runs/([a-f0-9]+)"), _get_research_run_detail),
        (re.compile(r"/api/reports/(\d+)"), _get_report_detail),
        (re.compile(r"/api/research-sessions/([a-f0-9]+)"), _get_research_session_detail),
        (re.compile(r"/api/conversations/([a-f0-9]+)/messages"), _get_conversation_messages),
        (re.compile(r"/api/stocks/reports/([a-f0-9]+)"), _get_stock_report_detail),
        (re.compile(r"/api/industry/reports/([a-f0-9]+)"), _get_industry_report_detail),
    ],
    "POST": [
        (re.compile(r"/api/research-sessions/([a-f0-9]+)/chat"), _post_research_session_chat),
        (re.compile(r"/api/profiles/([\w-]+)/key"), _post_profile_key),
        (re.compile(r"/api/jobs/([a-f0-9]+)/cancel"), _post_job_cancel),
    ],
    "PUT": [
        (re.compile(r"/api/research-sessions/([a-f0-9]+)"), _put_research_session),
        (re.compile(r"/api/profiles/([\w-]+)"), _put_profile),
        (re.compile(r"/api/catalysts/([\w-]+)"), _put_catalyst),
        (re.compile(r"/api/briefings/([\w-]+)"), _put_briefing),
        (re.compile(r"/api/ideas/(\d+)"), _put_idea),
    ],
    "DELETE": [
        (re.compile(r"/api/reports/(\d+)"), _delete_report),
        (re.compile(r"/api/profiles/([\w-]+)/key"), _delete_profile_key),
        (re.compile(r"/api/catalysts/([\w-]+)"), _delete_catalyst),
        (re.compile(r"/api/watchlist/([\w.-]+)"), _delete_watchlist),
        (re.compile(r"/api/briefings/([\w-]+)"), _delete_briefing),
        (re.compile(r"/api/backtest/strategies/([\w-]+)"), _delete_backtest_strategy),
    ],
}


def dispatch_route(
    method: str,
    path: str,
    *,
    app: Any,
    query: dict[str, list[str]] | None = None,
    body: dict[str, Any] | None = None,
) -> RouteResult | None:
    """按 HTTP 方法和路径匹配声明式路由表；未命中返回 None。"""
    verb = method.upper()
    ctx = RouteContext(app=app, path=path, query=query or {}, body=body or {})
    exact = EXACT_ROUTES.get(verb, {}).get(path)
    if exact is not None:
        return exact(ctx)
    for pattern, handler in PATTERN_ROUTES.get(verb, ()):
        match = pattern.fullmatch(path)
        if match is not None:
            return handler(ctx, match)
    return None


def list_registered_routes() -> dict[str, dict[str, list[str]]]:
    """返回所有已注册的精确路径和正则路径清单，用于自检与测试。"""
    methods = sorted(set(EXACT_ROUTES) | set(PATTERN_ROUTES))
    return {
        verb: {
            "exact": sorted(EXACT_ROUTES.get(verb, {}).keys()),
            "patterns": [pat.pattern for pat, _ in PATTERN_ROUTES.get(verb, ())],
        }
        for verb in methods
    }
