"""Tonghuashun fuyao MCP unified data layer & macro risk-appetite thermometer."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from advisor.connectors.research_mcp import MCPError, ResearchMCP, discover

SHANGHAI = ZoneInfo("Asia/Shanghai")

CORE_INDICES: tuple[tuple[str, str, str], ...] = (
    ("000001.SH", "上证指数", "大盘"),
    ("399001.SZ", "深证成指", "大盘"),
    ("000300.SH", "沪深300", "核心宽基"),
    ("399006.SZ", "创业板指", "成长进攻"),
    ("000688.SH", "科创50", "硬科技"),
    ("000852.SH", "中证1000", "小盘弹性"),
    ("000015.SH", "上证红利", "红利防御"),
)

_CACHE_LOCK = threading.Lock()
_MACRO_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_MACRO_TTL_SECONDS = 180.0


def _to_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _latest_trading_date_ms(a_share_client: ResearchMCP) -> tuple[int | None, str]:
    now = datetime.now(SHANGHAI)
    start = (now - timedelta(days=15)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")
    try:
        res = a_share_client.call(
            "get_a_share_calendar_trading_days",
            {"start_date": start, "end_date": end},
        )
        items = (res.get("data") or {}).get("item") or (res.get("data") or {}).get("trading_days") or []
        dates: list[str] = []
        for row in items:
            if isinstance(row, str):
                dates.append(row[:10])
            elif isinstance(row, dict):
                val = row.get("date") or row.get("trading_date") or row.get("trade_date") or row.get("calendar_date")
                if val:
                    dates.append(str(val)[:10])
        if dates:
            latest = sorted(dates)[-1]
            dt = datetime.strptime(latest, "%Y-%m-%d").replace(tzinfo=SHANGHAI)
            return int(dt.timestamp() * 1000), latest
    except Exception:
        pass
    # Fallback: step back to latest weekday
    d = now.replace(hour=0, minute=0, second=0, microsecond=0)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return int(d.timestamp() * 1000), d.strftime("%Y-%m-%d")


def _pool_total(a_share_client: ResearchMCP, tool_name: str, date_ms: int | None) -> int | None:
    params: dict[str, Any] = {"page": 1, "size": 10}
    if date_ms:
        params["date_ms"] = date_ms
    try:
        res = a_share_client.call(tool_name, params)
        data = res.get("data") or {}
        pag = data.get("pagination") or {}
        if pag.get("total") is not None:
            return int(pag["total"])
        items = data.get("item") or []
        return len(items)
    except Exception:
        return None


def fetch_macro_thermometer(*, force: bool = False, home=None) -> dict[str, Any]:
    """Fetch real-time A-share index breadth, turnover, style spread & limit-up sentiment via fuyao MCP."""
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        if not force and _MACRO_CACHE["data"] is not None and (now_mono - _MACRO_CACHE["ts"]) < _MACRO_TTL_SECONDS:
            return _MACRO_CACHE["data"]

    configs = discover(home=home)
    fetched_at = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    indices_rows: list[dict[str, Any]] = []
    gaps: list[str] = []
    sources: list[str] = []

    if "fuyao-a-share-index" in configs:
        try:
            idx_client = ResearchMCP(configs["fuyao-a-share-index"], timeout=12)
            codes = ",".join(item[0] for item in CORE_INDICES)
            resp = idx_client.call("get_a_share_index_prices_snapshot", {"thscodes": codes})
            items = {row.get("thscode"): row for row in ((resp.get("data") or {}).get("item") or []) if isinstance(row, dict)}
            for code, name, group in CORE_INDICES:
                row = items.get(code) or {}
                turnover_raw = _to_float(row.get("turnover"))
                indices_rows.append({
                    "code": code,
                    "name": name,
                    "group": group,
                    "last_price": _to_float(row.get("last_price")),
                    "change_pct": _to_float(row.get("price_change_ratio_pct")),
                    "turnover_yi": round(turnover_raw / 1e8, 2) if turnover_raw is not None else None,
                })
            sources.append("同花顺指数 MCP")
        except (MCPError, Exception) as exc:
            gaps.append(f"同花顺指数快照获取失败：{exc}")
    else:
        gaps.append("未发现 fuyao-a-share-index MCP 配置")

    by_code = {row["code"]: row for row in indices_rows}
    sh_turn = (by_code.get("000001.SH") or {}).get("turnover_yi")
    sz_turn = (by_code.get("399001.SZ") or {}).get("turnover_yi")
    total_turnover_yi = round(sh_turn + sz_turn, 2) if (sh_turn is not None and sz_turn is not None) else None

    def _spread(code_a: str, code_b: str) -> float | None:
        a = (by_code.get(code_a) or {}).get("change_pct")
        b = (by_code.get(code_b) or {}).get("change_pct")
        if a is None or b is None:
            return None
        return round(a - b, 2)

    growth_vs_dividend = _spread("399006.SZ", "000015.SH")
    small_vs_large = _spread("000852.SH", "000300.SH")
    star_vs_hs300 = _spread("000688.SH", "000300.SH")

    sentiment: dict[str, Any] = {
        "trade_date": "",
        "limit_up_count": None,
        "limit_down_count": None,
        "limit_break_count": None,
        "seal_rate_pct": None,
    }
    if "fuyao-a-share" in configs:
        try:
            a_client = ResearchMCP(configs["fuyao-a-share"], timeout=12)
            # First try today; if empty (weekend / premarket), query latest trading day.
            lu = _pool_total(a_client, "get_a_share_special_data_limit_up_pool", None)
            ld = _pool_total(a_client, "get_a_share_special_data_limit_down_pool", None)
            lb = _pool_total(a_client, "get_a_share_special_data_limit_break_pool", None)
            trade_date = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
            if (lu or 0) == 0 and (ld or 0) == 0:
                date_ms, trade_date = _latest_trading_date_ms(a_client)
                lu = _pool_total(a_client, "get_a_share_special_data_limit_up_pool", date_ms)
                ld = _pool_total(a_client, "get_a_share_special_data_limit_down_pool", date_ms)
                lb = _pool_total(a_client, "get_a_share_special_data_limit_break_pool", date_ms)
            seal_rate = None
            if lu is not None and lb is not None and (lu + lb) > 0:
                seal_rate = round(lu / (lu + lb) * 100, 1)
            sentiment = {
                "trade_date": trade_date,
                "limit_up_count": lu,
                "limit_down_count": ld,
                "limit_break_count": lb,
                "seal_rate_pct": seal_rate,
            }
            sources.append("同花顺 A股 MCP")
        except Exception as exc:
            gaps.append(f"涨跌停情绪池获取失败：{exc}")
    else:
        gaps.append("未发现 fuyao-a-share MCP 配置")

    # Compute transparent 0-100 risk-appetite temperature from available real metrics
    score_parts: list[float] = []
    if total_turnover_yi is not None:
        # 6000亿 -> 25分，12000亿 -> 55分，20000亿+ -> 85分
        vol_score = max(15.0, min(92.0, 20.0 + (total_turnover_yi - 6000.0) / 14000.0 * 65.0))
        score_parts.append(vol_score)
    hs300_chg = (by_code.get("000300.SH") or {}).get("change_pct")
    if hs300_chg is not None:
        score_parts.append(max(10.0, min(90.0, 50.0 + hs300_chg * 14.0)))
    if sentiment["limit_up_count"] is not None and sentiment["limit_down_count"] is not None:
        lu_n = sentiment["limit_up_count"]
        ld_n = sentiment["limit_down_count"]
        breadth_ratio = lu_n / max(1, lu_n + ld_n)
        score_parts.append(max(10.0, min(95.0, breadth_ratio * 100.0)))
    if sentiment["seal_rate_pct"] is not None:
        score_parts.append(max(10.0, min(95.0, float(sentiment["seal_rate_pct"]))))

    temperature = round(sum(score_parts) / len(score_parts), 1) if score_parts else None
    if temperature is None:
        regime = "数据不足"
        style_hint = "等待同花顺实时行情连接"
    elif temperature < 35:
        regime = "冰点防御"
        style_hint = "偏红利防御 / 左侧等待国家队脉冲共振"
    elif temperature < 50:
        regime = "偏谨慎震荡"
        style_hint = "均衡配置 · 严控追高"
    elif temperature < 68:
        regime = "温和偏暖"
        style_hint = "景气主线结构性进攻"
    elif temperature < 82:
        regime = "高风险偏好"
        style_hint = "成长与弹性占优 · 注意拥挤度"
    else:
        regime = "情绪过热警示"
        style_hint = "防范短期回撤与风格切换"

    result = {
        "fetched_at": fetched_at,
        "sources": sources,
        "status": "loaded" if indices_rows else "partial",
        "temperature": temperature,
        "regime": regime,
        "style_hint": style_hint,
        "total_turnover_yi": total_turnover_yi,
        "style_spreads": {
            "growth_vs_dividend_pp": growth_vs_dividend,
            "small_vs_large_pp": small_vs_large,
            "star_vs_hs300_pp": star_vs_hs300,
        },
        "sentiment": sentiment,
        "indices": indices_rows,
        "data_gaps": gaps,
    }
    with _CACHE_LOCK:
        _MACRO_CACHE["ts"] = now_mono
        _MACRO_CACHE["data"] = result
    return result
