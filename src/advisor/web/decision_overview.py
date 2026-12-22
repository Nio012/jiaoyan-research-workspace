"""Unified Decision Overview aggregator & one-click cross-dimensional synthesis engine."""
from __future__ import annotations

import base64
import binascii
import copy
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.connectors.free_market_data import (
    fetch_free_55_industry_rotation,
    fetch_free_geopolitical_news,
    fetch_free_overseas_mapping,
)
from advisor.connectors.fuyao_data_layer import fetch_macro_thermometer
from advisor.connectors.research_mcp import discover
from advisor.connectors.thermometer_history import get_thermometer_history
from advisor.llm import LLMClient
from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.data_freshness import (
    SHANGHAI,
    a_share_market_phase,
    can_reuse_tier1_a_share,
    can_reuse_tier2_daily_release,
    can_reuse_tier3_overseas,
    is_stale_reuse_reason,
    normalize_refresh_mode,
    shanghai_now,
    validate_fresh_tier2_date,
)
from advisor.web.db import ResearchDatabase
from advisor.web.information_collection import EastmoneyResearchProvider, RecipeRegistry
from advisor.web.stock_deep_dive import _extract_doc_text, _extract_docx_text

SECTOR_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("半导体/芯片", ("513310", "588200", "512480", "512760")),
    ("科技/AI通信", ("515000", "515880", "515050", "515980", "562500")),
    ("国防军工", ("512660", "512710")),
    ("医药医疗", ("512170", "512010", "512290")),
    ("新能源/光伏", ("515790", "516160", "515030")),
    ("周期资源", ("515220", "512400", "516020", "515210")),
    ("金融/券商", ("512880", "512000", "512800")),
    ("消费白酒", ("512690", "515170", "510150")),
    ("红利/央企", ("510880", "512890", "515950")),
)

BROAD_ETFS: tuple[tuple[str, str], ...] = (
    ("510300", "沪深300ETF"),
    ("510050", "上证50ETF"),
    ("510500", "中证500ETF"),
    ("512100", "中证1000ETF"),
    ("159915", "创业板ETF"),
    ("588000", "科创50ETF"),
)

_ETF_QUOTE_LOCK = threading.Lock()
_ETF_QUOTE_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}


def _etf_tencent_symbol(code: str) -> str:
    c = str(code).strip()
    return f"sh{c}" if c.startswith(("5", "6")) else f"sz{c}"


def _fetch_etf_realtime_quotes(codes: list[str], *, force: bool = False) -> dict[str, dict[str, Any]]:
    """通过腾讯批量行情接口毫秒级拉取 ETF 当日二级市场收盘价、涨跌幅与成交额（15:00 收盘即刻可用）。"""
    if os.environ.get("ADVISOR_DATA_MODE", "").lower() == "mock":
        return {}
    uniq = sorted({str(c).strip() for c in codes if str(c).strip()})
    if not uniq:
        return {}
    now_mono = time.monotonic()
    with _ETF_QUOTE_LOCK:
        if not force and _ETF_QUOTE_CACHE["data"] and (now_mono - _ETF_QUOTE_CACHE["ts"]) < 60.0:
            if all(c in _ETF_QUOTE_CACHE["data"] for c in uniq):
                return copy.deepcopy(_ETF_QUOTE_CACHE["data"])

    symbols = ",".join(_etf_tencent_symbol(c) for c in uniq)
    url = f"https://qt.gtimg.cn/q={symbols}"
    raw_text = ""
    curl_bin = shutil.which("curl")
    if curl_bin:
        try:
            proc = subprocess.run(
                [curl_bin, "-fsS", "--noproxy", "*", "--max-time", "5", url],
                capture_output=True,
                timeout=7,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                raw_text = proc.stdout.decode("gbk", errors="ignore")
        except Exception:
            raw_text = ""
    if not raw_text:
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with opener.open(req, timeout=5.0) as resp:
                raw_text = resp.read().decode("gbk", errors="ignore")
        except Exception:
            return {}

    quotes: dict[str, dict[str, Any]] = {}
    for line in raw_text.splitlines():
        if '="' not in line:
            continue
        try:
            body = line.split('="', 1)[1].rsplit('";', 1)[0]
            parts = body.split("~")
            if len(parts) < 38:
                continue
            code = parts[2].strip()
            price = float(parts[3]) if parts[3] else None
            pct = float(parts[32]) if parts[32] else None
            # parts[37] 单位为万元
            amt_wan = float(parts[37]) if parts[37] else None
            ts_raw = parts[30].strip() if len(parts) > 30 else ""
            q_date = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 and ts_raw[:8].isdigit() else ""
            if code:
                quotes[code] = {
                    "code": code,
                    "name": parts[1].strip(),
                    "price": round(price, 4) if price is not None else None,
                    "today_pct": round(pct, 2) if pct is not None else None,
                    "turnover_yi": round(amt_wan / 10000.0, 2) if amt_wan is not None else None,
                    "quote_date": q_date,
                }
        except (ValueError, IndexError):
            continue

    if quotes:
        with _ETF_QUOTE_LOCK:
            _ETF_QUOTE_CACHE["ts"] = time.monotonic()
            _ETF_QUOTE_CACHE["data"] = {**_ETF_QUOTE_CACHE.get("data", {}), **quotes}
    return quotes


def _classify_price_flow_regime(flow_anchor: float | None, ret_anchor: float | None) -> str:
    """结合区间净申赎与 ETF 自身涨跌幅，区分顺势共振、逆势吸筹与逢高派发。"""
    f = flow_anchor if isinstance(flow_anchor, (int, float)) else 0.0
    r = ret_anchor if isinstance(ret_anchor, (int, float)) else None
    if f > 5.0:
        if r is not None and r <= -3.0:
            return "逆势吸筹（跌价净申购）"
        if r is not None and r >= 3.0:
            return "量价共振上涨"
        return "资金温和净流入"
    if f < -5.0:
        if r is not None and r >= 3.0:
            return "逢高派发（涨价净赎回）"
        if r is not None and r <= -3.0:
            return "量价双弱流出"
        return "资金温和净流出"
    if r is not None and r >= 5.0:
        return "价强量平"
    if r is not None and r <= -5.0:
        return "价弱量平"
    return "量价震荡平衡"

_ETF_CACHE_LOCK = threading.Lock()
_ETF_FETCH_LOCK = threading.Lock()
_ETF_CACHE: dict[str, Any] = {"ts": 0.0, "fetched_at": "", "data": None}
_ETF_FORCE_COOLDOWN_SECONDS = 15.0

_ROTATION_REFRESH_LOCK = threading.Lock()
_ROTATION_REFRESH_STATE: dict[str, Any] = {"in_flight": False, "last_ts": 0.0}
_ROTATION_COOLDOWN_SECONDS = 30.0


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


def fetch_etf_snapshot(
    etf_url: str,
    *,
    force: bool = False,
    refresh_mode: str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    mode = normalize_refresh_mode(refresh_mode, force=force)
    current = shanghai_now(now)
    now_mono = time.monotonic()

    def _try_cached() -> dict[str, Any] | None:
        cached = _ETF_CACHE["data"]
        age = now_mono - _ETF_CACHE["ts"]
        if cached is None or not cached.get("online"):
            return None
        if mode == "force_all":
            if age < _ETF_FORCE_COOLDOWN_SECONDS:
                out = copy.deepcopy(cached)
                out["refresh_status"] = "reused"
                out["refresh_reason"] = "15 秒防连点冷却复用"
                return out
            return None
        sig_date = str(((cached.get("latest_signal") or {}).get("date")) or "")
        ok, reason = can_reuse_tier2_daily_release(
            sig_date, _ETF_CACHE.get("fetched_at"), current, kind="etf", refresh_mode=mode
        )
        if ok:
            out = copy.deepcopy(cached)
            out["refresh_status"] = "reused"
            out["refresh_reason"] = reason
            return out
        return None

    with _ETF_CACHE_LOCK:
        hit = _try_cached()
        if hit is not None:
            return hit

    with _ETF_FETCH_LOCK:
        now_mono = time.monotonic()
        with _ETF_CACHE_LOCK:
            hit = _try_cached()
            if hit is not None:
                return hit

        base = etf_url.rstrip("/")
        result: dict[str, Any] = {
            "online": False,
            "url": base,
            "latest_signal": None,
            "thresholds": {},
            "sector_flows": [],
            "error": "",
            "refresh_status": "offline",
            "refresh_reason": "ETF 服务离线",
            "fetched_at": current.isoformat(timespec="seconds"),
        }
        try:
            sig = _http_json(f"{base}/api/signals", timeout=3.0)
            result["online"] = True
            result["latest_signal"] = sig.get("latest")
            result["thresholds"] = sig.get("thresholds") or {}
        except Exception as exc:
            result["error"] = str(exc)
            return result

        # Pull recent 20-day net flow & return for 7 representative sector ETF groups in parallel
        def _fetch_one_sector(item: tuple[str, tuple[str, ...]]) -> dict[str, Any] | None:
            label, codes = item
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
                return {
                    "sector": label,
                    "codes": list(codes),
                    "end_aum_yi": kpis.get("end_aum"),
                    "flow_20d_yi": round(float(flow_20d), 2) if isinstance(flow_20d, (int, float)) else None,
                    "latest_day_flow_yi": kpis.get("latest_day_flow"),
                    "twr_pct": kpis.get("twr_pct"),
                    "behavior_gap_pp": kpis.get("behavior_gap_pp"),
                    "end_date": kpis.get("end_date"),
                }
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=len(SECTOR_GROUPS)) as pool:
            sectors = [row for row in pool.map(_fetch_one_sector, SECTOR_GROUPS) if row is not None]

        sectors.sort(key=lambda item: float(item.get("flow_20d_yi") or -1e9), reverse=True)
        result["sector_flows"] = sectors
        sig_date = str(((result.get("latest_signal") or {}).get("date")) or "")
        etf_date_check = validate_fresh_tier2_date(sig_date, "etf", current)
        result["stale"] = not etf_date_check["fresh"]
        result["stale_reason"] = "" if etf_date_check["fresh"] else etf_date_check["reason"]
        result["refresh_status"] = "stale" if result["stale"] else "fetched"
        result["refresh_reason"] = etf_date_check["reason"] if result["stale"] else "实时拉取 ETF 看板快照"
        with _ETF_CACHE_LOCK:
            _ETF_CACHE["ts"] = time.monotonic()
            _ETF_CACHE["fetched_at"] = result["fetched_at"]
            _ETF_CACHE["data"] = copy.deepcopy(result)
        return result


def _latest_processed_json(project_root: Path, pattern: str) -> dict[str, Any]:
    proc = Path(project_root) / "data_cache" / "processed"
    if not proc.exists():
        return {}
    candidates = sorted(proc.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
        except (OSError, json.JSONDecodeError):
            continue
    return {}


def _extract_geopolitical_headlines(geo_payload: dict[str, Any], limit: int = 8) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(geo_payload, dict):
        return out
    raw = geo_payload.get("raw_response") or geo_payload.get("response") or geo_payload
    candidates: list[Any] = []
    if isinstance(raw, dict):
        for key in ("events", "items", "articles", "news"):
            val = raw.get(key)
            if isinstance(val, list):
                candidates.extend(val)
        data = raw.get("data")
        if isinstance(data, dict):
            for key in ("newsList", "items", "articles", "list", "llmSearchResponse"):
                val = data.get(key)
                if isinstance(val, list):
                    candidates.extend(val)
                elif isinstance(val, dict):
                    for sub in ("data", "items", "newsList", "articles"):
                        sv = val.get(sub)
                        if isinstance(sv, list):
                            candidates.extend(sv)
        elif isinstance(data, list):
            candidates.extend(data)
    seen: set[str] = set()
    for row in candidates:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("headline") or row.get("summary") or "").strip()
        if not title or title[:35] in seen:
            continue
        seen.add(title[:35])
        out.append({
            "title": title[:140],
            "time": str(row.get("published_at") or row.get("publishTime") or row.get("date") or geo_payload.get("date") or "")[:16],
            "source": str(row.get("source") or row.get("mediaName") or "国际政治/宏观要闻"),
        })
        if len(out) >= limit:
            break
    return out


def load_overview_market_rotation(project_root: Path) -> dict[str, Any]:
    """Load latest 55-industry rotation, overseas mapping & geopolitical news for unified overview."""
    ind = _latest_processed_json(project_root, "eastmoney_industry_rotation_*.json")
    ovs = _latest_processed_json(project_root, "eastmoney_overseas_*.json")
    geo = _latest_processed_json(project_root, "geopolitical_events_*.json")

    ranking = ind.get("ranking") or []
    def _pack_ind_row(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "rank": r.get("rank"),
            "industry": r.get("industry"),
            "board_code": r.get("board_code") or "",
            "total_score": r.get("total_score"),
            "short_term_score": r.get("short_term_score"),
            "conclusion": r.get("horizon_stance") or r.get("conclusion") or "",
            "latest_change_pct": (r.get("changes") or [None])[0] if isinstance(r.get("changes"), list) else r.get("latest_change_pct"),
            "net_inflow": (r.get("net_inflows") or [None])[0] if isinstance(r.get("net_inflows"), list) else r.get("net_inflow"),
            "return_20d": r.get("return_20d"),
            "return_60d": r.get("return_60d"),
            "return_120d": r.get("return_120d"),
            "rs_60d": r.get("rs_60d"),
            "rs_120d": r.get("rs_120d"),
            "main_inflow_60d_yi": r.get("main_inflow_60d_yi"),
            "main_inflow_120d_yi": r.get("main_inflow_120d_yi"),
            "crowding_120d_pct": r.get("crowding_120d_pct"),
            "crowding_label": r.get("crowding_label") or "",
            "etf_group": r.get("etf_group") or "",
            "etf_flow_20d_yi": r.get("etf_flow_20d_yi"),
            "etf_flow_60d_yi": r.get("etf_flow_60d_yi"),
            "etf_flow_120d_yi": r.get("etf_flow_120d_yi"),
            "etf_flow_60d_pct": r.get("etf_flow_60d_pct"),
            "history_days": r.get("history_days") or 0,
        }

    top_ind = [_pack_ind_row(r) for r in ranking[:10]]
    bottom_ind = [_pack_ind_row(r) for r in (ranking[-5:] if len(ranking) > 10 else [])]

    overseas_items = []
    for item in (ovs.get("items") or [])[:12]:
        changes = item.get("changes") or []
        closes = item.get("closes") or []
        dates = item.get("dates") or []
        overseas_items.append({
            "entity": item.get("entity"),
            "date": dates[0] if dates else ovs.get("date"),
            "close": closes[0] if closes else None,
            "change": changes[0] if changes else None,
        })

    return {
        "industry": {
            "date": ind.get("date") or "",
            "data_as_of": ind.get("data_as_of") or "",
            "generated_at": ind.get("generated_at") or "",
            "formula_version": ind.get("formula_version") or "rotation_v2_unified",
            "source": ind.get("source") or "东方财富55行业轮换",
            "coverage": ind.get("coverage") or 0,
            "total_count": len(ranking),
            "top": top_ind,
            "bottom": bottom_ind,
        },
        "overseas": {
            "date": ovs.get("date") or "",
            "data_as_of": ovs.get("data_as_of") or (overseas_items[0].get("date") if overseas_items else "") or "",
            "generated_at": ovs.get("generated_at") or "",
            "source": ovs.get("source") or "海外市场映射",
            "coverage": ovs.get("coverage") or 0,
            "returned": ovs.get("returned") or len(overseas_items),
            "items": overseas_items,
        },
        "geopolitics": {
            "date": geo.get("date") or "",
            "generated_at": geo.get("generated_at") or "",
            "source": geo.get("source") or "国际政治与宏观要闻",
            "headlines": _extract_geopolitical_headlines(geo, limit=8),
        },
    }


def _write_processed_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def refresh_overview_market_batches(
    project_root: Path,
    secrets,
    *,
    refresh_mode: str = "smart",
    now: datetime | str | None = None,
    db: Any = None,
) -> dict[str, Any]:
    """Tier-aware zero-quota refresh of 55-industry rotation, overseas mapping & live geopolitical news.

    - Tier 1 (55-industry rotation): reused post-close / within intraday TTL; otherwise fetched via zero-quota Eastmoney boards.
    - Tier 3 (overseas mapping): reused within current US close window; otherwise fetched via Yahoo Finance.
    - Tier 0 (geopolitics news): ALWAYS refreshed fresh via zero-quota Eastmoney news search (60s debounce).
    """
    mode = normalize_refresh_mode(refresh_mode)
    current = shanghai_now(now)
    today_str = current.date().isoformat()
    proc = Path(project_root) / "data_cache" / "processed"
    proc.mkdir(parents=True, exist_ok=True)

    reused = 0
    fetched = 0
    errors: list[str] = []
    details: dict[str, Any] = {}

    # 1. Tier 1: 55-industry rotation (also auto-upgrade legacy v2 cache lacking 60–120D horizon fields)
    existing_ind = _latest_processed_json(project_root, "eastmoney_industry_rotation_*.json")
    ind_ts = existing_ind.get("generated_at") or existing_ind.get("date")
    ind_ok, ind_reason = can_reuse_tier1_a_share(ind_ts, current, refresh_mode=mode)
    has_v3_horizon = (
        existing_ind.get("formula_version") == "v3_horizon_60_120d"
        and any(r.get("return_60d") is not None for r in (existing_ind.get("ranking") or [])[:5])
    )
    need_v3_upgrade = (
        mode != "news_only"
        and os.environ.get("ADVISOR_DATA_MODE", "").lower() != "mock"
        and not has_v3_horizon
    )
    if ind_ok and existing_ind.get("ranking") and not need_v3_upgrade:
        reused += 11
        details["industry"] = {"status": "reused", "reason": ind_reason, "date": existing_ind.get("data_as_of") or existing_ind.get("date")}
    else:
        try:
            ind_payload = fetch_free_55_industry_rotation(project_root, now=current, db=db)
            if ind_payload.get("ranking"):
                _write_processed_atomic(proc / f"eastmoney_industry_rotation_{today_str}.json", ind_payload)
                fetched += 11
                details["industry"] = {"status": "fetched", "date": ind_payload.get("data_as_of"), "count": len(ind_payload["ranking"])}
            else:
                errors.append("55 行业轮换未拉取到有效板块数据")
                details["industry"] = {"status": "missing"}
        except Exception as exc:
            errors.append(f"55 行业轮换更新异常：{exc}")
            details["industry"] = {"status": "error", "error": str(exc)}

    # 2. Tier 3: Overseas mapping
    existing_ovs = _latest_processed_json(project_root, "eastmoney_overseas_*.json")
    ovs_ts = existing_ovs.get("generated_at") or existing_ovs.get("date")
    ovs_ok, ovs_reason = can_reuse_tier3_overseas(ovs_ts, current, continuous=False, refresh_mode=mode)
    if ovs_ok and existing_ovs.get("items"):
        reused += 6
        details["overseas"] = {"status": "reused", "reason": ovs_reason, "date": existing_ovs.get("data_as_of") or existing_ovs.get("date")}
    else:
        try:
            ovs_payload = fetch_free_overseas_mapping(now=current)
            if ovs_payload.get("items"):
                _write_processed_atomic(proc / f"eastmoney_overseas_{today_str}.json", ovs_payload)
                fetched += 6
                details["overseas"] = {"status": "fetched", "date": ovs_payload.get("data_as_of"), "count": len(ovs_payload["items"])}
            else:
                errors.append("海外映射未拉取到有效数据")
                details["overseas"] = {"status": "missing"}
        except Exception as exc:
            errors.append(f"海外映射更新异常：{exc}")
            details["overseas"] = {"status": "error", "error": str(exc)}

    # 3. Tier 0: Geopolitical & macro live news (always refreshed fresh)
    try:
        geo_payload = fetch_free_geopolitical_news(now=current)
        if geo_payload.get("items"):
            _write_processed_atomic(proc / f"geopolitical_events_{today_str}.json", geo_payload)
            fetched += 1
            details["geopolitics"] = {"status": "fetched", "count": len(geo_payload["items"])}
        else:
            details["geopolitics"] = {"status": "missing"}
    except Exception as exc:
        errors.append(f"国际政治实时要闻更新异常：{exc}")
        details["geopolitics"] = {"status": "error", "error": str(exc)}

    return {
        "enabled": True,
        "refresh_mode": mode,
        "reused_batches": reused,
        "fetched_batches": fetched,
        "errors": errors,
        "details": details,
        "summary": f"零积分全市场数据同步完成：复用 {reused} 批 · 实时新拉 {fetched} 批" + (f" · 异常 {len(errors)} 项" if errors else ""),
    }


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


def extract_briefing_file(filename: str, content_base64: str) -> tuple[str, list[str]]:
    try:
        raw = base64.b64decode(str(content_base64 or ""), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("上传文件内容不是有效的 base64") from exc
    if not raw:
        raise ValueError("上传文件不能为空")
    if len(raw) > 25_000_000:
        raise ValueError("单个研报文件不能超过 25MB")

    suffix = Path(filename or "briefing.txt").suffix.lower() or ".txt"
    warnings: list[str] = []
    text = ""
    with tempfile.TemporaryDirectory(prefix="advisor-brief-") as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(raw)
        if suffix == ".pdf":
            pdftotext = shutil.which("pdftotext")
            if pdftotext:
                res = subprocess.run([pdftotext, "-layout", str(path), "-"], capture_output=True, text=True, timeout=30, check=False)
                text = res.stdout or ""
                if res.returncode != 0:
                    warnings.append("PDF 文本提取出现告警")
            else:
                warnings.append("本机未安装 pdftotext，无法解析 PDF 文本")
        elif suffix == ".docx":
            try:
                text = _extract_docx_text(path)
            except Exception as exc:
                warnings.append(f"Word .docx 提取失败：{exc}")
        elif suffix == ".doc":
            text, w = _extract_doc_text(path)
            if w:
                warnings.append(w)
        else:
            for enc in ("utf-8", "gb18030", "gbk"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if not text:
                text = raw.decode("utf-8", errors="ignore")
    text = text.strip()
    if not text:
        raise ValueError("未能从上传文件中提取到有效文本" + (f"（{'；'.join(warnings)}）" if warnings else ""))
    return text, warnings


def trigger_overview_market_batches_async(
    project_root: Path,
    *,
    refresh_mode: str = "smart",
    cooldown_seconds: float = _ROTATION_COOLDOWN_SECONDS,
    db: Any = None,
) -> bool:
    """Single-flight, cooldown-guarded background refresh so GET /api/overview never blocks or writes synchronously."""
    now_mono = time.monotonic()
    with _ROTATION_REFRESH_LOCK:
        if _ROTATION_REFRESH_STATE["in_flight"]:
            return False
        if refresh_mode != "force_all" and (now_mono - float(_ROTATION_REFRESH_STATE["last_ts"])) < cooldown_seconds:
            return False
        _ROTATION_REFRESH_STATE["in_flight"] = True
        _ROTATION_REFRESH_STATE["last_ts"] = now_mono

    def _bg() -> None:
        try:
            try:
                refresh_overview_market_batches(project_root, None, refresh_mode=refresh_mode, db=db)
            except TypeError:
                refresh_overview_market_batches(project_root, None, refresh_mode=refresh_mode)
        except Exception:
            pass
        finally:
            with _ROTATION_REFRESH_LOCK:
                _ROTATION_REFRESH_STATE["in_flight"] = False

    threading.Thread(target=_bg, daemon=True, name="overview-rotation-refresh").start()
    return True


def build_decision_overview(
    db: ResearchDatabase,
    project_root: Path,
    *,
    etf_url: str | None = None,
    force_refresh: bool = False,
    refresh_mode: str | None = None,
    auto_refresh_rotation: bool = False,
) -> dict[str, Any]:
    mode = normalize_refresh_mode(refresh_mode, force=force_refresh)
    resolved_etf_url = (etf_url or os.environ.get("ETF_DASHBOARD_URL") or "http://127.0.0.1:8766").rstrip("/")
    macro = fetch_macro_thermometer(refresh_mode=mode, db=db, project_root=project_root)
    etf = fetch_etf_snapshot(resolved_etf_url, refresh_mode=mode)

    rotation_refresh_triggered = False
    if auto_refresh_rotation:
        current = shanghai_now()
        existing_ind = _latest_processed_json(project_root, "eastmoney_industry_rotation_*.json")
        existing_ovs = _latest_processed_json(project_root, "eastmoney_overseas_*.json")
        ind_ok, _ = can_reuse_tier1_a_share(
            existing_ind.get("generated_at") or existing_ind.get("date"), current, refresh_mode=mode
        )
        ovs_ok, _ = can_reuse_tier3_overseas(
            existing_ovs.get("generated_at") or existing_ovs.get("date"), current, continuous=False, refresh_mode=mode
        )
        ind_has_v3 = (
            existing_ind.get("formula_version") == "v3_horizon_60_120d"
            and any(r.get("return_60d") is not None for r in (existing_ind.get("ranking") or [])[:5])
        )
        need_rotation = (
            mode == "force_all"
            or not (ind_ok and existing_ind.get("ranking"))
            or (mode != "news_only" and not ind_has_v3)
            or not (ovs_ok and existing_ovs.get("items"))
        )
        if need_rotation:
            # Non-blocking single-flight background refresh; GET itself stays strictly read-only & fast
            rotation_refresh_triggered = trigger_overview_market_batches_async(project_root, refresh_mode=mode, db=db)

    market_rotation = load_overview_market_rotation(project_root)
    market_rotation["refresh_in_flight"] = bool(_ROTATION_REFRESH_STATE["in_flight"] or rotation_refresh_triggered)

    etf_multi_horizon: dict[str, Any] = {"available": False}
    try:
        from advisor.analysis.horizon_industry_flow import compute_etf_multi_horizon_flows

        etf_multi_horizon = compute_etf_multi_horizon_flows(project_root=project_root)
    except Exception:
        etf_multi_horizon = {"available": False}

    stock_reports = db.list_stock_deep_dive_reports()
    industry_reports = db.list_industry_chain_reports()
    daily_reports = db.list_reports()[:12]
    ideas = db.list_ideas("active")[:10]
    catalysts = db.list_catalysts(include_done=True)
    watchlist = db.list_watchlist()
    briefings = db.list_briefings(only_enabled=False)
    portfolio = compute_portfolio_health(watchlist, stock_reports)
    syntheses = db.list_overview_syntheses(limit=12)
    mcp_configs = discover()
    pipeline = db.pipeline_status(project_root) if hasattr(db, "pipeline_status") else {}

    # Pull today's secondary-market ETF quotes (price & today_pct available right at 15:00 close!)
    all_etf_codes_for_quote = [c for _, codes in SECTOR_GROUPS for c in codes] + [c for c, _ in BROAD_ETFS]
    etf_live_quotes = _fetch_etf_realtime_quotes(all_etf_codes_for_quote, force=(mode == "force_all"))

    def _weighted_return(items: list[dict[str, Any]], key: str) -> float | None:
        num = 0.0
        den = 0.0
        for m in items:
            val = (m.get("return_pct") or {}).get(key)
            w = float(m.get("aum_yi") or 0.0)
            if isinstance(val, (int, float)):
                wt = w if w > 0.1 else 1.0
                num += float(val) * wt
                den += wt
        return round(num / den, 2) if den > 0 else None

    def _weighted_today_pct(codes_in_group: tuple[str, ...], items_map: dict[str, dict[str, Any]]) -> tuple[float | None, str]:
        num = 0.0
        den = 0.0
        q_date = ""
        for c in codes_in_group:
            q = etf_live_quotes.get(c)
            if not q or not isinstance(q.get("today_pct"), (int, float)):
                continue
            w = float((items_map.get(c) or {}).get("aum_yi") or 0.0)
            wt = w if w > 0.1 else 1.0
            num += float(q["today_pct"]) * wt
            den += wt
            if q.get("quote_date") and q["quote_date"] > q_date:
                q_date = q["quote_date"]
        return (round(num / den, 2) if den > 0 else None), q_date

    # Cross-map industry reports against exact code-matched ETF 20d/60d/120d sector flows + returns
    etf_by_code = (etf_multi_horizon.get("by_code") or {}) if etf_multi_horizon.get("available") else {}
    etf_http_by_sector = {str(r.get("sector") or ""): r for r in (etf.get("sector_flows") or [])}
    sector_matrix: list[dict[str, Any]] = []
    for sec, codes in SECTOR_GROUPS:
        http_row = etf_http_by_sector.get(sec) or {}
        matched_report = next(
            (r for r in industry_reports if any(tok in str(r.get("chain_name") or "") for tok in sec.split("/"))),
            None,
        )
        code_items = [etf_by_code[c] for c in codes if c in etf_by_code]
        today_pct, quote_date = _weighted_today_pct(codes, etf_by_code)
        if code_items:
            total_aum = round(sum(float(m.get("aum_yi") or 0.0) for m in code_items), 2)
            f20 = round(sum(float((m.get("flows_yi") or {}).get("20d") or 0.0) for m in code_items), 2)
            f60 = round(sum(float((m.get("flows_yi") or {}).get("60d") or 0.0) for m in code_items), 2)
            f120 = round(sum(float((m.get("flows_yi") or {}).get("120d") or 0.0) for m in code_items), 2)
            f60_pct = round(f60 / total_aum * 100.0, 2) if total_aum > 0.5 else None
            r5 = _weighted_return(code_items, "5d")
            r20 = _weighted_return(code_items, "20d")
            r60 = _weighted_return(code_items, "60d")
            r120 = _weighted_return(code_items, "120d")
        else:
            total_aum = http_row.get("end_aum_yi")
            f20 = http_row.get("flow_20d_yi")
            f60 = None
            f120 = None
            f60_pct = None
            r5 = None
            r20 = http_row.get("twr_pct")
            r60 = None
            r120 = None
        if f20 is None and f60 is None and f120 is None and today_pct is None and not http_row:
            continue
        anchor_flow = f60 if isinstance(f60, (int, float)) else f20
        anchor_ret = r60 if isinstance(r60, (int, float)) else r20
        flow_signal = _classify_price_flow_regime(anchor_flow, anchor_ret)
        sector_matrix.append({
            **http_row,
            "sector": sec,
            "codes": list(codes),
            "end_aum_yi": total_aum,
            "today_pct": today_pct,
            "quote_date": quote_date,
            "ret_5d_pct": r5,
            "ret_20d_pct": r20,
            "ret_60d_pct": r60,
            "ret_120d_pct": r120,
            "flow_20d_yi": f20,
            "flow_60d_yi": f60,
            "flow_120d_yi": f120,
            "flow_60d_pct": f60_pct,
            "flow_signal": flow_signal,
            "price_flow_regime": flow_signal,
            "matched_industry_report_id": matched_report.get("id") if matched_report else None,
            "matched_industry_report_title": matched_report.get("report_title") if matched_report else "",
            "twr_pct": http_row.get("twr_pct"),
        })
    sector_matrix.sort(
        key=lambda x: float(x["flow_60d_yi"]) if isinstance(x.get("flow_60d_yi"), (int, float)) else (float(x["flow_20d_yi"]) if isinstance(x.get("flow_20d_yi"), (int, float)) else -1e9),
        reverse=True,
    )

    broad_etf_snapshot: list[dict[str, Any]] = []
    for b_code, b_label in BROAD_ETFS:
        q = etf_live_quotes.get(b_code) or {}
        m = etf_by_code.get(b_code) or {}
        f20_b = (m.get("flows_yi") or {}).get("20d")
        f60_b = (m.get("flows_yi") or {}).get("60d")
        r20_b = (m.get("return_pct") or {}).get("20d")
        r60_b = (m.get("return_pct") or {}).get("60d")
        if not q and not m:
            continue
        broad_etf_snapshot.append({
            "code": b_code,
            "name": b_label,
            "today_pct": q.get("today_pct"),
            "price": q.get("price"),
            "turnover_yi": q.get("turnover_yi"),
            "quote_date": q.get("quote_date") or m.get("latest_date") or "",
            "ret_20d_pct": r20_b,
            "ret_60d_pct": r60_b,
            "flow_20d_yi": f20_b,
            "flow_60d_yi": f60_b,
            "price_flow_regime": _classify_price_flow_regime(
                f60_b if isinstance(f60_b, (int, float)) else f20_b,
                r60_b if isinstance(r60_b, (int, float)) else r20_b,
            ),
        })

    # Dual-thermometer 60D historical trend + HS300 overlay for instant chart render & synthesis context
    try:
        thermometer_history = get_thermometer_history(
            project_root=project_root,
            db=db,
            days=60,
            benchmark="sh000300",
            force_refresh=(mode == "force_all"),
        )
    except Exception:
        thermometer_history = {"dates": [], "macro_scores": [], "sentiment_scores": [], "stats": {}}

    # Today's post-close incremental market snapshot (available immediately at 15:00 even before 18:30 ETF share release)
    ind_rows = (market_rotation.get("industry") or {}).get("top10") or []
    ind_bot = (market_rotation.get("industry") or {}).get("bottom5") or []
    ind_all_sample = ind_rows + [r for r in ind_bot if r not in ind_rows]
    ind_by_today = sorted(
        [r for r in ind_all_sample if isinstance(r.get("change_pct"), (int, float))],
        key=lambda x: float(x["change_pct"]),
        reverse=True,
    )
    today_close_snapshot = {
        "as_of": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
        "market_phase": (macro.get("refresh_audit") or {}).get("market_phase") or a_share_market_phase(),
        "indices_today": macro.get("indices") or [],
        "style_spreads_today": macro.get("style_spreads") or {},
        "total_turnover_yi": macro.get("total_turnover_yi"),
        "sentiment_today": macro.get("sentiment") or {},
        "broad_etfs_today": broad_etf_snapshot,
        "sector_etfs_today": [
            {
                "sector": r["sector"],
                "today_pct": r.get("today_pct"),
                "ret_20d_pct": r.get("ret_20d_pct"),
                "ret_60d_pct": r.get("ret_60d_pct"),
                "flow_20d_yi": r.get("flow_20d_yi"),
                "flow_60d_yi": r.get("flow_60d_yi"),
                "price_flow_regime": r.get("price_flow_regime"),
            }
            for r in sector_matrix
        ],
        "industry_today_leaders": [
            {"name": r.get("name"), "today_pct": r.get("change_pct"), "return_60d": r.get("return_60d")}
            for r in ind_by_today[:5]
        ],
        "industry_today_laggards": [
            {"name": r.get("name"), "today_pct": r.get("change_pct"), "return_60d": r.get("return_60d")}
            for r in list(reversed(ind_by_today[-5:]))
        ] if len(ind_by_today) >= 5 else [],
    }

    macro_audit = macro.get("refresh_audit") or {}
    audit_items = dict(macro_audit.get("items") or {})
    audit_items["etf_panel"] = {
        "label": "国家队与行业 ETF 申赎",
        "tier": "Tier 2",
        "status": etf.get("refresh_status") or ("fetched" if etf.get("online") else "missing"),
        "reason": etf.get("refresh_reason") or ("在线" if etf.get("online") else "离线"),
        "fetched_at": etf.get("fetched_at") or "",
    }
    reused_total = sum(1 for item in audit_items.values() if item.get("status") == "reused")
    fetched_total = sum(1 for item in audit_items.values() if item.get("status") == "fetched")

    stance = _headline_stance(macro, etf.get("latest_signal"))
    return {
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "headline": stance,
        "macro": macro,
        "etf": etf,
        "etf_multi_horizon": etf_multi_horizon,
        "market_rotation": market_rotation,
        "pipeline": pipeline,
        "refresh_summary": {
            "refresh_mode": mode,
            "market_phase": macro_audit.get("market_phase") or a_share_market_phase(),
            "reused_count": reused_total,
            "fetched_count": fetched_total,
            "items": audit_items,
        },
        "sector_matrix": sector_matrix,
        "broad_etf_snapshot": broad_etf_snapshot,
        "thermometer_history": thermometer_history,
        "today_close_snapshot": today_close_snapshot,
        "portfolio": portfolio,
        "catalysts": catalysts,
        "briefings": briefings,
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
    refresh_mode: str = "smart",
    batch_refresh_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    profile = db.get_profile(profile_id)
    if not profile or not profile.get("enabled"):
        raise ValueError("所选综合研判模型不存在或未启用")
    api_key = None if is_keyless_profile(profile) else secrets.get(profile_id)
    if not api_key and not is_keyless_profile(profile) and not getattr(client, "supports_mock_fallback", False):
        raise ValueError("该模型尚未保存 API Key")

    mode = normalize_refresh_mode(refresh_mode)
    overview = build_decision_overview(db, project_root, etf_url=etf_url, refresh_mode=mode)

    # Pull brief excerpts of latest reports so synthesis is grounded in real research
    daily_excerpts = []
    for rep in (overview["latest_reports"]["daily"] or [])[:2]:
        full = db.get_report(int(rep["id"]))
        if full:
            daily_excerpts.append({
                "title": full.get("title"),
                "date": full.get("report_date"),
                "excerpt": str(full.get("markdown_content") or "")[:1800],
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

    active_briefings = [
        {
            "title": b.get("title"),
            "category": b.get("category"),
            "source": b.get("source"),
            "source_date": b.get("source_date"),
            "excerpt": str(b.get("content_text") or "")[:3000],
        }
        for b in db.list_briefings(only_enabled=True)[:6]
    ]

    etf_mh_raw = overview.get("etf_multi_horizon") or {}
    etf_mh_compact = {
        "available": etf_mh_raw.get("available"),
        "as_of": etf_mh_raw.get("as_of"),
        "benchmark_hs300": etf_mh_raw.get("benchmark_hs300"),
        "category_summary_20d_60d_120d": etf_mh_raw.get("category_summary"),
    }
    report_tracking = db.list_report_tracking(report_type="stock", limit=10) if hasattr(db, "list_report_tracking") else []

    th_raw = overview.get("thermometer_history") or {}
    thermometer_trend_summary = {
        "as_of": th_raw.get("as_of"),
        "window_days": th_raw.get("days"),
        "benchmark": th_raw.get("benchmark"),
        "stats": th_raw.get("stats"),
    }

    compact_context = {
        "generated_at": overview["generated_at"],
        "refresh_summary": overview["refresh_summary"],
        "market_batch_refresh": batch_refresh_summary or {},
        "headline": overview["headline"],
        "today_close_snapshot": overview.get("today_close_snapshot"),
        "broad_macro_thermometer": overview["macro"].get("broad_macro"),
        "market_sentiment_thermometer": overview["macro"].get("market_sentiment"),
        "thermometer_trend_60d": thermometer_trend_summary,
        "core_indices": overview["macro"].get("indices"),
        "broad_etf_price_and_flow": overview.get("broad_etf_snapshot"),
        "etf_national_team_signal": overview["etf"].get("latest_signal"),
        "etf_multi_horizon_60_120d": etf_mh_compact,
        "sector_etf_flows_20d_60d_120d": overview["sector_matrix"],
        "industry_55_rotation_60_120d": overview["market_rotation"].get("industry"),
        "overseas_mapping": overview["market_rotation"].get("overseas"),
        "geopolitical_live_news": overview["market_rotation"].get("geopolitics"),
        "portfolio_health": overview["portfolio"],
        "report_tracking_60_120d": report_tracking,
        "upcoming_catalysts": [c for c in overview["catalysts"] if c.get("status") == "pending"][:12],
        "user_uploaded_briefings": active_briefings,
        "active_ideas": overview["active_ideas"][:8],
        "historical_daily_reports": daily_excerpts,
        "latest_stock_reports": stock_excerpts,
        "latest_industry_reports": industry_excerpts,
    }

    system_prompt = (
        "你是「椒盐研究」统一投研决策总控官（已合并原盘前推演与宏观总览）。你的任务是把今日 A 股收盘行情增量、"
        "双温度计及其近 5D/20D/60D 趋势变化（宏观流动性与 A 股情绪，含与指数的相关性）、国家队与行业 ETF 的「涨跌表现 + 份额申赎」、"
        "55 行业轮换强弱、海外隔夜市场映射、行业/个股 v2.0 深度报告、用户投喂的外部研报资料、核心观察池与硬催化剂日历，"
        "整合成一份高度凝练、增量信息密集、结论先行的一页式《椒盐研究统一综合研判》。\n"
        "硬性纪律：\n"
        "1. 严格使用简体中文与全角中文标点，阿拉伯数字，日期 YYYY-MM-DD；\n"
        "2. 严格区分【已核实实时数据 / 央行与政策公告 / 实时新闻 / 用户投喂研报 / 深度报告结论 / 模型推演 / 数据缺口】，数据不足直说不确定，绝不编造；\n"
        "3. 不输出无理由的直接下单/满仓喊单指令，而是给出情景判断、仓位风险预算区间、风格倾向与明确触发/证伪条件；\n"
        "4. 【盘后双轨增量硬纪律】若当前处于 15:05–18:30 刚收盘窗口（当日 ETF 申赎份额/净值尚未公布），**绝不能因缺少当日 ETF 申赎就产出空洞或重复昨日的结论**：\n"
        "   - 必须首先充分提炼 `today_close_snapshot` 中的**今日 A 股真实终盘增量**：7 大指数今日收盘涨跌与风格剪刀差（成长 vs 红利、小盘 vs 大盘、科创 vs 300）、两市成交额与涨跌停/封板率、今日 55 行业领涨/领跌异动，以及 `broad_etf_price_and_flow` / `sector_etf_flows_20d_60d_120d` 中的 **ETF 今日二级市场收盘涨跌幅（`today_pct`）**；\n"
        "   - 明确对比“今日市场价格发生了什么边际变化”与“截至上一交易日的中周期 ETF 申赎/筹码结构”，指出今日走势是强化了原有趋势还是出现了背离拐点；\n"
        "5. 【ETF 必须“申赎 × 涨跌”双维结合，禁止只谈申赎不谈涨跌】：\n"
        "   - 分析宽基与 9 大行业 ETF 时，必须同时引用 `today_pct`、`ret_20d_pct` / `ret_60d_pct`（自身涨跌）与 `flow_20d_yi` / `flow_60d_yi` / `flow_120d_yi`（净申赎）及 `price_flow_regime`，清晰区分「量价共振上涨」「逆势吸筹（跌价净申购）」「逢高派发（涨价净赎回）」「量价双弱流出」；\n"
        "6. 【双温度计必须讲趋势与相关性，禁止只报静态单点分】：\n"
        "   - 必须引用 `thermometer_trend_60d` 中宏观/情绪温度计的近 5 日、20 日变化方向（`delta_5d` / `delta_20d`）、所处 60 日分位及与基准指数的同期/领先相关性，说明当前是升温通道、降温通道还是极端拐点；\n"
        "7. 【60–120 日持股周期与资金面口径边界硬约束】中周期配置方向仍以 60D/120D 行业超额收益（rs_60d/rs_120d）、行业 ETF 涨跌×申赎共振与 120D 拥挤度为锚：\n"
        "   - 凡 `latest_industry_reports` 中**已有相关行业深度研报**的赛道，显式做「资金与价格动量 × 既有研报基本面/估值结论」交叉印证；\n"
        "   - 凡**尚未开展过行业深度研究**的赛道，只如实客观标注为“资金面/价格动量信号”，**必须明确提醒用户：此信号仅看资金面与价格动量、不代表长期基本面改善，后续落地配置前仍须结合行业研究与个股深度分析综合判断**；\n"
        "8. 若 `user_uploaded_briefings` 非空，必须明确评价并交叉验证用户投喂的外部研报核心论点；\n"
        "9. 必须输出 5 个清晰章节：\n"
        "   - ## 1. 今日收盘增量复盘、双温度计趋势与总控仓位预算（先讲今日 A 股指数/风格/成交额/宽基 ETF 涨跌的核心边际变化，再结合宏观与情绪温度计 5D/20D 趋势与宽基 vs 行业 ETF 涨跌×申赎给出总控定调与仓位预算）\n"
        "   - ## 2. 55 行业 60–120 日轮换 × 行业 ETF「涨跌 + 申赎」共振矩阵（必须同时列出今日涨跌、20D/60D 涨跌、20D/60D/120D 净申赎与量价申赎状态，分三档：量价共振主攻 / 逆势吸筹左侧埋伏 / 逢高派发或高拥挤警示）\n"
        "   - ## 3. 核心观察池逐只 60–120 日行动策略、赔率锚与硬证伪红线（Markdown 表格）\n"
        "   - ## 4. 实时政策/国际要闻、外部投喂研报与硬催化剂交叉核验\n"
        "   - ## 5. 反共识警示与期限错配排雷（明确挑出“单日热度高但 60–120 日资金背离/逢高派发”的伪信号）"
    )
    user_prompt = (
        f"用户本次特别关注点：{user_focus or '无，按常规全维度综合研判输出'}\n\n"
        f"以下是系统按分层刷新策略采集并聚合的全维度快照（JSON）：\n"
        f"{json.dumps(compact_context, ensure_ascii=False)}"
    )

    answer, usage = client.complete(
        profile,
        api_key,
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        module_name="decision_overview_synthesis",
        prompt_version="overview-2.2.0",
        input_summary=f"unified_overview({mode}) {user_focus[:100]}",
        response_format="markdown",
    )

    saved = db.save_overview_synthesis({
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "profile_id": profile_id,
        "model_name": str(profile.get("model") or profile.get("name") or ""),
        "user_focus": user_focus,
        "summary_markdown": answer,
        "context_json": {
            "usage": usage,
            "headline": overview["headline"],
            "macro_temp": overview["macro"].get("temperature"),
            "refresh_mode": mode,
            "refresh_summary": overview["refresh_summary"],
            "batch_refresh": batch_refresh_summary or {},
        },
    })
    return saved
